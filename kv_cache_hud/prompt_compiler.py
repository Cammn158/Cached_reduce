from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .code_graph import query_graph_impact
from .handoff_builder import collect_touched_symbols, collect_workspace_git_snapshot
from .preflight_filter import PreflightFilter
from .transcript_watcher import SessionLedger

DIET_DIRECTIVES: Dict[str, str] = {
    "concise": (
        "Đi thẳng vào nguyên nhân/mã nguồn, không mở đầu hay kết thúc sáo rỗng, "
        "chỉ sửa đúng phạm vi yêu cầu."
    ),
    "diff_only": (
        "Ưu tiên `code_outline`/`read_symbol` thay vì đọc toàn bộ tệp lớn; "
        "chỉ áp dụng diff tối thiểu và báo cáo gọn danh sách tệp sửa + kết quả verify."
    ),
    "plan_first": (
        "Đọc cấu trúc các tệp liên quan rồi trình bày kế hoạch ngắn (3–5 gạch đầu dòng) "
        "và chờ xác nhận trước khi sửa mã nguồn."
    ),
    "verify_strict": (
        "Thực hiện sửa đổi tối thiểu đúng trọng tâm, bắt buộc chạy unit test/build kiểm chứng PASS "
        "trước khi kết luận."
    ),
}


def _est_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def compile_prompt(
    draft: str,
    preflight: Optional[PreflightFilter] = None,
    ledger: Optional[SessionLedger] = None,
    workspace_path: str = "",
    model_name: str = "",
    ttl_remaining_s: float = 0.0,
    attach_git_status: bool = True,
    attach_symbols: bool = True,
    diet_mode: str = "diff_only",
    target_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    raw_draft = (draft or "").strip()
    if not raw_draft:
        return {
            "ok": False,
            "error": "Nhập nháp yêu cầu trước khi biên dịch.",
            "compiled_prompt": "",
        }

    eff_ws = (workspace_path or (ledger.workspace_path if ledger else "") or "").strip()
    eff_model = (model_name or (ledger.current_model if ledger else "") or "").strip()

    pf_res: Dict[str, Any] = {"decision": "PASS", "findings": [], "redacted_count": 0, "masked_text": ""}
    if preflight is not None:
        pf_res = preflight.evaluate(raw_draft, model_name=eff_model, source="prompt_lab", record_event=False)

    safe_draft = pf_res["masked_text"] if pf_res.get("redacted_count", 0) > 0 and pf_res.get("masked_text") else raw_draft

    sections: List[str] = [safe_draft]
    attached_meta: List[str] = []

    candidate_files: List[str] = [str(f).strip() for f in (target_files or []) if str(f).strip()]
    if ledger is not None:
        for fp in ledger.recent_files[-6:]:
            if fp not in candidate_files:
                candidate_files.append(fp)

    git_snap = collect_workspace_git_snapshot(eff_ws) if (attach_git_status and eff_ws) else {}
    context_lines: List[str] = []
    if eff_ws:
        context_lines.append(f"- Workspace: `{eff_ws}`")
    if git_snap:
        context_lines.append(f"- Git branch: `{git_snap.get('branch', '')}`")
        st_lines = git_snap.get("status_lines") or []
        if st_lines:
            compact_dirty = ", ".join(str(x).strip() for x in st_lines[:6])
            context_lines.append(f"- Dirty files: `{compact_dirty}`")
            attached_meta.append(f"git({len(st_lines)})")
            for sl in st_lines[:6]:
                parts = str(sl).strip().split(maxsplit=1)
                if len(parts) == 2 and parts[1].strip() not in candidate_files:
                    candidate_files.append(parts[1].strip())

    if attach_symbols and candidate_files:
        sym_entries = collect_touched_symbols(candidate_files, workspace_path=eff_ws, max_files=3, max_symbols_per_file=4)
        if sym_entries:
            attached_meta.append(f"symbols({len(sym_entries)} files)")
            for item in sym_entries:
                context_lines.append(f"- `{item['file']}`: {', '.join(item['symbols'])}")
        if eff_ws and Path(eff_ws).is_dir():
            impact = query_graph_impact(Path(eff_ws), candidate_files[0], max_hops=2, max_items=6)
            if impact.get("ok"):
                deps = [d["file"] for d in (impact.get("dependents") or [])[:4]]
                tests = list(impact.get("related_tests") or [])[:4]
                if deps:
                    context_lines.append(f"- Impact callers: {', '.join(f'`{d}`' for d in deps)}")
                    attached_meta.append(f"graph({len(deps)})")
                if tests:
                    context_lines.append(f"- Related tests: {', '.join(f'`{t}`' for t in tests)}")

    if context_lines:
        sections.append("## Ngữ cảnh Đích\n" + "\n".join(context_lines))

    directive = DIET_DIRECTIVES.get(diet_mode)
    if directive:
        sections.append(f"## Ràng buộc Đầu ra ({diet_mode})\n- {directive}")

    compiled = "\n\n".join(sections).strip()
    est_prompt_tok = _est_tokens(compiled)
    cur_ctx = ledger.steps[-1].context_tokens if (ledger and ledger.steps) else 0
    ttl = max(0.0, float(ttl_remaining_s))
    cold_cache_risk = ttl <= 0.0 and cur_ctx >= 50_000

    pred_same = (cur_ctx + est_prompt_tok) if (ttl <= 0.0 and cur_ctx > 0) else est_prompt_tok
    pred_new = est_prompt_tok + 1500
    recommended_target = "new" if cold_cache_risk else "current"

    return {
        "ok": True,
        "compiled_prompt": compiled,
        "diet_mode": diet_mode,
        "attached": attached_meta,
        "est_prompt_tokens": est_prompt_tok,
        "active_context_tokens": cur_ctx,
        "ttl_remaining_s": round(ttl, 1),
        "cold_cache_risk": cold_cache_risk,
        "predicted_fresh_same_session": pred_same,
        "predicted_fresh_new_session": pred_new,
        "recommended_target": recommended_target,
        "preflight_decision": str(pf_res.get("decision") or "PASS"),
        "preflight_findings": pf_res.get("findings") or [],
        "redacted_count": int(pf_res.get("redacted_count", 0)),
    }
