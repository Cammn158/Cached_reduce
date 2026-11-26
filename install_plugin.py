from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

from kv_cache_hud.config import project_root_dir
from kv_cache_hud.customization_scanner import default_gemini_config_dir, resolve_console_python

PLUGIN_NAME = "kv-cache-hud"

SKILL_MD = """---
name: kv-cache-ops
description: >-
  KenShield Defender operations: monitor KV Cache, 5-minute TPU TTL, Shadow Tax
  overhead, Output Diet, Duplicate-Read blocks, Task Spend Cap, and Smart Handoff.
---

# KenShield Defender — Context & Quota Operations

Use the bundled KenShield Defender MCP tools whenever the user asks about token usage,
KV Cache hit rate, TTL countdown, Shadow Tax overhead, context bloat, or wants to hand off
an expired/heavy conversation cleanly:

1. **Open interactive HUD:** Call `open_hud` (optionally passing `tab`: `overview`,
   `projects`, `steps`, `network`, or `agent`). Opens KenShield Defender in the
   Antigravity Side Pane (`aux_pane`).
2. **Fast self-check before heavy operations:** Call `get_cache_health` to inspect
   `context_tokens`, `cache_pct`, `ttl_remaining_s`, `shadow_tax_tokens`, `miss_count`,
   `bloat_steps`, and `recommended_action` (`HEALTHY`, `KEEP_WARM_SOON`, `WATCH_BLOAT`, `HANDOFF_NOW`).
3. **Act on `HANDOFF_NOW`:** When `ttl_remaining_s == 0` and `context_tokens >= 50000`,
   advise opening a fresh session via the 1-click **Sang phiên mới** button or
   calling `get_cache_health(include_handoff_hint=True)` to produce a compact summary.
"""

PLUGIN_RULES_MD = """# KenShield Defender — Token & Context Diet

- Prefer `code_outline` and `read_symbol` before reading large files in full; avoid re-reading unchanged files already in context.
- Keep shell commands bounded (`git log -n 20`, `git diff --stat`, targeted test paths); avoid dumping raw multi-thousand-line logs into context.
- Run a minimal test/build/lint check after editing source code before concluding.
- When blocked by a KenShield hook (Cold-Cache Guard, Duplicate-Read Guard, Task Spend Cap, Doom-Loop Breaker), respect the stop signal and summarize state concisely.
- When coordinating `/swarm` runs, keep coordinator context slim: rely on concise worker board summaries instead of pulling full worker code or raw logs into coordinator context.
"""

PLUGIN_README = """# KenShield Defender (Antigravity Plugin)

Consumer-first Context Diet, Anti-Burn & KV Cache Defense Suite for Antigravity.

## Surfaces
- **Side Pane (`+` menu -> `KenShield Defender`):** Docked live HUD alongside active chat with 1-click **Sang phiên mới** (Handoff), Shadow Tax audit, and clickable workspace file links.
- **Sidebar (`KenShield Defender`):** Full-page multi-session parallel dashboard.
- **Lifecycle Hooks (`hooks.json`):** `PreInvocation` Cold-Cache & DLP guard, `PreToolUse` Duplicate-Read Interceptor, Task Spend Cap, Doom-Loop Breaker, and Terminal Output Diet (`cmd_filter`), `PostToolUse` read-cache & FSM tracking, and `Stop` turn budget reset.
"""


def _build_plugin_json() -> Dict[str, Any]:
    return {
        "name": PLUGIN_NAME,
        "displayName": "KenShield Defender",
        "version": "3.0.0",
        "description": (
            "Consumer-first Anti-Burn & Context Diet OS for Antigravity: Terminal Output Diet, "
            "Duplicate-Read Interceptor, Task Spend Cap, Shadow Tax Auditor, Cold-Cache Guard, "
            "Doom-Loop Breaker, and 1-click Smart Handoff."
        ),
        "logo": "assets/logo.png",
        "suggestedPrompts": [
            "Mở KenShield Defender để theo dõi KV Cache, TTL 5 phút và thuế nền Shadow Tax",
            "Kiểm tra sức khỏe ngữ cảnh, Shadow Tax MCP/rules và các bước gây bloat",
            "Tạo Smart Handoff (kèm git diff & checklist) để cắt lỗ sang phiên mới",
        ],
    }


def _build_mcp_config(py_exe: str) -> Dict[str, Any]:
    return {
        "mcpServers": {
            "hud": {
                "command": py_exe,
                "args": [
                    "-m",
                    "kv_cache_hud.mcp_server",
                    "--data-dir",
                    "${PLUGIN_DATA}",
                    "--app-html",
                    "${PLUGIN_ROOT}/ui/app.html",
                ],
                "env": {
                    "PYTHONPATH": "${PLUGIN_ROOT}/src",
                    "PYTHONUTF8": "1",
                    "PLUGIN_ROOT": "${PLUGIN_ROOT}",
                    "PLUGIN_DATA": "${PLUGIN_DATA}",
                },
            }
        }
    }


