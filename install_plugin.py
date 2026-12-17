from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any, Dict

from kv_cache_hud import __version__
from kv_cache_hud.config import project_root_dir
from kv_cache_hud.customization_scanner import default_gemini_config_dir, resolve_console_python

PLUGIN_NAME = "kv-cache-hud"

SKILL_MD = """---
name: kv-cache-ops
description: >-
  KenShield Defender operations: monitor KV Cache, 5-minute TPU TTL, Shadow Tax
  overhead, Output Diet, Duplicate-Read blocks, Task Spend Cap, 0-LLM Code Graph
  (`graph_map`/`graph_impact`), and Smart Handoff.
---

# KenShield Defender — Context & Quota Operations

Use the bundled KenShield Defender MCP tools whenever the user asks about token usage,
KV Cache hit rate, TTL countdown, Shadow Tax overhead, context bloat, codebase impact
analysis, or wants to hand off an expired/heavy conversation cleanly:

1. **Open interactive HUD:** Call `open_hud` (optionally passing `tab`: `overview`,
   `projects`, `steps`, `network`, `agent`, or `promptlab`). Opens KenShield Defender
   in the Antigravity Side Pane (`aux_pane`) or Sidebar.
2. **Fast self-check before heavy operations:** Call `get_cache_health` to inspect
   `context_tokens`, `cache_pct`, `ttl_remaining_s`, `shadow_tax_tokens`, `miss_count`,
   `bloat_steps`, and `recommended_action` (`HEALTHY`, `KEEP_WARM_SOON`, `WATCH_BLOAT`, `HANDOFF_NOW`).
3. **Token-efficient codebase navigation (0-LLM):**
   - Call `graph_map` to see module clusters and top god nodes instead of scanning many files.
   - Call `graph_impact(target)` before editing to trace callers, blast radius, and targeted tests.
   - Call `code_outline` / `read_symbol` before reading large files in full.
4. **Act on `HANDOFF_NOW`:** When `ttl_remaining_s == 0` and context is heavy,
   advise opening a fresh session via the 1-click **Sang phiên mới** button or
   calling `get_cache_health(include_handoff_hint=True)` to produce a compact summary.
"""

DEBUG_SKILL_MD = """---
name: systematic-debugging-lite
description: >-
  Token-budgeted 4-step root-cause debugging for Antigravity (especially Free/limited
  quota tiers). Activate on-demand for stubborn bugs or when KenShield Doom-Loop Breaker
  flags >= 2 repeated failures instead of guessing patches.
---

# Systematic Debugging Lite (Zero-Burn Protocol)

Follow these 4 strict phases to fix bugs with minimal turns and zero trial-and-error burn:

1. **Reproduce with 1 Bounded Command:** Run the smallest failing test or minimal repro
   once. Capture the exact failing assertion, file, line, and exit code.
2. **Trace Root Cause via Graph & Symbols:** Do NOT grep the whole repo or read full files.
   Call `graph_impact` on the failing symbol/file to locate callers and upstream state,
   then inspect only the implicated functions with `read_symbol`.
3. **Form 1 Falsifiable Hypothesis & Minimal Diff:** State the root cause in 1–2 sentences
   and apply the smallest surgical fix (YAGNI — no unrelated refactors).
4. **Verify Before Completion:** Re-run the exact targeted failing test first, then run
   the affected test module from `graph_impact`'s `related_tests`. Never claim fixed
   without an observed exit code `0`.
"""

PLUGIN_RULES_MD = """# KenShield Defender — Token & Context Diet

- Prefer `graph_map`, `graph_impact`, `code_outline`, and `read_symbol` before broad grepping or reading large files; avoid re-reading unchanged files.
- Keep shell commands bounded (`git log -n 20`, `git diff --stat`, targeted tests); never dump raw multi-thousand-line logs.
- Apply minimal diffs (YAGNI) and run a targeted test/build check with exit code 0 before concluding.
- On KenShield blocks (Cold-Cache, Duplicate-Read, Spend Cap, Doom-Loop), stop immediately and switch to `systematic-debugging-lite` or summarize concisely.
- In `/swarm` runs, keep coordinator context slim: rely on concise worker summaries instead of full code/logs.
"""

