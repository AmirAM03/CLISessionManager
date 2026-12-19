"""Is Claude Desktop running? (Windows process list, no PowerShell.)

Claude Desktop's main executable is claude.exe, the same name as the Claude Code CLI, so
the image path decides: the Squirrel install lives under %LOCALAPPDATA%\\AnthropicClaude,
the Microsoft Store (MSIX) one under ...\\WindowsApps\\Claude_<version>_<arch>__<publisher>.
"""

import os

DESKTOP_DIRS = ("\\anthropicclaude\\", "\\windowsapps\\claude_")


def _image_paths(name):
    """Full image path of every running process called *name* (Windows only)."""
    import ctypes
    from ctypes import wintypes

    class ENTRY(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(2, 0)                      # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return []
    out = []
    try:
        e = ENTRY()
        e.dwSize = ctypes.sizeof(ENTRY)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == name:
                h = k32.OpenProcess(0x1000, False, e.th32ProcessID)  # PROCESS_QUERY_LIMITED_INFORMATION
                if h:
                    try:
                        buf = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(buf))
                        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                            out.append((e.th32ProcessID, buf.value))
                    finally:
                        k32.CloseHandle(h)
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def desktop_pids():
    """Process ids of Claude Desktop's main executable."""
    if os.name != "nt":
        return []
    return [pid for pid, path in _image_paths("claude.exe") if any(d in path.lower() for d in DESKTOP_DIRS)]
