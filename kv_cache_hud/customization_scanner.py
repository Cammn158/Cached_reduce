from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import project_root_dir

HUD_HOOK_KEY = "kv-cache-hud-guard"
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


def default_gemini_config_dir() -> Path:
    env_dir = os.environ.get("GEMINI_CONFIG_HOME")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "config"


def resolve_console_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.exists():
            return str(sibling)
    found = shutil.which("python")
    return found or str(exe)


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


def _parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    meta: Dict[str, str] = {}
    current_key = ""
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith((" ", "\t")):
            k, v = line.split(":", 1)
            current_key = k.strip()
            val = v.strip().strip('"').strip("'")
            meta[current_key] = "" if val in (">-", ">", "|", "|-") else val
        elif current_key and line.startswith((" ", "\t")):
            chunk = line.strip()
            meta[current_key] = (meta.get(current_key, "") + " " + chunk).strip()
    return meta, text[m.end() :]


def _scan_rule_file(path: Path, scope: str, default_trigger: str = "always_on") -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    meta, _ = _parse_frontmatter(raw)
    trigger = (meta.get("trigger") or default_trigger).strip()
    return {
        "name": path.name,
        "path": str(path),
        "scope": scope,
        "trigger": trigger,
        "always_on": trigger == "always_on",
        "est_tokens": _estimate_tokens(raw),
        "bytes": len(raw.encode("utf-8", errors="ignore")),
        "description": meta.get("description", "")[:160],
    }