def _build_hooks_json(py_exe: str) -> Dict[str, Any]:
    def _cmd(event: str) -> str:
        if sys.platform == "win32":
            return (
                f'set "PYTHONPATH=.\\src" && set "PYTHONUTF8=1" && '
                f'"{py_exe}" -m kv_cache_hud.hook_gate --event {event} --port 0'
            )
        return f'PYTHONPATH=./src PYTHONUTF8=1 "{py_exe}" -m kv_cache_hud.hook_gate --event {event} --port 0'

    return {
        "kv-cache-hud-guard": {
            "enabled": True,
            "SessionStart": [
                {
                    "type": "command",
                    "command": _cmd("SessionStart"),
                    "timeout": 5,
                }
            ],
            "PreInvocation": [
                {
                    "type": "command",
                    "command": _cmd("PreInvocation"),
                    "timeout": 5,
                }
            ],
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _cmd("PreToolUse"),
                            "timeout": 5,
                        }
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _cmd("PostToolUse"),
                            "timeout": 5,
                        }
                    ],
                }
            ],
            "PostInvocation": [
                {
                    "type": "command",
                    "command": _cmd("PostInvocation"),
                    "timeout": 5,
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": _cmd("Stop"),
                    "timeout": 5,
                }
            ],
        }
    }


def build_ui_bundle(root: Path) -> Path:
    ui_dir = root / "ui_mcp"
    out_html = ui_dir / "dist" / "app.html"
    npm_exe = shutil.which("npm.cmd") or shutil.which("npm")
    if npm_exe and (ui_dir / "package.json").is_file():
        if not (ui_dir / "node_modules").exists():
            install_cmd = "ci" if (ui_dir / "package-lock.json").is_file() else "install"
            subprocess.run([npm_exe, install_cmd], cwd=str(ui_dir), check=True)
        subprocess.run([npm_exe, "run", "build"], cwd=str(ui_dir), check=True)
    if not out_html.is_file():
        raise FileNotFoundError(f"Missing bundled MCP App HTML at {out_html}")
    return out_html


def install_plugin(target_dir: Path | None = None, skip_ui_build: bool = False) -> Path:
    root = project_root_dir()
    dest = target_dir or (default_gemini_config_dir() / "plugins" / PLUGIN_NAME)
    py_exe = resolve_console_python()

    app_html = (root / "ui_mcp" / "dist" / "app.html") if skip_ui_build else build_ui_bundle(root)
    if not app_html.is_file():
        raise FileNotFoundError(f"Bundled UI not found: {app_html}")

    dest.mkdir(parents=True, exist_ok=True)
    (dest / "assets").mkdir(exist_ok=True)
    (dest / "ui").mkdir(exist_ok=True)
    (dest / "rules").mkdir(exist_ok=True)
    (dest / "skills" / "kv-cache-ops").mkdir(parents=True, exist_ok=True)

    # Copy self-contained Python package in-place to avoid WinError 32 when live MCP server holds directory handle.
    pkg_src = root / "kv_cache_hud"
    pkg_dst = dest / "src" / "kv_cache_hud"
    pkg_dst.mkdir(parents=True, exist_ok=True)
    src_py_names = {p.name for p in pkg_src.glob("*.py")}
    for old_py in pkg_dst.glob("*.py"):
        if old_py.name not in src_py_names:
            try:
                old_py.unlink()
            except OSError:
                pass
    shutil.copytree(
        pkg_src,
        pkg_dst,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    shutil.copy2(app_html, dest / "ui" / "app.html")
    logo_src = root / "static" / "hud_logo.png"
    if logo_src.is_file():
        shutil.copy2(logo_src, dest / "assets" / "logo.png")

    (dest / "plugin.json").write_text(
        json.dumps(_build_plugin_json(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "mcp_config.json").write_text(
        json.dumps(_build_mcp_config(py_exe), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "hooks.json").write_text(
        json.dumps(_build_hooks_json(py_exe), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "skills" / "kv-cache-ops" / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (dest / "rules" / "AGENTS.md").write_text(PLUGIN_RULES_MD, encoding="utf-8")
    (dest / "README.md").write_text(PLUGIN_README, encoding="utf-8")
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and install KV Cache HUD as an Antigravity plugin")
    parser.add_argument("--target-dir", type=str, default="", help="Override plugin install directory")
    parser.add_argument("--skip-ui-build", action="store_true", help="Reuse existing ui_mcp/dist/app.html")
    args = parser.parse_args()

    target = Path(args.target_dir) if args.target_dir else None
    installed = install_plugin(target_dir=target, skip_ui_build=args.skip_ui_build)
    print(f"Installed Antigravity plugin at: {installed}")


if __name__ == "__main__":
    main()
