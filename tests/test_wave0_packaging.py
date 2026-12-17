from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

import install_plugin as installer
from kv_cache_hud import __version__, customization_scanner, hook_ipc, mcp_server, net_probe_win, network_tuner, process_watcher
from kv_cache_hud.config import project_root_dir
from kv_cache_hud.handoff_builder import build_handoff_prompt
from kv_cache_hud.prompt_compiler import compile_prompt
from kv_cache_hud.server import HudEngine
from kv_cache_hud.transcript_watcher import SessionLedger


class TestWave0PackagingAndHygiene(unittest.TestCase):
    def test_zero_legacy_web_hud_files_and_aiohttp_imports(self) -> None:
        root = project_root_dir()
        retired = [
            root / "kv_cache_hud" / "tray_icon.py",
            root / "kv_cache_hud" / "__main__.py",
            root / "run_hud.bat",
            root / "run_hud_admin.bat",
            root / "create_shortcut.bat",
            root / "create_desktop_shortcut.ps1",
            root / "static" / "index.html",
            root / "static" / "bundle.js",
            root / "static" / "styles.css",
            root / "ui_mcp" / "src" / "web_entry.jsx",
        ]
        for path in retired:
            self.assertFalse(path.exists(), f"Legacy Web HUD file still exists: {path}")

        self.assertTrue((root / "assets" / "hud_logo.png").is_file())

        py_files = list((root / "kv_cache_hud").glob("*.py")) + [root / "install_plugin.py"]
        for py in py_files:
            txt = py.read_text(encoding="utf-8")
            self.assertNotIn("import aiohttp", txt, f"Found aiohttp import in {py}")
            self.assertNotIn("from aiohttp", txt, f"Found aiohttp import in {py}")
            self.assertNotIn("tray_icon", txt, f"Found tray_icon ref in {py}")

    def test_version_single_source_of_truth(self) -> None:
        root = project_root_dir()
        pkg = json.loads((root / "ui_mcp" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(__version__, pkg["version"])
        self.assertEqual(installer._validate_ui_package_version(root), __version__)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_html = td_path / "app.html"
            fake_html.write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
            dest = installer.install_plugin(target_dir=td_path / "plugin", app_html_path=fake_html)
            pjson = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(pjson["version"], __version__)

            engine = HudEngine(antigravity_dir=td_path / "agy", data_dir=td_path / "data", enable_os_toast=False)
            srv = mcp_server.KvCacheMcpAppServer(engine=engine, app_html_path=fake_html)
            init_resp = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init_resp is not None
            self.assertEqual(init_resp["result"]["serverInfo"]["version"], __version__)

    def test_resolve_console_python_prefers_sys_executable_and_maps_pythonw(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            py_exe = root / "python.exe"
            pyw_exe = root / "pythonw.exe"
            py_exe.write_bytes(b"")
            pyw_exe.write_bytes(b"")

            with (
                mock.patch.object(sys, "executable", str(py_exe)),
                mock.patch("shutil.which", return_value=r"C:\Users\x\AppData\Local\Microsoft\WindowsApps\python.exe"),
            ):
                self.assertEqual(customization_scanner.resolve_console_python(), str(py_exe))

            with (
                mock.patch.object(sys, "executable", str(pyw_exe)),
                mock.patch("shutil.which", return_value=r"C:\wrong\python.exe"),
            ):
                self.assertEqual(customization_scanner.resolve_console_python(), str(py_exe))

    def test_build_ui_bundle_raises_when_npm_missing_even_if_stale_html_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ui_dir = root / "ui_mcp"
            (ui_dir / "dist").mkdir(parents=True)
            (ui_dir / "package.json").write_text('{"name":"test","version":"3.1.0"}', encoding="utf-8")
            (ui_dir / "dist" / "app.html").write_text("stale bundle", encoding="utf-8")

            with mock.patch("shutil.which", return_value=None):
                with self.assertRaises(FileNotFoundError):
                    installer.build_ui_bundle(root)

    def test_hooks_json_and_data_dir_resolution_are_cwd_independent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin_root = Path(td) / "kv-cache-hud"
            hooks = installer._build_hooks_json(sys.executable, plugin_root=plugin_root)
            guard = hooks["kv-cache-hud-guard"]
            pre_cmd = guard["PreInvocation"][0]["command"]
            self.assertNotIn("--port", pre_cmd)
            self.assertIn("--data-dir", pre_cmd)
            self.assertIn(str(plugin_root.resolve()), pre_cmd)

            with mock.patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_HOME": str(Path(td) / "agy_home"),
                    "KV_CACHE_HUD_DATA_DIR": "",
                    "PLUGIN_DATA": "",
                    "HUD_FILTER_DIR": "",
                },
                clear=False,
            ):
                expected = hook_ipc.default_plugin_data_dir()
                self.assertEqual(hook_ipc.resolve_data_dir(Path("%PLUGIN_DATA%")), expected)
                self.assertEqual(hook_ipc.resolve_data_dir(Path("${PLUGIN_DATA}")), expected)
                self.assertEqual(hook_ipc.resolve_data_dir(None), expected)

    def test_resolve_app_html_path_supports_installed_plugin_layout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin_root = Path(td) / "kv-cache-hud"
            installed_src = plugin_root / "src"
            installed_src.mkdir(parents=True)
            ui_html = plugin_root / "ui" / "app.html"
            ui_html.parent.mkdir(parents=True)
            ui_html.write_text("<!doctype html><html><body>INSTALLED</body></html>", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {"HUD_APP_HTML": "", "PLUGIN_ROOT": ""}, clear=False),
                mock.patch.object(mcp_server, "project_root_dir", return_value=installed_src),
            ):
                resolved = mcp_server._resolve_app_html_path()
                self.assertEqual(resolved, ui_html)

    def test_install_plugin_warns_and_omits_logo_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_root = root / "repo"
            (fake_root / "kv_cache_hud").mkdir(parents=True)
            (fake_root / "kv_cache_hud" / "__init__.py").write_text(f'__version__ = "{__version__}"\n', encoding="utf-8")
            (fake_root / "ui_mcp").mkdir(parents=True)
            (fake_root / "ui_mcp" / "package.json").write_text(
                json.dumps({"name": "test-ui", "version": __version__}),
                encoding="utf-8",
            )
            fake_html = root / "app.html"
            fake_html.write_text("<!doctype html><html><body>OK</body></html>", encoding="utf-8")
            dest = root / "installed"

            with (
                mock.patch.object(installer, "project_root_dir", return_value=fake_root),
                warnings.catch_warnings(record=True) as caught,
            ):
                warnings.simplefilter("always")
                installer.install_plugin(target_dir=dest, app_html_path=fake_html)

            self.assertTrue(any("logo" in str(w.message).lower() for w in caught))
            pjson = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
            self.assertNotIn("logo", pjson)
            self.assertFalse((dest / "assets" / "logo.png").exists())

    def test_cross_platform_win32_guards_degrade_safely(self) -> None:
        with mock.patch.object(network_tuner, "winreg", None):
            st = network_tuner.read_windows_keepalive()
            self.assertFalse(st["supported"])
            res_en = network_tuner.apply_keepalive_15s()
            self.assertFalse(res_en["ok"])
            res_re = network_tuner.restore_keepalive_default()
            self.assertFalse(res_re["ok"])

        with mock.patch.object(net_probe_win, "_iphlp", None), mock.patch.object(net_probe_win, "_shell32", None):
            self.assertFalse(net_probe_win.is_user_admin())
            npw = net_probe_win.NetProbeWin()
            snap = npw.poll(1000.0, {"target_pids": [1234], "io_read_bytes": 0, "io_write_bytes": 0})
            self.assertEqual(snap["sockets"], [])

        with mock.patch.object(process_watcher, "_kernel32", None), mock.patch.object(process_watcher, "_psapi", None):
            pw = process_watcher.ProcessWatcher()
            info = pw.inspect_targets()
            self.assertEqual(info["target_pids"], [])
            self.assertEqual(info["self_ram_mb"], 0.0)

    def test_prompt_compiler_and_handoff_propagate_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            (ws / "alpha.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            (ws / "beta.py").write_text("from alpha import greet\n\ndef main():\n    return greet()\n", encoding="utf-8")
            data_dir = root / "isolated_data"
            ledger = SessionLedger(
                session_id="s-iso",
                transcript_path=root / "t.jsonl",
                workspace_path=str(ws),
                recent_files=[str(ws / "alpha.py")],
            )

            compile_prompt(
                draft="Update greet",
                workspace_path=str(ws),
                attach_git_status=False,
                attach_symbols=True,
                target_files=[str(ws / "alpha.py")],
                data_dir=data_dir,
            )
            self.assertTrue((data_dir / "code_graphs").is_dir())

            data_dir2 = root / "isolated_data_2"
            build_handoff_prompt(ledger, include_git=False, data_dir=data_dir2)
            self.assertTrue((data_dir2 / "code_graphs").is_dir())


if __name__ == "__main__":
    unittest.main()