def _scan_skills_dir(skills_dir: Path, scope: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    if not skills_dir.is_dir():
        return items
    for child in sorted(skills_dir.iterdir()):
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            raw = skill_md.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        meta, _ = _parse_frontmatter(raw)
        desc = meta.get("description", "")
        meta_overhead = _estimate_tokens(f"{meta.get('name', child.name)}: {desc}")
        items.append(
            {
                "name": meta.get("name") or child.name,
                "path": str(skill_md),
                "scope": scope,
                "description": desc[:180],
                "meta_tokens": meta_overhead,
                "full_tokens": _estimate_tokens(raw),
            }
        )
    return items


def _read_hooks_file(path: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    if not path.is_file():
        return {}, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, []
    if not isinstance(raw, dict):
        return {}, []
    summary: List[Dict[str, Any]] = []
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        events = [k for k in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "PostInvocation", "Stop") if k in spec]
        summary.append(
            {
                "name": str(name),
                "enabled": bool(spec.get("enabled", True)),
                "events": events,
                "path": str(path),
            }
        )
    return raw, summary


def scan_customizations(
    workspace_path: Optional[Path] = None,
    config_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg_dir = config_dir or default_gemini_config_dir()
    rules: List[Dict[str, Any]] = []
    skills: List[Dict[str, Any]] = []
    hooks_list: List[Dict[str, Any]] = []
    mcp_servers: List[str] = []

    global_gemini = _scan_rule_file(cfg_dir / "GEMINI.md", scope="global", default_trigger="always_on")
    if global_gemini:
        rules.append(global_gemini)
    skills.extend(_scan_skills_dir(cfg_dir / "skills", scope="global"))

    global_hooks_path = cfg_dir / "hooks.json"
    global_hooks_raw, global_hooks = _read_hooks_file(global_hooks_path)
    hooks_list.extend(global_hooks)

    mcp_path = cfg_dir / "mcp_config.json"
    if mcp_path.is_file():
        try:
            mcp_raw = json.loads(mcp_path.read_text(encoding="utf-8"))
            if isinstance(mcp_raw, dict):
                servers = mcp_raw.get("mcpServers") if isinstance(mcp_raw.get("mcpServers"), dict) else mcp_raw
                if isinstance(servers, dict):
                    mcp_servers = sorted(str(k) for k in servers.keys())
        except (OSError, json.JSONDecodeError):
            pass

    has_workspace_model_rule = False
    ws_str = ""
    if workspace_path and workspace_path.is_dir():
        ws_str = str(workspace_path)
        for fname in ("GEMINI.md", "AGENTS.md"):
            item = _scan_rule_file(workspace_path / fname, scope="workspace", default_trigger="always_on")
            if item:
                rules.append(item)

        for agents_dir_name in (".agents", ".agent"):
            adir = workspace_path / agents_dir_name
            rdir = adir / "rules"
            if rdir.is_dir():
                for md in sorted(rdir.glob("*.md")):
                    item = _scan_rule_file(md, scope="workspace", default_trigger="always_on")
                    if item:
                        rules.append(item)
                        if md.name.lower() == "model-strategy.md":
                            has_workspace_model_rule = True
            skills.extend(_scan_skills_dir(adir / "skills", scope="workspace"))
            _, ws_hooks = _read_hooks_file(adir / "hooks.json")
            hooks_list.extend(ws_hooks)

    always_on_tokens = sum(r["est_tokens"] for r in rules if r["always_on"])
    skill_meta_tokens = sum(s["meta_tokens"] for s in skills)
    hud_hook_spec = global_hooks_raw.get(HUD_HOOK_KEY) if isinstance(global_hooks_raw, dict) else None
    hud_hook_installed = isinstance(hud_hook_spec, dict)
    hud_hook_enabled = bool(hud_hook_spec.get("enabled", True)) if hud_hook_installed else False
    hud_tool_guard = bool(hud_hook_spec.get("PreToolUse")) if hud_hook_installed else False

    return {
        "workspace_path": ws_str,
        "config_dir": str(cfg_dir),
        "rules": rules,
        "skills": skills,
        "hooks": hooks_list,
        "mcp_servers": mcp_servers,
        "always_on_tokens": always_on_tokens,
        "skill_meta_tokens": skill_meta_tokens,
        "total_fixed_overhead_tokens": always_on_tokens + skill_meta_tokens,
        "overhead_warning": (always_on_tokens + skill_meta_tokens) > 2500,
        "has_model_strategy_skill": any(s["name"] == "model-strategy" for s in skills),
        "has_workspace_model_rule": has_workspace_model_rule,
        "hud_hook": {
            "installed": hud_hook_installed,
            "enabled": hud_hook_enabled,
            "tool_guard": hud_tool_guard,
            "hooks_path": str(global_hooks_path),
        },
        "claude_hook_snippet": build_claude_hook_snippet(),
    }


def _build_hook_command(event: str, port: int = 3380) -> str:
    py_exe = resolve_console_python()
    proj = str(project_root_dir())
    if sys.platform == "win32":
        return f'cd /d "{proj}" && "{py_exe}" -m kv_cache_hud.hook_gate --event {event} --port {port}'
    return f'cd "{proj}" && "{py_exe}" -m kv_cache_hud.hook_gate --event {event} --port {port}'


def build_claude_hook_snippet(port: int = 3380) -> str:
    py_exe = resolve_console_python()
    proj = str(project_root_dir())
    cmd = (
        f'cd /d "{proj}" && "{py_exe}" -m kv_cache_hud.hook_gate --client claude --event UserPromptSubmit --port {port}'
        if sys.platform == "win32"
        else f'cd "{proj}" && "{py_exe}" -m kv_cache_hud.hook_gate --client claude --event UserPromptSubmit --port {port}'
    )
    snippet = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": cmd,
                            "timeout": 5,
                        }
                    ]
                }
            ]
        }
    }
    return json.dumps(snippet, ensure_ascii=False, indent=2)


def install_or_toggle_hud_hooks(
    enabled: bool = True,
    include_tool_guard: bool = True,
    remove: bool = False,
    port: int = 3380,
    hooks_path: Optional[Path] = None,
) -> Dict[str, Any]:
    target = hooks_path or (default_gemini_config_dir() / "hooks.json")
    existing: Dict[str, Any] = {}
    if target.is_file():
        try:
            parsed = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"Không thể đọc hooks.json hiện tại: {exc}", "hooks_path": str(target)}
        backup = target.with_suffix(".json.bak")
        try:
            shutil.copy2(target, backup)
        except OSError:
            pass

    if remove:
        existing.pop(HUD_HOOK_KEY, None)
    else:
        entry: Dict[str, Any] = {
            "enabled": bool(enabled),
            "PreInvocation": [
                {
                    "type": "command",
                    "command": _build_hook_command("PreInvocation", port=port),
                    "timeout": 5,
                }
            ],
        }
        if include_tool_guard:
            entry["PreToolUse"] = [
                {
                    "matcher": "run_command|read_file|view_file",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _build_hook_command("PreToolUse", port=port),
                            "timeout": 5,
                        }
                    ],
                }
            ]
        existing[HUD_HOOK_KEY] = entry

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)
    except OSError as exc:
        return {"ok": False, "error": f"Không thể ghi hooks.json: {exc}", "hooks_path": str(target)}

    action = "Đã gỡ hook" if remove else ("Đã bật hook" if enabled else "Đã tạm tắt hook")
    return {
        "ok": True,
        "message": f"{action} `{HUD_HOOK_KEY}` tại {target}. Khởi động phiên Antigravity mới để áp dụng ngay.",
        "hooks_path": str(target),
        "installed": not remove,
        "enabled": (not remove) and bool(enabled),
        "tool_guard": (not remove) and bool(include_tool_guard),
    }


