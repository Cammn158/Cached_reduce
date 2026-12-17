from __future__ import annotations

import json
import os
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import default_antigravity_dir, project_root_dir

HUD_HOOK_KEY = "kv-cache-hud-guard"
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)
_VOLATILE_RULE_RE = re.compile(
    r"(?:\{\{\s*(?:date|time|now|timestamp|uuid|random)\s*\}\}|"
    r"\b(?:current_time|datetime\.now|Date\.now\(\))\b|"
    r"\b20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)


def default_gemini_config_dir() -> Path:
    env_dir = os.environ.get("GEMINI_CONFIG_HOME")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "config"


def resolve_console_python() -> str:
    raw = (sys.executable or "").strip()
    if raw:
        exe = Path(raw)
        if exe.name.lower() == "pythonw.exe":
            sibling = exe.with_name("python.exe")
            if sibling.is_file():
                return str(sibling)
        if exe.is_file():
            return str(exe)
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found and "windowsapps" not in found.lower():
            return found
    return raw or shutil.which("python") or shutil.which("python3") or "python"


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
    meta, body = _parse_frontmatter(raw)
    trigger = (meta.get("trigger") or default_trigger).strip()
    volatile_match = _VOLATILE_RULE_RE.search(body)
    return {
        "name": path.name,
        "path": str(path),
        "scope": scope,
        "trigger": trigger,
        "always_on": trigger == "always_on",
        "est_tokens": _estimate_tokens(raw),
        "bytes": len(raw.encode("utf-8", errors="ignore")),
        "description": meta.get("description", "")[:160],
        "volatile_prefix_risk": bool(volatile_match),
        "volatile_excerpt": volatile_match.group(0)[:48] if volatile_match else "",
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


def _read_mcp_servers_meta(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    servers = raw.get("mcpServers") if isinstance(raw.get("mcpServers"), dict) else raw
    if not isinstance(servers, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in servers.items():
        spec = v if isinstance(v, dict) else {}
        out[str(k)] = {
            "eager": bool(spec.get("eager") or spec.get("alwaysLoad") or spec.get("loadingMode") == "eager"),
        }
    return out


def _audit_mcp_schemas(
    agy_dir: Path,
    configured_servers: List[str],
    eager_servers: Optional[set[str]] = None,
) -> Tuple[List[Dict[str, Any]], int, int]:
    eager_set = {s.lower() for s in (eager_servers or set())}
    breakdown: List[Dict[str, Any]] = []
    measured_names: set[str] = set()
    mcp_dir = agy_dir / "mcp"
    if mcp_dir.is_dir():
        for child in sorted(mcp_dir.iterdir()):
            if not child.is_dir():
                continue
            tool_files = sorted(child.glob("*.json"))
            schema_bytes = 0
            tool_names: List[str] = []
            for tf in tool_files:
                tool_names.append(tf.stem)
                try:
                    schema_bytes += tf.stat().st_size
                except OSError:
                    continue
            instr_bytes = 0
            instr_file = child / "instructions.md"
            if instr_file.is_file():
                try:
                    instr_bytes = instr_file.stat().st_size
                except OSError:
                    instr_bytes = 0

            disk_schema_tokens = max(1, (schema_bytes + instr_bytes) // 4) if (schema_bytes + instr_bytes) > 0 else 0
            # Antigravity Lazy MCP servers inject only tool names into <mcp_servers>, not full JSON schemas per turn.
            listing_text = f"# {child.name}\nLazy:\n" + "\n".join(tool_names)
            lazy_per_turn_tokens = _estimate_tokens(listing_text) if tool_names else 0
            is_eager = child.name.lower() in eager_set
            per_turn_tokens = disk_schema_tokens if is_eager else lazy_per_turn_tokens

            measured_names.add(child.name.lower())
            breakdown.append(
                {
                    "server": child.name,
                    "tool_count": len(tool_files),
                    "loading_mode": "eager" if is_eager else "lazy",
                    "est_tokens": per_turn_tokens,
                    "lazy_disk_tokens": 0 if is_eager else disk_schema_tokens,
                    "source": "measured_eager" if is_eager else "measured_lazy_listing",
                }
            )

    for srv in configured_servers:
        low = srv.lower()
        if low in measured_names or any(m.endswith(f"_{low}") or m == low for m in measured_names):
            continue
        breakdown.append(
            {
                "server": srv,
                "tool_count": 0,
                "loading_mode": "unknown",
                "est_tokens": 0,
                "lazy_disk_tokens": 0,
                "source": "unmeasured_config_only",
            }
        )

    breakdown.sort(
        key=lambda x: (int(x["est_tokens"]), int(x["lazy_disk_tokens"]), int(x["tool_count"])),
        reverse=True,
    )
    total_per_turn_tokens = sum(int(item["est_tokens"]) for item in breakdown)
    total_lazy_disk_tokens = sum(int(item["lazy_disk_tokens"]) for item in breakdown)
    return breakdown, total_per_turn_tokens, total_lazy_disk_tokens


def scan_customizations(
    workspace_path: Optional[Path] = None,
    config_dir: Optional[Path] = None,
    antigravity_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg_dir = config_dir or default_gemini_config_dir()
    agy_dir = antigravity_dir or default_antigravity_dir()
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

    global_mcp_meta = _read_mcp_servers_meta(cfg_dir / "mcp_config.json")
    mcp_servers.extend(global_mcp_meta.keys())
    eager_servers: set[str] = {k for k, v in global_mcp_meta.items() if v.get("eager")}

    plugin_hud_hook_spec: Optional[Dict[str, Any]] = None
    plugin_hud_hooks_path: Optional[Path] = None
    plugins_dir = cfg_dir / "plugins"
    if plugins_dir.is_dir():
        for pdir in sorted(plugins_dir.iterdir()):
            if not pdir.is_dir():
                continue
            p_rules_dir = pdir / "rules"
            if p_rules_dir.is_dir():
                for md in sorted(p_rules_dir.glob("*.md")):
                    p_rule = _scan_rule_file(md, scope=f"plugin:{pdir.name}", default_trigger="always_on")
                    if p_rule:
                        rules.append(p_rule)
            skills.extend(_scan_skills_dir(pdir / "skills", scope=f"plugin:{pdir.name}"))
            p_hooks_path = pdir / "hooks.json"
            p_hooks_raw, p_hooks = _read_hooks_file(p_hooks_path)
            hooks_list.extend(p_hooks)
            if pdir.name == "kv-cache-hud" and isinstance(p_hooks_raw.get(HUD_HOOK_KEY), dict):
                plugin_hud_hook_spec = p_hooks_raw[HUD_HOOK_KEY]
                plugin_hud_hooks_path = p_hooks_path
            for srv_name, srv_meta in _read_mcp_servers_meta(pdir / "mcp_config.json").items():
                qualified = f"{pdir.name}_{srv_name}"
                if qualified not in mcp_servers:
                    mcp_servers.append(qualified)
                if srv_meta.get("eager"):
                    eager_servers.add(qualified)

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
            for srv_name, srv_meta in _read_mcp_servers_meta(adir / "mcp_config.json").items():
                if srv_name not in mcp_servers:
                    mcp_servers.append(srv_name)
                if srv_meta.get("eager"):
                    eager_servers.add(srv_name)

    mcp_servers = sorted(set(mcp_servers))
    mcp_breakdown, mcp_schema_tokens, mcp_lazy_disk_tokens = _audit_mcp_schemas(
        agy_dir, mcp_servers, eager_servers=eager_servers
    )

    always_on_tokens = sum(r["est_tokens"] for r in rules if r["always_on"])
    skill_meta_tokens = sum(s["meta_tokens"] for s in skills)
    total_shadow_tax = always_on_tokens + skill_meta_tokens + mcp_schema_tokens

    shadow_findings: List[Dict[str, Any]] = []
    for r in rules:
        if r["always_on"] and int(r["est_tokens"]) >= 1200:
            shadow_findings.append(
                {
                    "code": "RULE_BLOAT",
                    "severity": "warn",
                    "target": r["name"],
                    "tokens": int(r["est_tokens"]),
                    "message": (
                        f"Rule `always_on` {r['name']} ({r['scope']}) nặng ~{r['est_tokens']:,} tok ở MỌI bước. "
                        "Nên tách bớt sang `trigger: model_decision` hoặc SKILL.md."
                    ),
                }
            )
        if r["always_on"] and r.get("volatile_prefix_risk"):
            shadow_findings.append(
                {
                    "code": "DYNAMIC_PREFIX_RISK",
                    "severity": "high",
                    "target": r["name"],
                    "tokens": int(r["est_tokens"]),
                    "message": (
                        f"Rule {r['name']} chứa mẫu động (`{r.get('volatile_excerpt', '')}`) có nguy cơ làm vỡ KV Cache Prefix."
                    ),
                }
            )
    for item in mcp_breakdown:
        if int(item["est_tokens"]) >= 1500 or int(item["tool_count"]) >= 10:
            is_lazy = item.get("loading_mode") == "lazy"
            msg = (
                f"MCP Lazy `{item['server']}` ({item['tool_count']} tools) chiếm ~{item['est_tokens']:,} tok tên tool/lượt "
                f"(và ~{item['lazy_disk_tokens']:,} tok schema trên đĩa khi gọi on-demand)."
                if is_lazy
                else (
                    f"MCP `{item['server']}` ({item['tool_count']} tools) chiếm ~{item['est_tokens']:,} tok schema nền mỗi turn. "
                    "Tắt nếu không dùng trong workspace này."
                )
            )
            shadow_findings.append(
                {
                    "code": "MCP_SCHEMA_TAX",
                    "severity": "warn",
                    "target": str(item["server"]),
                    "tokens": int(item["est_tokens"]),
                    "message": msg,
                }
            )

    shadow_tax = {
        "always_on_rules_tokens": always_on_tokens,
        "skill_meta_tokens": skill_meta_tokens,
        "mcp_schema_tokens": mcp_schema_tokens,
        "mcp_lazy_disk_tokens": mcp_lazy_disk_tokens,
        "total_shadow_tax_tokens": total_shadow_tax,
        "tax_per_1000_steps": total_shadow_tax * 1000,
        "mcp_breakdown": mcp_breakdown,
        "findings": shadow_findings,
        "high_tax_warning": total_shadow_tax > 4000,
    }

    global_hud_spec = global_hooks_raw.get(HUD_HOOK_KEY) if isinstance(global_hooks_raw, dict) else None
    if isinstance(plugin_hud_hook_spec, dict):
        hud_hook_spec = plugin_hud_hook_spec
        hud_hooks_path_out = str(plugin_hud_hooks_path)
        managed_by_plugin = True
    else:
        hud_hook_spec = global_hud_spec
        hud_hooks_path_out = str(global_hooks_path)
        managed_by_plugin = False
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
        "mcp_schema_tokens": mcp_schema_tokens,
        "mcp_lazy_disk_tokens": mcp_lazy_disk_tokens,
        "total_fixed_overhead_tokens": always_on_tokens + skill_meta_tokens,
        "shadow_tax": shadow_tax,
        "overhead_warning": total_shadow_tax > 2500,
        "has_model_strategy_skill": any(s["name"] == "model-strategy" for s in skills),
        "has_workspace_model_rule": has_workspace_model_rule,
        "hud_hook": {
            "installed": hud_hook_installed,
            "enabled": hud_hook_enabled,
            "tool_guard": hud_tool_guard,
            "managed_by_plugin": managed_by_plugin,
            "hooks_path": hud_hooks_path_out,
        },
        "claude_hook_snippet": build_claude_hook_snippet(),
    }


_TOOL_HOOK_MATCHER = (
    "read_file|view_file|run_command|edit_file|write_file|write_to_file|"
    "replace_file_content|multi_replace_file_content|call_mcp_tool|search_web"
)


def _build_hook_command(event: str) -> str:
    py_exe = resolve_console_python()
    proj = str(project_root_dir())
    if sys.platform == "win32":
        return f'set "PYTHONPATH={proj}" && set "PYTHONUTF8=1" && "{py_exe}" -m kv_cache_hud.hook_gate --event {event}'
    return f'PYTHONPATH="{proj}" PYTHONUTF8=1 "{py_exe}" -m kv_cache_hud.hook_gate --event {event}'


def build_claude_hook_snippet() -> str:
    py_exe = resolve_console_python()
    proj = str(project_root_dir())
    cmd = (
        f'set "PYTHONPATH={proj}" && set "PYTHONUTF8=1" && "{py_exe}" -m kv_cache_hud.hook_gate --client claude --event UserPromptSubmit'
        if sys.platform == "win32"
        else f'PYTHONPATH="{proj}" PYTHONUTF8=1 "{py_exe}" -m kv_cache_hud.hook_gate --client claude --event UserPromptSubmit'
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
        if hooks_path is None and enabled:
            plugin_hooks = default_gemini_config_dir() / "plugins" / "kv-cache-hud" / "hooks.json"
            if plugin_hooks.is_file():
                # Avoid double-firing hooks when the Antigravity plugin already ships hooks.json; persist cleanup.
                had_dup = HUD_HOOK_KEY in existing
                existing.pop(HUD_HOOK_KEY, None)
                if had_dup and target.is_file():
                    try:
                        tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                        try:
                            tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                            os.replace(tmp, target)
                        finally:
                            if tmp.exists():
                                tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                return {
                    "ok": True,
                    "message": (
                        "Plugin KenShield Defender đã quản lý sẵn 6 Lifecycle Hooks tại "
                        f"{plugin_hooks}. Không cần ghi đúp vào hooks.json toàn cục."
                    ),
                    "hooks_path": str(plugin_hooks),
                    "installed": True,
                    "enabled": True,
                    "tool_guard": True,
                    "managed_by_plugin": True,
                }
        entry: Dict[str, Any] = {
            "enabled": bool(enabled),
            "SessionStart": [
                {
                    "type": "command",
                    "command": _build_hook_command("SessionStart"),
                    "timeout": 5,
                }
            ],
            "PreInvocation": [
                {
                    "type": "command",
                    "command": _build_hook_command("PreInvocation"),
                    "timeout": 5,
                }
            ],
            "PostInvocation": [
                {
                    "type": "command",
                    "command": _build_hook_command("PostInvocation"),
                    "timeout": 5,
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": _build_hook_command("Stop"),
                    "timeout": 5,
                }
            ],
        }
        if include_tool_guard:
            entry["PreToolUse"] = [
                {
                    "matcher": _TOOL_HOOK_MATCHER,
                    "hooks": [
                        {
                            "type": "command",
                            "command": _build_hook_command("PreToolUse"),
                            "timeout": 5,
                        }
                    ],
                }
            ]
            entry["PostToolUse"] = [
                {
                    "matcher": _TOOL_HOOK_MATCHER,
                    "hooks": [
                        {
                            "type": "command",
                            "command": _build_hook_command("PostToolUse"),
                            "timeout": 5,
                        }
                    ],
                }
            ]
        existing[HUD_HOOK_KEY] = entry

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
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
