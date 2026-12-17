from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

if sys.platform == "win32":
    import winreg
else:
    winreg = None  # type: ignore[assignment]

from .net_probe_win import is_user_admin

REG_TCPIP_PATH = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters"
DEFAULT_KEEPALIVE_MS = 7_200_000
DEFAULT_INTERVAL_MS = 1_000
OPTIMIZED_KEEPALIVE_MS = 15_000
OPTIMIZED_INTERVAL_MS = 5_000
BACKUP_FILENAME = "keepalive_backup.json"
WIN10_KEEPALIVE_CAVEATS = [
    "Ghi vào HKLM toàn máy (ảnh hưởng mọi kết nối dùng SO_KEEPALIVE, không chỉ Antigravity).",
    "Chỉ tác dụng lên socket có ứng dụng bật SO_KEEPALIVE.",
    "Trên Windows 10/11 cần khởi động lại máy (reboot) để Tcpip\\Parameters áp dụng đầy đủ.",
]

ENABLE_PS_CMD = (
    'New-ItemProperty -Path "HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters" '
    '-Name "KeepAliveTime" -PropertyType DWord -Value 15000 -Force; '
    'New-ItemProperty -Path "HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters" '
    '-Name "KeepAliveInterval" -PropertyType DWord -Value 5000 -Force'
)

RESTORE_PS_CMD = (
    'Remove-ItemProperty -Path "HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters" '
    '-Name "KeepAliveTime","KeepAliveInterval" -ErrorAction SilentlyContinue'
)


def read_windows_keepalive() -> Dict[str, Any]:
    if winreg is None:
        return {
            "registry_path": f"HKLM\\{REG_TCPIP_PATH}",
            "raw_keepalive_ms": None,
            "raw_interval_ms": None,
            "effective_keepalive_ms": DEFAULT_KEEPALIVE_MS,
            "effective_interval_ms": DEFAULT_INTERVAL_MS,
            "is_default": True,
            "is_optimized": False,
            "is_admin": False,
            "supported": False,
            "requires_reboot": True,
            "caveats": list(WIN10_KEEPALIVE_CAVEATS),
            "label": "Không hỗ trợ trên hệ điều hành hiện tại (Windows-only)",
            "enable_ps_cmd": ENABLE_PS_CMD,
            "restore_ps_cmd": RESTORE_PS_CMD,
        }

    keepalive_ms: Optional[int] = None
    interval_ms: Optional[int] = None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_TCPIP_PATH, 0, winreg.KEY_READ) as key:
            try:
                val, _ = winreg.QueryValueEx(key, "KeepAliveTime")
                keepalive_ms = int(val)
            except FileNotFoundError:
                keepalive_ms = None
            try:
                val_i, _ = winreg.QueryValueEx(key, "KeepAliveInterval")
                interval_ms = int(val_i)
            except FileNotFoundError:
                interval_ms = None
    except OSError:
        pass

    effective_ms = keepalive_ms if keepalive_ms is not None else DEFAULT_KEEPALIVE_MS
    effective_interval = interval_ms if interval_ms is not None else DEFAULT_INTERVAL_MS
    is_default = keepalive_ms is None and interval_ms is None
    is_optimized = keepalive_ms is not None and effective_ms <= 30_000

    return {
        "registry_path": f"HKLM\\{REG_TCPIP_PATH}",
        "raw_keepalive_ms": keepalive_ms,
        "raw_interval_ms": interval_ms,
        "effective_keepalive_ms": effective_ms,
        "effective_interval_ms": effective_interval,
        "is_default": is_default,
        "is_optimized": is_optimized,
        "is_admin": is_user_admin(),
        "supported": True,
        "requires_reboot": True,
        "caveats": list(WIN10_KEEPALIVE_CAVEATS),
        "label": (
            f"Đã tối ưu ({effective_ms // 1000}s / {effective_interval // 1000}s)"
            if is_optimized
            else (
                "Mặc định Windows (7,200,000 ms / 2 giờ)"
                if is_default
                else f"Tùy chỉnh ({effective_ms} ms / {effective_interval} ms)"
            )
        ),
        "enable_ps_cmd": ENABLE_PS_CMD,
        "restore_ps_cmd": RESTORE_PS_CMD,
    }


