from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

if sys.platform == "win32":
    from ctypes import wintypes

    _DWORD = wintypes.DWORD
    _LONG = wintypes.LONG
    _HANDLE = wintypes.HANDLE
    _BOOL = wintypes.BOOL
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
else:
    wintypes = None  # type: ignore[assignment]
    _DWORD = ctypes.c_uint32
    _LONG = ctypes.c_int32
    _HANDLE = ctypes.c_void_p
    _BOOL = ctypes.c_int
    _INVALID_HANDLE_VALUE = -1

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
IGNORED_HELPER_CHILDREN = frozenset({"conhost.exe", "openconsole.exe", "windowsterminal.exe"})
LOCAL_TOOL_EXECUTABLES = frozenset({
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "wsl.exe",
    "bash.exe",
    "python.exe",
    "node.exe",
    "git.exe",
    "gcc.exe",
    "g++.exe",
    "clang.exe",
    "cmake.exe",
    "ninja.exe",
    "msbuild.exe",
    "dotnet.exe",
    "cargo.exe",
    "go.exe",
})

_SIDECAR_CMD_MARKERS = (
    "kv_cache_hud.mcp_server",
    "agy-node.cmd",
    "agy-node",
    "mcp-server",
    "mcp_server",
    "@modelcontextprotocol",
    "language-server",
)
_UNRELATED_LS_PATH_MARKERS = (
    "vscode\\extensions",
    "vscode/extensions",
    ".vscode\\extensions",
    ".vscode/extensions",
    "\\cursor\\",
    "/cursor/",
    "\\windsurf\\",
    "/windsurf/",
    "rust-analyzer",
    "pylance",
    "clangd",
    "gopls",
)


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", _DWORD), ("dwHighDateTime", _DWORD)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", _DWORD),
        ("cntUsage", _DWORD),
        ("th32ProcessID", _DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", _DWORD),
        ("cntThreads", _DWORD),
        ("th32ParentProcessID", _DWORD),
        ("pcPriClassBase", _LONG),
        ("dwFlags", _DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", _DWORD),
        ("PageFaultCount", _DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("ExitStatus", ctypes.c_void_p),
        ("PebBaseAddress", ctypes.c_void_p),
        ("AffinityMask", ctypes.c_void_p),
        ("BasePriority", ctypes.c_void_p),
        ("UniqueProcessId", ctypes.c_void_p),
        ("InheritedFromUniqueProcessId", ctypes.c_void_p),
    ]


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", ctypes.c_void_p),
    ]


_kernel32 = ctypes.windll.kernel32 if sys.platform == "win32" else None
_psapi = ctypes.windll.psapi if sys.platform == "win32" else None
_ntdll = ctypes.windll.ntdll if sys.platform == "win32" else None

if sys.platform == "win32" and _kernel32 is not None and _psapi is not None:
    _kernel32.CreateToolhelp32Snapshot.argtypes = [_DWORD, _DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = _HANDLE
    _kernel32.Process32FirstW.argtypes = [_HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = _BOOL
    _kernel32.Process32NextW.argtypes = [_HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = _BOOL
    _kernel32.OpenProcess.argtypes = [_DWORD, _BOOL, _DWORD]
    _kernel32.OpenProcess.restype = _HANDLE
    _kernel32.CloseHandle.argtypes = [_HANDLE]
    _kernel32.CloseHandle.restype = _BOOL
    _kernel32.GetProcessIoCounters.argtypes = [_HANDLE, ctypes.POINTER(IO_COUNTERS)]
    _kernel32.GetProcessIoCounters.restype = _BOOL
    _kernel32.GetProcessTimes.argtypes = [
        _HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = _BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        _HANDLE,
        _DWORD,
        ctypes.c_wchar_p,
        ctypes.POINTER(_DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = _BOOL
    _kernel32.ReadProcessMemory.argtypes = [
        _HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.ReadProcessMemory.restype = _BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [_HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), _DWORD]
    _psapi.GetProcessMemoryInfo.restype = _BOOL
    if _ntdll is not None:
        _ntdll.NtQueryInformationProcess.argtypes = [
            _HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        _ntdll.NtQueryInformationProcess.restype = ctypes.c_long


def is_persistent_sidecar(exe_path: str, cmdline: str) -> bool:
    combined = f"{exe_path or ''} {cmdline or ''}".lower()
    if not combined.strip():
        return False
    if any(m in combined for m in _SIDECAR_CMD_MARKERS):
        return True
    if ".gemini\\config\\plugins\\" in combined or ".gemini/config/plugins/" in combined:
        return True
    return False


def is_target_language_server(name: str, exe_path: str, target_names: Set[str]) -> bool:
    lname = (name or "").lower()
    if lname not in target_names:
        return False
    low_path = (exe_path or "").lower()
    if not low_path:
        return True
    if any(bad in low_path for bad in _UNRELATED_LS_PATH_MARKERS):
        return False
    if lname == "language_server_windows_x64.exe":
        return True
    return any(good in low_path for good in ("antigravity", "gemini", "google", "cortex"))


@dataclass
class ProcNode:
    pid: int
    ppid: int
    name: str
    creation_time: int = 0
    exe_path: str = ""
    cmdline: str = ""


def _filetime_to_int(ft: FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _read_process_cmdline(handle: Any) -> str:
    if _kernel32 is None or _ntdll is None or not handle:
        return ""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return ""
    try:
        pbi = _PROCESS_BASIC_INFORMATION()
        ret_len = ctypes.c_ulong(0)
        status = _ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len))
        if status != 0 or not pbi.PebBaseAddress:
            return ""
        # On 64-bit Windows PEB, ProcessParameters pointer is at offset 0x20.
        params_ptr = ctypes.c_void_p(0)
        read_sz = ctypes.c_size_t(0)
        if not _kernel32.ReadProcessMemory(
            handle,
            ctypes.c_void_p(int(pbi.PebBaseAddress) + 0x20),
            ctypes.byref(params_ptr),
            ctypes.sizeof(params_ptr),
            ctypes.byref(read_sz),
        ):
            return ""
        if not params_ptr.value:
            return ""
        # In RTL_USER_PROCESS_PARAMETERS (x64), CommandLine UNICODE_STRING is at offset 0x70.
        ustr = _UNICODE_STRING()
        if not _kernel32.ReadProcessMemory(
            handle,
            ctypes.c_void_p(int(params_ptr.value) + 0x70),
            ctypes.byref(ustr),
            ctypes.sizeof(ustr),
            ctypes.byref(read_sz),
        ):
            return ""
        byte_len = min(int(ustr.Length), 2048)
        if byte_len <= 0 or not ustr.Buffer:
            return ""
        buf = ctypes.create_string_buffer(byte_len)
        if not _kernel32.ReadProcessMemory(
            handle,
            ctypes.c_void_p(int(ustr.Buffer)),
            buf,
            byte_len,
            ctypes.byref(read_sz),
        ):
            return ""
        return buf.raw[: int(read_sz.value)].decode("utf-16-le", errors="ignore").strip("\x00")
    except Exception:
        return ""


class ProcessWatcher:
    def __init__(self, target_names: tuple[str, ...] = ("language_server.exe", "language_server_windows_x64.exe")) -> None:
        self.target_names = {n.lower() for n in target_names}
        self._meta_cache: Dict[int, Tuple[int, str, str]] = {}

    def _query_proc_meta(self, pid: int, read_cmdline: bool = False) -> Tuple[int, str, str]:
        if _kernel32 is None or pid <= 0:
            return (0, "", "")
        access = PROCESS_QUERY_LIMITED_INFORMATION | (PROCESS_VM_READ if read_cmdline else 0)
        h = _kernel32.OpenProcess(access, False, pid)
        if not h and read_cmdline:
            h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            read_cmdline = False
        if not h:
            return (0, "", "")
        try:
            ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            ctime = _filetime_to_int(ct) if _kernel32.GetProcessTimes(
                h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
            ) else 0
            cached = self._meta_cache.get(pid)
            if cached and ctime > 0 and cached[0] == ctime and (not read_cmdline or cached[2]):
                return cached
            buf = ctypes.create_unicode_buffer(512)
            sz = _DWORD(len(buf))
            exe_path = buf.value if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)) else ""
            cmdline = _read_process_cmdline(h) if read_cmdline else (cached[2] if cached and cached[0] == ctime else "")
            meta = (ctime, exe_path, cmdline)
            if ctime > 0:
                self._meta_cache[pid] = meta
            return meta
        finally:
            _kernel32.CloseHandle(h)

    def snapshot_processes(self) -> List[ProcNode]:
        if _kernel32 is None:
            return []
        snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == _INVALID_HANDLE_VALUE:
            return []
        nodes: List[ProcNode] = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                nodes.append(
                    ProcNode(
                        pid=int(entry.th32ProcessID),
                        ppid=int(entry.th32ParentProcessID),
                        name=str(entry.szExeFile),
                    )
                )
                ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snap)
        return nodes

    @staticmethod
    def _collect_self_lineage(by_pid: Dict[int, ProcNode], children_map: Dict[int, List[ProcNode]], self_pid: int) -> Set[int]:
        excluded: Set[int] = {self_pid}
        # Exclude descendants of our own process (e.g. git/powershell helpers spawned by KenShield).
        q = [self_pid]
        while q:
            cur = q.pop(0)
            for ch in children_map.get(cur, []):
                if ch.pid not in excluded:
                    excluded.add(ch.pid)
                    q.append(ch.pid)
        return excluded

    def inspect_targets(self) -> Dict[str, object]:
        nodes = self.snapshot_processes()
        by_pid: Dict[int, ProcNode] = {n.pid: n for n in nodes}
        # Prune exited PIDs from cache.
        if self._meta_cache:
            for cached_pid in list(self._meta_cache.keys()):
                if cached_pid not in by_pid:
                    self._meta_cache.pop(cached_pid, None)

        children_map: Dict[int, List[ProcNode]] = {}
        candidate_targets: List[ProcNode] = []

        for n in nodes:
            children_map.setdefault(n.ppid, []).append(n)
            if n.name.lower() in self.target_names:
                candidate_targets.append(n)

        target_pids: List[int] = []
        ctime_by_pid: Dict[int, int] = {}
        for tnode in candidate_targets:
            ctime, exe_path, _ = self._query_proc_meta(tnode.pid, read_cmdline=False)
            if is_target_language_server(tnode.name, exe_path or tnode.exe_path, self.target_names):
                target_pids.append(tnode.pid)
                ctime_by_pid[tnode.pid] = ctime or tnode.creation_time

        self_excluded = self._collect_self_lineage(by_pid, children_map, os.getpid())

        descendants: List[Dict[str, object]] = []
        seen: Set[int] = set(target_pids)
        queue: List[Tuple[int, int]] = [(pid, ctime_by_pid.get(pid, 0)) for pid in target_pids]

        while queue:
            cur_pid, parent_ctime = queue.pop(0)
            for child in children_map.get(cur_pid, []):
                if child.pid in seen:
                    continue
                seen.add(child.pid)

                c_ctime, c_exe, c_cmd = self._query_proc_meta(child.pid, read_cmdline=True)
                eff_ctime = c_ctime or child.creation_time
                eff_exe = c_exe or child.exe_path
                eff_cmd = c_cmd or child.cmdline

                # Guard against PID reuse: a real child cannot be older than its parent.
                if parent_ctime > 0 and eff_ctime > 0 and eff_ctime < parent_ctime:
                    continue

                if child.pid in self_excluded:
                    continue

                sidecar = is_persistent_sidecar(eff_exe, eff_cmd)
                # Do not traverse under persistent sidecars (e.g. MCP servers or agy-node).
                if sidecar:
                    continue

                queue.append((child.pid, eff_ctime))
                lname = child.name.lower()
                if lname in IGNORED_HELPER_CHILDREN:
                    continue
                descendants.append(
                    {
                        "pid": child.pid,
                        "ppid": child.ppid,
                        "name": child.name,
                        "is_tool_exec": lname in LOCAL_TOOL_EXECUTABLES,
                    }
                )

        total_read_bytes = 0
        total_write_bytes = 0
        total_other_bytes = 0
        for pid in target_pids:
            r, w, o = self.get_io_counters(pid)
            total_read_bytes += r
            total_write_bytes += w
            total_other_bytes += o

        active_tool_procs = [d["name"] for d in descendants if d["is_tool_exec"]]
        return {
            "target_pids": sorted(target_pids),
            "descendants": descendants,
            "active_tool_procs": active_tool_procs,
            "io_read_bytes": total_read_bytes,
            "io_write_bytes": total_write_bytes,
            "io_other_bytes": total_other_bytes,
            "self_ram_mb": self.get_self_ram_mb(),
            "proc_count": len(by_pid),
        }

    @staticmethod
    def get_io_counters(pid: int) -> tuple[int, int, int]:
        if _kernel32 is None:
            return (0, 0, 0)
        h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return (0, 0, 0)
        try:
            ioc = IO_COUNTERS()
            if _kernel32.GetProcessIoCounters(h, ctypes.byref(ioc)):
                return (
                    int(ioc.ReadTransferCount),
                    int(ioc.WriteTransferCount),
                    int(ioc.OtherTransferCount),
                )
            return (0, 0, 0)
        finally:
            _kernel32.CloseHandle(h)

    @staticmethod
    def get_self_ram_mb() -> float:
        if _kernel32 is None or _psapi is None:
            return 0.0
        h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, os.getpid())
        if not h:
            return 0.0
        try:
            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            if _psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                return round(pmc.WorkingSetSize / (1024 * 1024), 1)
            return 0.0
        finally:
            _kernel32.CloseHandle(h)
