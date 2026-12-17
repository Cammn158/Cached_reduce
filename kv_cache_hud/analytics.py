from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from .tier_advisor import classify_model_tier
from .transcript_watcher import SessionLedger


def compute_context_hygiene(
    ledger: Optional[SessionLedger],
    doom_loop_breaks: int = 0,
    dup_read_blocks: int = 0,
) -> Dict[str, Any]:
    if ledger is None or not ledger.steps:
        return {
            "score": 100,
            "grade": "CLEAN",
            "noise_ratio_pct": 0.0,
            "rot_warning": False,
            "reasons": [],
            "recommendation": "Ngữ cảnh gọn, sẵn sàng dùng tiếp KV Cache.",
            "factors": {
                "compaction_detected": False,
                "post_compaction_steps": 0,
                "post_compaction_noise_ratio_pct": 0.0,
                "bloat_steps": 0,
                "miss_count": 0,
                "context_tokens": 0,
                "doom_loop_breaks": int(doom_loop_breaks),
                "dup_read_blocks": int(dup_read_blocks),
                "provenance": "heuristic_context_pressure_index",
            },
        }

    steps = ledger.steps
    compaction_idx = 0
    for i in range(1, len(steps)):
        prev_ctx = steps[i - 1].context_tokens
        cur = steps[i]
        if cur.delta_context < -25_000 or (prev_ctx > 0 and cur.context_tokens < prev_ctx * 0.60):
            compaction_idx = i

    post_steps = steps[compaction_idx:]
    compaction_detected = compaction_idx > 0
    cur_ctx = post_steps[-1].context_tokens
    step_count = len(post_steps)
    bloat_pool = post_steps[1:] if compaction_detected else post_steps
    bloat_steps = [st for st in bloat_pool if st.is_bloat]
    bloat_tokens = sum(max(0, st.delta_context) for st in bloat_steps)
    noise_ratio_pct = round(min(100.0, (bloat_tokens / max(1, cur_ctx)) * 100.0), 1) if cur_ctx > 0 else 0.0
    miss_count = (
        sum(1 for st in post_steps[1:] if st.is_cache_miss)
        if compaction_detected
        else max(ledger.cache_miss_count, sum(1 for st in post_steps if st.is_cache_miss))
    )

    score = 100
    reasons: List[str] = []

    if cur_ctx >= 250_000:
        score -= 28
        reasons.append(f"Ngữ cảnh rất lớn ({cur_ctx // 1000}k tok) — chi phí nạp lại khi rớt cache rất cao")
    elif cur_ctx >= 160_000:
        score -= 18
        reasons.append(f"Ngữ cảnh lớn ({cur_ctx // 1000}k tok) — tăng chi phí mỗi lượt hoặc khi tái tạo prefix")
    elif cur_ctx >= 100_000:
        score -= 8
        reasons.append(f"Ngữ cảnh đã vượt {cur_ctx // 1000}k tok")

    if bloat_steps:
        bloat_pen = min(30, len(bloat_steps) * 7 + int(noise_ratio_pct // 10) * 3)
        score -= bloat_pen
        reasons.append(f"{len(bloat_steps)} bước nạp lớn (~{noise_ratio_pct:.0f}% ngữ cảnh sau nén)")

    if miss_count > 0:
        miss_pen = min(18, miss_count * 5)
        score -= miss_pen
        reasons.append(f"Rớt KV Cache {miss_count} lần trong cửa sổ ngữ cảnh hiện tại")

    if doom_loop_breaks > 0:
        score -= min(25, doom_loop_breaks * 10)
        reasons.append(f"Lặp lỗi công cụ ({doom_loop_breaks} lần phanh Doom-Loop)")

    if dup_read_blocks > 0:
        score -= min(12, dup_read_blocks * 4)
        reasons.append(f"Đọc lặp tệp chưa đổi ({dup_read_blocks} lần đã chặn)")

    if step_count >= 45:
        score -= 10
        reasons.append(f"Chuỗi hội thoại dài ({step_count} bước sau nén)")

    score = max(0, min(100, score))
    if score >= 80:
        grade = "CLEAN"
        rec = "Ngữ cảnh gọn, giữ phiên để tận dụng KV Cache."
    elif score >= 60:
        grade = "FAIR"
        rec = "Ngữ cảnh bắt đầu nặng; ưu tiên code_outline/read_symbol cho các bước kế tiếp."
    elif score >= 40:
        grade = "NOISY"
        rec = "Áp lực ngữ cảnh mức trung bình — cân nhắc Smart Handoff sang phiên gọn hơn sau tác vụ hiện tại."
    else:
        grade = "ROTTING"
        rec = "Áp lực phình/nhiễu ngữ cảnh cao theo heuristic — khuyến nghị Smart Handoff sang phiên sạch để giảm chi phí token."

    return {
        "score": score,
        "grade": grade,
        "noise_ratio_pct": noise_ratio_pct,
        "rot_warning": score < 55,
        "reasons": reasons[:5],
        "recommendation": rec,
        "factors": {
            "compaction_detected": compaction_detected,
            "post_compaction_steps": step_count,
            "post_compaction_noise_ratio_pct": noise_ratio_pct,
            "bloat_steps": len(bloat_steps),
            "miss_count": miss_count,
            "context_tokens": cur_ctx,
            "doom_loop_breaks": int(doom_loop_breaks),
            "dup_read_blocks": int(dup_read_blocks),
            "provenance": "heuristic_context_pressure_index",
        },
    }


def build_cost_analytics(
    sessions: Iterable[SessionLedger],
    now: float,
    days: int = 7,
) -> Dict[str, Any]:
    """Computes burn-rate by tier and causal prev-step Tool/File attribution within `days`."""
    cutoff_ts = now - (days * 86400.0) if days > 0 else 0.0
    daily_map: Dict[str, Dict[str, Any]] = {}
    tier_totals: Dict[str, Dict[str, Any]] = {}
    file_costs: Dict[str, Dict[str, Any]] = {}
    tool_costs: Dict[str, Dict[str, Any]] = {}
    step_fresh_deltas: List[int] = []

    for ledger in sessions:
        actions_by_step: Dict[int, List[Dict[str, Any]]] = {}
        for act in ledger.recent_actions:
            sidx = int(act.get("step_index", -1))
            if sidx >= 0:
                actions_by_step.setdefault(sidx, []).append(act)

        for idx, st in enumerate(ledger.steps):
            if cutoff_ts > 0.0 and st.timestamp < cutoff_ts:
                continue

            tier = classify_model_tier(st.model)
            t_bucket = tier_totals.setdefault(
                tier,
                {
                    "tier": tier,
                    "steps": 0,
                    "fresh_tokens": 0,
                    "cache_read_tokens": 0,
                    "miss_count": 0,
                },
            )
            t_bucket["steps"] += 1
            t_bucket["fresh_tokens"] += st.input_tokens
            t_bucket["cache_read_tokens"] += st.cache_read_tokens
            if st.is_cache_miss:
                t_bucket["miss_count"] += 1

            is_warm_followup = idx > 0 and st.llm_step_num > 1 and st.cache_read_tokens > 0
            if is_warm_followup and not st.is_cache_miss and st.input_tokens > 0:
                step_fresh_deltas.append(st.input_tokens)

            day_key = datetime.fromtimestamp(st.timestamp).strftime("%Y-%m-%d")
            d_bucket = daily_map.setdefault(
                day_key,
                {
                    "date": day_key,
                    "steps": 0,
                    "fresh_tokens": 0,
                    "cache_read_tokens": 0,
                    "miss_count": 0,
                    "bloat_count": 0,
                    "tiers": {"HEAVY": 0, "MID": 0, "LIGHT": 0, "UNKNOWN": 0},
                },
            )
            d_bucket["steps"] += 1
            d_bucket["fresh_tokens"] += st.input_tokens
            d_bucket["cache_read_tokens"] += st.cache_read_tokens
            if st.is_cache_miss:
                d_bucket["miss_count"] += 1
            if st.is_bloat:
                d_bucket["bloat_count"] += 1
            d_bucket["tiers"][tier] = d_bucket["tiers"].get(tier, 0) + st.input_tokens

            # Causal attribution: tools/files requested in step N-1 appear in step N's fresh input/delta_context.
            if idx == 0:
                continue
            prev_st = ledger.steps[idx - 1]
            calls = prev_st.tool_calls or []
            pos_delta = max(0, st.delta_context)
            if calls:
                share_fresh = st.input_tokens / len(calls)
                share_delta = pos_delta / len(calls)
                for tool_name in calls:
                    tb = tool_costs.setdefault(
                        tool_name,
                        {
                            "tool": tool_name,
                            "calls": 0,
                            "total_fresh": 0.0,
                            "total_delta": 0.0,
                            "bloat_hits": 0,
                        },
                    )
                    tb["calls"] += 1
                    tb["total_fresh"] += share_fresh
                    tb["total_delta"] += share_delta
                    if st.is_bloat:
                        tb["bloat_hits"] += 1

            touched_paths = list(prev_st.touched_files or [])
            if not touched_paths:
                for act in actions_by_step.get(prev_st.step_index, []):
                    fp = str(act.get("file_path") or "").strip()
                    if fp and fp not in touched_paths:
                        touched_paths.append(fp)
            if touched_paths:
                f_share_fresh = st.input_tokens / len(touched_paths)
                f_share_delta = pos_delta / len(touched_paths)
                for fp in touched_paths:
                    norm_key = fp.replace("\\", "/").lower()
                    fb = file_costs.setdefault(
                        norm_key,
                        {
                            "file_path": fp,
                            "name": fp.replace("\\", "/").split("/")[-1] or fp,
                            "project_name": ledger.project_name,
                            "hits": 0,
                            "total_fresh": 0.0,
                            "total_delta": 0.0,
                            "bloat_hits": 0,
                        },
                    )
                    fb["hits"] += 1
                    fb["total_fresh"] += f_share_fresh
                    fb["total_delta"] += f_share_delta
                    if st.is_bloat:
                        fb["bloat_hits"] += 1

    daily_burn = []
    for day_key in sorted(daily_map.keys()):
        b = daily_map[day_key]
        tot = b["fresh_tokens"] + b["cache_read_tokens"]
        b["cache_pct"] = round((b["cache_read_tokens"] / tot * 100.0), 1) if tot > 0 else 0.0
        daily_burn.append(b)

    tier_burn = []
    for tier_name in ("HEAVY", "MID", "LIGHT", "UNKNOWN"):
        if tier_name in tier_totals:
            tb = tier_totals[tier_name]
            tot = tb["fresh_tokens"] + tb["cache_read_tokens"]
            tb["cache_pct"] = round((tb["cache_read_tokens"] / tot * 100.0), 1) if tot > 0 else 0.0
            tier_burn.append(tb)

    top_files = sorted(
        file_costs.values(),
        key=lambda x: (x["total_delta"], x["total_fresh"]),
        reverse=True,
    )[:10]
    for f in top_files:
        f["total_fresh"] = int(round(f["total_fresh"]))
        f["total_delta"] = int(round(f["total_delta"]))

    top_tools = sorted(
        tool_costs.values(),
        key=lambda x: (x["total_delta"], x["total_fresh"]),
        reverse=True,
    )[:10]
    for t in top_tools:
        t["total_fresh"] = int(round(t["total_fresh"]))
        t["total_delta"] = int(round(t["total_delta"]))

    step_fresh_deltas.sort()
    median_delta = step_fresh_deltas[len(step_fresh_deltas) // 2] if step_fresh_deltas else 0

    return {
        "window_days": days,
        "daily_burn": daily_burn[-days:] if days > 0 else daily_burn,
        "tier_burn": tier_burn,
        "top_files": top_files,
        "top_tools": top_tools,
        "median_warm_fresh_per_step": median_delta,
        "attribution_method": "causal_prev_step_even_split_heuristic",
        "provenance": "derived_from_transcript_telemetry",
    }