PLUGIN_README = """# KenShield Defender (Antigravity Plugin)

Consumer-first Context Diet, Anti-Burn & KV Cache Defense Suite for Antigravity.

## Surfaces
- **Side Pane (`+` menu -> `KenShield Defender`):** Docked live HUD alongside active chat with 1-click **Sang phiên mới** (Handoff), Shadow Tax audit, and clickable workspace file links.
- **Sidebar (`KenShield Defender`):** Full-page multi-session parallel dashboard.
- **Lifecycle Hooks (`hooks.json`):** `PreInvocation` Cold-Cache & DLP guard, `PreToolUse` Duplicate-Read Interceptor, Task Spend Cap, Doom-Loop Breaker, and Terminal Output Diet (`cmd_filter`), `PostToolUse` read-cache & FSM tracking, and `Stop` turn budget reset.
"""


def _validate_ui_package_version(root: Path) -> str:
    pkg_json = root / "ui_mcp" / "package.json"
    if not pkg_json.is_file():
        return __version__
    try:
        parsed = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Failed to read {pkg_json}: {exc}") from exc
    ui_version = str(parsed.get("version") or "").strip()
    if ui_version != __version__:
        raise ValueError(
            f"Version mismatch: kv_cache_hud.__version__={__version__!r} "
            f"!= ui_mcp/package.json version={ui_version!r}"
        )
    return ui_version


def _build_plugin_json(has_logo: bool = True) -> Dict[str, Any]:
    manifest: Dict[str, Any] = {
        "name": PLUGIN_NAME,
        "displayName": "KenShield Defender",
        "version": __version__,
        "description": (
            "Consumer-first Anti-Burn & Context Diet OS for Antigravity: 0-LLM Code Graph "
            "(graph_map/graph_impact), Terminal Output Diet, Duplicate-Read Interceptor, "
            "Task Spend Cap, Shadow Tax Auditor, Cold-Cache Guard, Doom-Loop Breaker, "
            "Systematic Debugging Lite, and 1-click Smart Handoff."
        ),
        "suggestedPrompts": [
            "Mở KenShield Defender để theo dõi KV Cache, TTL 5 phút và thuế nền Shadow Tax",
            "Kiểm tra sức khỏe ngữ cảnh, Shadow Tax MCP/rules và các bước gây bloat",
            "Tạo Smart Handoff (kèm git diff & checklist) để cắt lỗ sang phiên mới",
        ],
    }
    if has_logo:
        manifest["logo"] = "assets/logo.png"
    return manifest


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


def _build_hooks_json(py_exe: str, plugin_root: Path | None = None) -> Dict[str, Any]:
    fallback_root = str(plugin_root.resolve()) if plugin_root is not None else ""
    fallback_src = str((plugin_root.resolve() / "src")) if plugin_root is not None else ""

    def _cmd(event: str) -> str:
        if sys.platform == "win32":
            py_path = f"%PLUGIN_ROOT%\\src;{fallback_src};.\\src" if fallback_src else "%PLUGIN_ROOT%\\src;.\\src"
            return (
                f'set "PYTHONPATH={py_path}" && set "PYTHONUTF8=1" && '
                f'"{py_exe}" -m kv_cache_hud.hook_gate --event {event} --data-dir "%PLUGIN_DATA%"'
            )
        root_expr = f"${{PLUGIN_ROOT:-{fallback_root}}}/src:./src" if fallback_root else "${PLUGIN_ROOT:-.}/src:./src"
        return (
            f'PYTHONPATH="{root_expr}" PYTHONUTF8=1 '
            f'"{py_exe}" -m kv_cache_hud.hook_gate --event {event} --data-dir "${{PLUGIN_DATA:-}}"'
        )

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
                    "matcher": "read_file|view_file|run_command|edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content|call_mcp_tool|search_web",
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
                    "matcher": "read_file|view_file|run_command|edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content|call_mcp_tool|search_web",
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


def _deps_are_stale(ui_dir: Path) -> bool:
    node_modules = ui_dir / "node_modules"
    if not node_modules.is_dir():
        return True
    lockfile = ui_dir / "package-lock.json"
    installed_lock = node_modules / ".package-lock.json"
    if lockfile.is_file():
        if not installed_lock.is_file():
            return True
        try:
            return lockfile.stat().st_mtime > installed_lock.stat().st_mtime
        except OSError:
            return True
    return False


