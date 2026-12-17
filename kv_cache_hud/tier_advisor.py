from __future__ import annotations

from typing import Any, Dict, List, Optional

from .transcript_watcher import SessionLedger

LIGHT_TOOLS = {
    "run_command",
    "read_file",
    "view_file",
    "grep_search",
    "find_by_name",
    "code_outline",
    "read_symbol",
    "graph_map",
    "graph_impact",
    "get_cache_health",
    "open_hud",
}
EDIT_TOOLS = {"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}


def classify_model_tier(model_name: str) -> str:
    low = (model_name or "").lower().strip()
    if not low or low == "unknown":
        return "UNKNOWN"
    if any(k in low for k in ("carbon", "argon", "opus", "ultra")):
        return "HEAVY"
    if any(k in low for k in ("neon", "sonnet", "pro")):
        return "MID"
    if any(k in low for k in ("hydrogen", "flash", "haiku", "mini", "lite")):
        return "LIGHT"
    return "UNKNOWN"


def build_model_efficiency_stats(sessions: Dict[str, SessionLedger]) -> List[Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}
    for ledger in sessions.values():
        for st in ledger.steps:
            model = st.model or ledger.current_model or "Unknown"
            b = buckets.get(model)
            if b is None:
                b = {
                    "model": model,
                    "tier": classify_model_tier(model),
                    "steps": 0,
                    "total_cache_read": 0,
                    "total_fresh_input": 0,
                    "total_output": 0,
                    "miss_count": 0,
                    "tps_sum": 0.0,
                    "tps_count": 0,
                }
                buckets[model] = b
            b["steps"] += 1
            b["total_cache_read"] += st.cache_read_tokens
            b["total_fresh_input"] += st.input_tokens
            b["total_output"] += st.output_tokens
            if st.is_cache_miss:
                b["miss_count"] += 1
            if st.tok_per_s > 0:
                b["tps_sum"] += st.tok_per_s
                b["tps_count"] += 1

    rows: List[Dict[str, Any]] = []
    for b in buckets.values():
        tp = b["total_cache_read"] + b["total_fresh_input"]
        rows.append(
            {
                "model": b["model"],
                "tier": b["tier"],
                "steps": b["steps"],
                "total_cache_read": b["total_cache_read"],
                "total_fresh_input": b["total_fresh_input"],
                "total_output": b["total_output"],
                "cache_pct": round((b["total_cache_read"] / tp * 100.0) if tp > 0 else 0.0, 1),
                "miss_count": b["miss_count"],
                "avg_tps": round(b["tps_sum"] / b["tps_count"], 1) if b["tps_count"] > 0 else 0.0,
            }
        )
    rows.sort(key=lambda x: (x["steps"], x["total_fresh_input"]), reverse=True)
    return rows


def evaluate_tier_advice(
    active_ledger: Optional[SessionLedger],
    fsm_out: Dict[str, Any],
    sessions: Dict[str, SessionLedger],
    always_on_tokens: int = 0,
) -> Dict[str, Any]:
    model_stats = build_model_efficiency_stats(sessions)
    project_name = active_ledger.project_name if active_ledger else "dự án hiện tại"

    prompt_templates = {
        "model_strategy": f"/model-strategy Lập chiến lược phân tầng model tối ưu quota cho dự án {project_name}.",
        "swarm_tiered": (
            f"/swarm Triển khai song song các module độc lập của {project_name}. "
            "Yêu cầu phân tầng model: các worker chạy Gemini 4 Hydrogen, verifier chạy Gemini 4 Neon."
        ),
        "boost_debug": f"/boost Tập trung gỡ dứt điểm bug gốc đang kẹt trong {project_name} và kiểm chứng lại bằng test.",
        "goal_bounded": (
            f"/goal Hoàn tất phạm vi đã chốt cho {project_name}, chạy toàn bộ unit test PASS rồi dừng lại báo cáo "
            "(không mở rộng phạm vi ngoài kế hoạch)."
        ),
    }

    if active_ledger is None or not active_ledger.steps:
        return {
            "action": "KEEP",
            "severity": "info",
            "current_model": "Chưa có phiên",
            "current_tier": "UNKNOWN",
            "recommended_model": "Gemini 4 Hydrogen (Low/Medium) cho tác vụ nhẹ · Neon (Medium) cho code chính",
            "cache_switch_safe": True,
            "headline": "Sẵn sàng điều phối theo tầng công việc",
            "detail": "Bắt đầu bằng Hydrogen cho việc nhỏ hoặc Neon cho module chính; chỉ bật Carbon/Argon khi chốt kiến trúc.",
            "inline_hint": "",
            "model_stats": model_stats,
            "prompt_templates": prompt_templates,
        }

    model = active_ledger.current_model or active_ledger.steps[-1].model or "Unknown"
    tier = classify_model_tier(model)
    ttl = float(fsm_out.get("ttl_remaining_s", 0.0))
    cur_ctx = active_ledger.steps[-1].context_tokens
    cache_warm_lock = ttl > 60.0 and cur_ctx >= 30_000
    recent = active_ledger.steps[-6:]
    recent_actions = list(active_ledger.recent_actions)[-6:]

    # Heuristic 1: Heavy model doing repetitive light commands/small outputs
    light_streak = 0
    for st in reversed(recent):
        names = set(st.tool_calls)
        if st.output_tokens < 1200 and (not names or names.issubset(LIGHT_TOOLS)):
            light_streak += 1
        else:
            break

    # Heuristic 2: Repeated edits on the same target (avoids false positives on read -> edit -> read)
    recent_edits = [a for a in recent_actions if a.get("tool") in EDIT_TOOLS and a.get("target")]
    recent_edit_targets = [a.get("target") for a in recent_edits]
    repeated_same_target = len(recent_edit_targets) >= 3 and len(set(recent_edit_targets[-3:])) == 1
    recent_targets = recent_edit_targets

    total_prompt = active_ledger.total_cache_read + active_ledger.total_fresh_input
    cache_pct = (active_ledger.total_cache_read / total_prompt * 100.0) if total_prompt > 0 else 0.0

    action = "KEEP"
    severity = "ok"
    recommended = model
    headline = f"Đang giữ đúng tầng ({model})"
    detail = f"Ngữ cảnh {cur_ctx:,} tokens · Cache Hit {cache_pct:.1f}%."
    inline_hint = ""

    if tier == "HEAVY" and light_streak >= 3:
        action = "DOWNGRADE"
        severity = "warn"
        recommended = "Gemini 4 Neon (Medium) hoặc Gemini 4 Hydrogen (Low/Medium)"
        if cache_warm_lock:
            headline = f"Phát hiện treo model nặng ({model}) qua {light_streak} bước nhẹ — Chờ hết pha rồi hạ"
            detail = (
                f"KV Cache đang ấm ({cur_ctx:,} tokens, còn {int(ttl)}s). "
                "Đổi model ngay lúc này sẽ làm rớt cache. Hoàn tất bước hiện tại hoặc dùng Copy Handoff sang phiên mới trên Hydrogen/Neon."
            )
            inline_hint = (
                f"💡 **Tier Advisor:** Đang chạy `{model}` qua {light_streak} bước nhẹ, nhưng KV Cache còn ấm ({int(ttl)}s). "
                "Giữ nốt bước này rồi hạ xuống `Gemini 4 Hydrogen/Neon` ở phiên kế tiếp."
            )
        else:
            headline = f"Nên hạ từ {model} xuống Hydrogen / Neon ngay (0 phí rớt Cache)"
            detail = f"Đã qua {light_streak} bước nhẹ liên tiếp và Cache đã nguội/nhỏ — gạt xuống Hydrogen (Low/Medium) hoặc Neon để tiết kiệm Quota."
            inline_hint = (
                f"💡 **Tier Advisor:** Cache đã nguội — có thể hạ từ `{model}` xuống `Gemini 4 Hydrogen` hoặc `Neon` ngay mà không mất KV Cache."
            )
    elif tier in ("LIGHT", "MID") and repeated_same_target:
        action = "UPGRADE"
        severity = "warn"
        recommended = "Gemini 4 Neon (High) / Carbon (High) hoặc /boost"
        target_name = recent_targets[-1]
        headline = f"Nghi lặp vòng sửa lỗi trên `{target_name}`"
        detail = "Đã lặp thao tác trên cùng một tệp/lệnh >= 3 lượt. Cân nhắc nâng lên Neon (High)/Carbon (High) hoặc dùng `/boost` để xử lý dứt điểm."
        inline_hint = (
            f"💡 **Tier Advisor:** Đang lặp thao tác trên `{target_name}` qua nhiều lượt với `{model}` — cân nhắc nâng tầng hoặc gọi `/boost`."
        )
    elif cur_ctx >= 90_000 and len(active_ledger.steps) >= 8:
        action = "SPLIT_CONTEXT"
        severity = "warn"
        recommended = "Tách ngữ cảnh (/compact, Copy Handoff hoặc subagent research)"
        headline = f"Ngữ cảnh phiên đã lớn ({cur_ctx:,} tokens)"
        detail = (
            "Context dài làm tăng rủi ro rớt cache tốn Fresh Input lớn. "
            "Dùng subagent `research` khi cần đọc nhiều file mới, hoặc Copy Handoff sang phiên sạch khi hết TTL."
        )
        if not cache_warm_lock:
            inline_hint = (
                f"💡 **Tier Advisor:** Phiên đã đạt `{cur_ctx:,}` tokens và Cache không còn ấm — nên `Copy Handoff` mở phiên mới sạch hơn."
            )
    elif always_on_tokens > 2500:
        detail += f" Lưu ý: Rule `always_on` đang chiếm ~{always_on_tokens:,} tokens cố định mỗi phiên."

    return {
        "action": action,
        "severity": severity,
        "current_model": model,
        "current_tier": tier,
        "recommended_model": recommended,
        "cache_switch_safe": not cache_warm_lock,
        "ttl_remaining_s": round(ttl, 1),
        "current_context": cur_ctx,
        "headline": headline,
        "detail": detail,
        "inline_hint": inline_hint,
        "model_stats": model_stats,
        "prompt_templates": prompt_templates,
    }