def detect_workspace_stack(workspace_path: Path) -> str:
    markers = []
    if not workspace_path.is_dir():
        return "Multi-language"
    checks = (
        ("pyproject.toml", "Python"),
        ("requirements.txt", "Python"),
        ("package.json", "Node/JS"),
        ("CMakeLists.txt", "C/C++"),
        ("Makefile", "C/C++"),
        ("platformio.ini", "Embedded/ESP"),
        ("Cargo.toml", "Rust"),
        ("go.mod", "Go"),
    )
    for fname, label in checks:
        if (workspace_path / fname).exists() and label not in markers:
            markers.append(label)
    if not markers:
        for child in list(workspace_path.iterdir())[:20]:
            if child.is_dir():
                for fname, label in checks:
                    if (child / fname).exists() and label not in markers:
                        markers.append(label)
    return " + ".join(markers[:3]) if markers else "Workspace"


def render_model_strategy_rule(workspace_path: Path, project_name: str = "") -> str:
    pname = (project_name or workspace_path.name or "Project").strip()
    stack = detect_workspace_stack(workspace_path)
    return (
        "---\n"
        "trigger: always_on\n"
        "---\n\n"
        f"# ĐIỀU PHỐI MODEL & QUOTA: {pname} ({stack})\n\n"
        "## 1. Bản đồ Model theo Pha\n"
        "- **Kiến trúc / Thuật toán / Bug sâu:** `Gemini 4 Carbon` / `Argon` (`High`) — chốt thiết kế đa module, đồng bộ luồng, gỡ lỗi gốc.\n"
        "- **Code chính / Refactor:** `Gemini 4 Neon` (`Medium`/`High`) hoặc `Orchestrator` (`Neon` + `Hydrogen`) — cài đặt tính năng lõi và review.\n"
        "- **Build / Test / Boilerplate / Docs:** `Gemini 4 Hydrogen` (`Low`/`Medium`) — chạy test, sửa warning/cú pháp, cập nhật Markdown.\n"
        "- **Subagents & Slash Commands:** `research` (quét rộng), `browser` (`flash`, UI); `/boost` (1 bug lõi kẹt >2 lượt), `/swarm` (mảng độc lập song song — ghi rõ model worker trong prompt), `/teamwork` (dự án dài nhiều chặng), `/goal` (chạy tự chủ dài — khóa phạm vi trước, tránh treo `Carbon XHigh`).\n\n"
        "## 2. Kỷ luật Nhắc Chuyển Model (Có xét KV Cache)\n"
        "- Không nhắc lặp lại nếu vẫn ở cùng một pha hoặc đang giữ KV Cache ấm giữa bước.\n"
        "- Chỉ chèn 1 dòng `💡 Gợi ý đổi Model trên UI: ...` ở cuối phản hồi khi:\n"
        "  1. **Giảm tải:** Chốt xong kiến trúc/kế hoạch hoặc gỡ xong bug gốc → hạ xuống `Neon` / `Hydrogen` ở pha tiếp theo.\n"
        "  2. **Nâng cấp:** Kẹt cùng 1 lỗi > 2 lượt hoặc sửa chạm >= 3 module phức tạp → nâng `Neon (High)` / `Carbon (High)`, hoặc bật `/boost` / `/swarm`.\n"
        "  3. **Lệch độ khó:** Chỉ chạy test, sửa cú pháp, boilerplate, tài liệu → dùng `Hydrogen (Low/Medium)`.\n"
    )


def write_workspace_model_strategy_rule(workspace_path: Path, project_name: str = "") -> Dict[str, Any]:
    if not workspace_path.is_dir():
        return {"ok": False, "error": f"Thư mục workspace không tồn tại: {workspace_path}"}
    target = workspace_path / ".agents" / "rules" / "model-strategy.md"
    content = render_model_strategy_rule(workspace_path, project_name=project_name)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"Không thể ghi rule: {exc}"}
    return {
        "ok": True,
        "path": str(target),
        "est_tokens": _estimate_tokens(content),
        "content": content,
    }