def build_ui_bundle(root: Path, force_ci: bool = False) -> Path:
    ui_dir = root / "ui_mcp"
    out_html = ui_dir / "dist" / "app.html"
    if not (ui_dir / "package.json").is_file():
        raise FileNotFoundError(f"Missing ui_mcp/package.json at {ui_dir}")
    npm_exe = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm_exe:
        raise FileNotFoundError(
            "npm was not found on PATH; cannot build ui_mcp/dist/app.html. "
            "Install Node.js/npm or pass --skip-ui-build explicitly to reuse an existing bundle."
        )
    if force_ci or _deps_are_stale(ui_dir):
        install_cmd = "ci" if (ui_dir / "package-lock.json").is_file() else "install"
        subprocess.run([npm_exe, install_cmd], cwd=str(ui_dir), check=True)
    subprocess.run([npm_exe, "run", "build"], cwd=str(ui_dir), check=True)
    if not out_html.is_file():
        raise FileNotFoundError(f"Missing bundled MCP App HTML at {out_html}")
    return out_html


def install_plugin(
    target_dir: Path | None = None,
    skip_ui_build: bool = False,
    app_html_path: Path | None = None,
    force_npm_ci: bool = False,
) -> Path:
    root = project_root_dir()
    _validate_ui_package_version(root)
    dest = target_dir or (default_gemini_config_dir() / "plugins" / PLUGIN_NAME)
    py_exe = resolve_console_python()

    if app_html_path is not None:
        app_html = Path(app_html_path)
    elif skip_ui_build:
        app_html = root / "ui_mcp" / "dist" / "app.html"
    else:
        app_html = build_ui_bundle(root, force_ci=force_npm_ci)
    if not app_html.is_file():
        raise FileNotFoundError(f"Bundled UI not found: {app_html}")

    dest.mkdir(parents=True, exist_ok=True)
    (dest / "assets").mkdir(exist_ok=True)
    (dest / "ui").mkdir(exist_ok=True)
    (dest / "rules").mkdir(exist_ok=True)
    (dest / "skills" / "kv-cache-ops").mkdir(parents=True, exist_ok=True)
    (dest / "skills" / "systematic-debugging-lite").mkdir(parents=True, exist_ok=True)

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
    logo_src = root / "assets" / "hud_logo.png"
    has_logo = logo_src.is_file()
    if has_logo:
        shutil.copy2(logo_src, dest / "assets" / "logo.png")
    else:
        warnings.warn(
            f"Plugin logo not found at {logo_src}; omitting 'logo' field from plugin.json.",
            UserWarning,
            stacklevel=2,
        )

    (dest / "plugin.json").write_text(
        json.dumps(_build_plugin_json(has_logo=has_logo), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "mcp_config.json").write_text(
        json.dumps(_build_mcp_config(py_exe), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "hooks.json").write_text(
        json.dumps(_build_hooks_json(py_exe, plugin_root=dest), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "skills" / "kv-cache-ops" / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (dest / "skills" / "systematic-debugging-lite" / "SKILL.md").write_text(DEBUG_SKILL_MD, encoding="utf-8")
    (dest / "rules" / "AGENTS.md").write_text(PLUGIN_RULES_MD, encoding="utf-8")
    (dest / "README.md").write_text(PLUGIN_README, encoding="utf-8")
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and install KV Cache HUD as an Antigravity plugin")
    parser.add_argument("--target-dir", type=str, default="", help="Override plugin install directory")
    parser.add_argument("--skip-ui-build", action="store_true", help="Reuse existing ui_mcp/dist/app.html")
    parser.add_argument("--force-npm-ci", action="store_true", help="Re-run npm ci before building UI")
    args = parser.parse_args()

    target = Path(args.target_dir) if args.target_dir else None
    installed = install_plugin(
        target_dir=target,
        skip_ui_build=args.skip_ui_build,
        force_npm_ci=args.force_npm_ci,
    )
    print(f"Installed Antigravity plugin at: {installed}")


if __name__ == "__main__":
    main()
