from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from typing import Any, Dict, Optional

from .config import DEFAULT_PORT
from .preflight_filter import PreflightFilter


def _query_local_hud(endpoint: str, payload: Dict[str, Any], port: int = DEFAULT_PORT, timeout: float = 0.35) -> Optional[Dict[str, Any]]:
    url = f"http://127.0.0.1:{port}{endpoint}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return None


def _format_findings_markdown(res: Dict[str, Any], blocked: bool) -> str:
    findings = res.get("findings") or []
    header = (
        "🛑 **KV Cache HUD Guard — ĐÃ CHẶN TRƯỚC KHI GỬI LÊN SERVER**"
        if blocked
        else "⚠️ **KV Cache HUD Guard — Cảnh báo tiền gửi**"
    )
    lines = [header]
    for item in findings[:4]:
        lines.append(f"- `{item.get('rule_id')}`: {item.get('label')} — *{item.get('suggestion', '')}*")
    if res.get("redacted_count", 0) > 0:
        lines.append("- Gợi ý: Mở tab **Điều phối & Bảo vệ** trên Web HUD để che bí mật 1-click rồi gửi lại.")
    return "\n".join(lines)


def process_antigravity_pre_invocation(payload: Dict[str, Any], port: int = DEFAULT_PORT) -> Dict[str, Any]:
    prompt_text = str(payload.get("lastUserInput") or "")
    model_name = str(payload.get("modelName") or "")
    conv_id = str(payload.get("conversationId") or "")
    workspace_paths = payload.get("workspacePaths") or []

    req_body = {
        "text": prompt_text,
        "model_name": model_name,
        "conversation_id": conv_id,
        "workspace_paths": workspace_paths,
        "source": "antigravity_hook",
        "include_tier_hint": True,
    }
    res = _query_local_hud("/api/preflight_check", req_body, port=port)
    if res is None:
        pf = PreflightFilter()
        res = pf.evaluate(prompt_text, model_name=model_name, source="antigravity_hook", record_event=True)

    decision = str(res.get("decision") or "PASS")
    if decision == "BLOCK":
        return {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": _format_findings_markdown(res, blocked=True),
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }

    notes = []
    if decision == "WARN":
        notes.append(_format_findings_markdown(res, blocked=False))
    tier_hint = str(res.get("tier_hint") or "").strip()
    if tier_hint:
        notes.append(tier_hint)

    if notes:
        # Leave systemMessage empty so the model never reads this UI note and KV Cache prefix stays intact.
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {"user_markdown": "\n\n".join(notes)},
                    }
                }
            ],
            "terminationBehavior": "",
        }
    return {}


def process_antigravity_pre_tool(payload: Dict[str, Any]) -> Dict[str, Any]:
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    model_name = str(payload.get("modelName") or "")

    pf = PreflightFilter()
    res = pf.evaluate_tool_call(tool_name, args, model_name=model_name)
    decision = str(res.get("decision") or "PASS")
    findings = res.get("findings") or []
    if decision == "BLOCK":
        reason = "; ".join(f"{f.get('rule_id')}: {f.get('label')}" for f in findings[:3])
        return {"decision": "deny", "reason": f"[KV Cache HUD Guard] Đã chặn công cụ: {reason}"}
    if decision == "WARN":
        reason = "; ".join(f"{f.get('rule_id')}: {f.get('label')}" for f in findings[:3])
        return {"decision": "ask", "reason": f"[KV Cache HUD Guard] Kiểm tra rủi ro secret/chính sách: {reason}"}
    return {"decision": "allow"}


def process_claude_prompt_hook(payload: Dict[str, Any], port: int = DEFAULT_PORT) -> tuple[int, str]:
    prompt_text = str(payload.get("prompt") or payload.get("lastUserInput") or "")
    model_name = str(payload.get("model") or payload.get("modelName") or "claude")
    req_body = {
        "text": prompt_text,
        "model_name": model_name,
        "source": "claude_hook",
        "include_tier_hint": False,
    }
    res = _query_local_hud("/api/preflight_check", req_body, port=port)
    if res is None:
        pf = PreflightFilter()
        res = pf.evaluate(prompt_text, model_name=model_name, source="claude_hook", record_event=True)

    if str(res.get("decision")) == "BLOCK":
        return 2, _format_findings_markdown(res, blocked=True)
    return 0, ""


def main() -> None:
    parser = argparse.ArgumentParser(description="KV Cache HUD Pre-Invocation & Tool Hook Gate")
    parser.add_argument("--client", choices=("antigravity", "claude"), default="antigravity")
    parser.add_argument("--event", choices=("PreInvocation", "PreToolUse", "UserPromptSubmit"), default="PreInvocation")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()

    raw_in = sys.stdin.read().strip()
    try:
        payload = json.loads(raw_in) if raw_in else {}
    except json.JSONDecodeError:
        payload = {}

    if args.client == "claude" or args.event == "UserPromptSubmit":
        code, err_msg = process_claude_prompt_hook(payload, port=args.port)
        if err_msg:
            sys.stderr.write(err_msg + "\n")
        sys.exit(code)

    event_name = str(payload.get("hookEventName") or args.event)
    if event_name == "PreToolUse":
        out = process_antigravity_pre_tool(payload)
    else:
        out = process_antigravity_pre_invocation(payload, port=args.port)

    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