def read_wsl_keepalive(distro: str, distro_running: bool) -> Dict[str, Any]:
    if not distro_running:
        return {
            "distro": distro,
            "running": False,
            "keepalive_s": None,
            "label": f"WSL2 ({distro}) đang tắt — không đánh thức VM",
        }
    try:
        proc = subprocess.run(
            ["wsl.exe", "-d", distro, "--", "sysctl", "-n", "net.ipv4.tcp_keepalive_time"],
            capture_output=True,
            timeout=1.5,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        val = int(proc.stdout.strip())
        return {
            "distro": distro,
            "running": True,
            "keepalive_s": val,
            "label": f"{val}s" + (" (Đã tối ưu)" if val <= 30 else " (Mặc định Linux 2 giờ)"),
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return {
            "distro": distro,
            "running": True,
            "keepalive_s": None,
            "label": "Không đọc được sysctl WSL2",
        }


def _save_keepalive_backup(data_dir: Optional[Path], status: Dict[str, Any]) -> None:
    if data_dir is None:
        return
    backup_path = Path(data_dir) / BACKUP_FILENAME
    raw_ka = status.get("raw_keepalive_ms")
    raw_int = status.get("raw_interval_ms")
    # Preserve pre-KenShield baseline; avoid overwriting original custom DWORDs on repeat enable clicks.
    if backup_path.is_file() and raw_ka == OPTIMIZED_KEEPALIVE_MS and raw_int == OPTIMIZED_INTERVAL_MS:
        return
    payload = {
        "KeepAliveTime": raw_ka,
        "KeepAliveInterval": raw_int,
        "saved_ts": time.time(),
    }
    tmp = backup_path.with_name(f"{backup_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, backup_path)
    except OSError:
        pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _load_keepalive_backup(data_dir: Optional[Path]) -> Optional[Dict[str, Optional[int]]]:
    if data_dir is None:
        return None
    backup_path = Path(data_dir) / BACKUP_FILENAME
    if not backup_path.is_file():
        return None
    try:
        raw = json.loads(backup_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        ka = raw.get("KeepAliveTime")
        ki = raw.get("KeepAliveInterval")
        return {
            "KeepAliveTime": int(ka) if ka is not None else None,
            "KeepAliveInterval": int(ki) if ki is not None else None,
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _build_restore_ps_cmd(backup: Optional[Dict[str, Optional[int]]]) -> str:
    if not backup:
        return RESTORE_PS_CMD
    stmts = []
    ps_reg = r"HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters"
    for name in ("KeepAliveTime", "KeepAliveInterval"):
        val = backup.get(name)
        if val is None:
            stmts.append(f'Remove-ItemProperty -Path "{ps_reg}" -Name "{name}" -ErrorAction SilentlyContinue')
        else:
            stmts.append(f'New-ItemProperty -Path "{ps_reg}" -Name "{name}" -PropertyType DWord -Value {int(val)} -Force')
    return "; ".join(stmts)


def _run_elevated_powershell(ps_command: str) -> tuple[bool, str]:
    b64_inner = base64.b64encode(ps_command.encode("utf-16-le")).decode("ascii")
    wrapper = (
        "try { "
        "$p = Start-Process powershell.exe -Verb RunAs -Wait -PassThru "
        f"-ArgumentList '-NoProfile -ExecutionPolicy Bypass -EncodedCommand {b64_inner}'; "
        "if ($null -eq $p) { exit 1223 }; "
        "exit $p.ExitCode "
        "} catch { "
        "Write-Error $_.Exception.Message; "
        "exit 1223 "
        "}"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", wrapper],
            capture_output=True,
            timeout=30.0,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout or f"UAC exit {proc.returncode}").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def apply_keepalive_15s(elevate_uac: bool = False, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    if winreg is None:
        return {
            "ok": False,
            "requires_admin": False,
            "supported": False,
            "requires_reboot": True,
            "message": "Windows TCP Keep-Alive tuning chỉ hỗ trợ trên Windows.",
            "status": read_windows_keepalive(),
        }
    pre_status = read_windows_keepalive()
    _save_keepalive_backup(data_dir, pre_status)

    if not is_user_admin():
        if elevate_uac:
            ok_uac, err = _run_elevated_powershell(ENABLE_PS_CMD)
            status = read_windows_keepalive()
            if ok_uac and status["is_optimized"]:
                return {
                    "ok": True,
                    "requires_admin": False,
                    "requires_reboot": True,
                    "message": "Đã áp dụng KeepAliveTime = 15000ms & KeepAliveInterval = 5000ms qua UAC (cần khởi động lại Windows 10/11 để hiệu lực đầy đủ).",
                    "status": status,
                }
            return {
                "ok": False,
                "requires_admin": True,
                "requires_reboot": True,
                "message": f"Không thể nâng quyền UAC ({err or 'người dùng đã hủy'}). Có thể chạy tay lệnh PowerShell bên dưới.",
                "powershell_cmd": ENABLE_PS_CMD,
                "status": status,
            }
        return {
            "ok": False,
            "requires_admin": True,
            "requires_reboot": True,
            "message": "Cần quyền Administrator để ghi Registry HKLM (cần reboot Windows 10/11 sau khi áp dụng).",
            "powershell_cmd": ENABLE_PS_CMD,
            "status": pre_status,
        }
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_TCPIP_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "KeepAliveTime", 0, winreg.REG_DWORD, OPTIMIZED_KEEPALIVE_MS)
            winreg.SetValueEx(key, "KeepAliveInterval", 0, winreg.REG_DWORD, OPTIMIZED_INTERVAL_MS)
        status = read_windows_keepalive()
        return {
            "ok": status["is_optimized"],
            "requires_admin": False,
            "requires_reboot": True,
            "message": "Đã áp dụng KeepAliveTime = 15000ms & KeepAliveInterval = 5000ms (chỉ socket bật SO_KEEPALIVE; cần reboot Windows 10/11).",
            "status": status,
        }
    except OSError as exc:
        return {
            "ok": False,
            "requires_admin": True,
            "requires_reboot": True,
            "message": f"Không thể ghi Registry: {exc}",
            "status": read_windows_keepalive(),
        }


def restore_keepalive_default(elevate_uac: bool = False, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    if winreg is None:
        return {
            "ok": False,
            "requires_admin": False,
            "supported": False,
            "requires_reboot": True,
            "message": "Windows TCP Keep-Alive tuning chỉ hỗ trợ trên Windows.",
            "status": read_windows_keepalive(),
        }
    backup = _load_keepalive_backup(data_dir)
    restore_cmd = _build_restore_ps_cmd(backup)
    target_ka = backup.get("KeepAliveTime") if backup is not None else None
    target_int = backup.get("KeepAliveInterval") if backup is not None else None

    def _matches_target(st: Dict[str, Any]) -> bool:
        return st.get("raw_keepalive_ms") == target_ka and st.get("raw_interval_ms") == target_int

    def _cleanup_backup() -> None:
        if data_dir is not None:
            try:
                (Path(data_dir) / BACKUP_FILENAME).unlink(missing_ok=True)
            except OSError:
                pass

    if not is_user_admin():
        if elevate_uac:
            ok_uac, err = _run_elevated_powershell(restore_cmd)
            status = read_windows_keepalive()
            if ok_uac and _matches_target(status):
                _cleanup_backup()
                return {
                    "ok": True,
                    "requires_admin": False,
                    "requires_reboot": True,
                    "restored_from_backup": backup is not None,
                    "message": "Đã khôi phục Keep-Alive Registry theo cấu hình ban đầu qua UAC (cần reboot Windows 10/11).",
                    "status": status,
                }
            return {
                "ok": False,
                "requires_admin": True,
                "requires_reboot": True,
                "message": f"Không thể nâng quyền UAC ({err or 'người dùng đã hủy'}). Có thể chạy tay lệnh PowerShell bên dưới.",
                "powershell_cmd": restore_cmd,
                "status": status,
            }
        return {
            "ok": False,
            "requires_admin": True,
            "requires_reboot": True,
            "message": "Cần quyền Administrator để khôi phục key Registry HKLM.",
            "powershell_cmd": restore_cmd,
            "status": read_windows_keepalive(),
        }
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_TCPIP_PATH, 0, winreg.KEY_SET_VALUE) as key:
            for name, saved_val in (("KeepAliveTime", target_ka), ("KeepAliveInterval", target_int)):
                if saved_val is None:
                    try:
                        winreg.DeleteValue(key, name)
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(saved_val))
        status = read_windows_keepalive()
        ok = _matches_target(status)
        if ok:
            _cleanup_backup()
        return {
            "ok": ok,
            "requires_admin": False,
            "requires_reboot": True,
            "restored_from_backup": backup is not None,
            "message": (
                "Đã khôi phục chính xác KeepAlive Registry từ bản sao lưu trước đó."
                if backup is not None
                else "Đã khôi phục KeepAliveTime về mặc định Windows (7,200,000 ms / 2 giờ)."
            ),
            "status": status,
        }
    except OSError as exc:
        return {
            "ok": False,
            "requires_admin": True,
            "requires_reboot": True,
            "message": f"Không thể xóa giá trị Registry: {exc}",
            "status": read_windows_keepalive(),
        }
