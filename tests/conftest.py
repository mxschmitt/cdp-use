"""Fixtures for launching Chrome and creating CDPClient instances."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import subprocess
from typing import AsyncGenerator, Tuple

import pytest
import pytest_asyncio

from cdp_use import CDPClient
from cdp_use.transport import PipeTransport, Transport

# ---------------------------------------------------------------------------
# Chrome binary discovery
# ---------------------------------------------------------------------------

def find_chrome_binary() -> str:
    """Return the path to a Chrome/Chromium binary.

    Checks ``CHROME_BIN`` env-var first (set by CI), then well-known
    platform-specific default locations, and finally ``shutil.which()``.
    """
    env = os.environ.get("CHROME_BIN")
    if env and os.path.isfile(env):
        return env

    system = platform.system()
    candidates: list[str] = []

    if system == "Windows":
        for base in [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]:
            if base:
                candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
                candidates.append(os.path.join(base, "Chromium", "Application", "chrome.exe"))
    elif system == "Darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:  # Linux
        candidates += [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ]

    for path in candidates:
        if os.path.isfile(path):
            return path

    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found

    pytest.skip("Chrome binary not found – set CHROME_BIN or install Chrome")


# ---------------------------------------------------------------------------
# Common Chrome flags
# ---------------------------------------------------------------------------

_CHROME_FLAGS = [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
]

# ---------------------------------------------------------------------------
# Port-based launch
# ---------------------------------------------------------------------------

async def launch_chrome_port(tmp_path: str) -> Tuple[str, subprocess.Popen]:
    """Launch Chrome with ``--remote-debugging-port=0`` and return ``(ws_url, process)``."""
    chrome = find_chrome_binary()
    args = [
        chrome,
        "--remote-debugging-port=0",
        f"--user-data-dir={tmp_path}",
        *_CHROME_FLAGS,
        "about:blank",
    ]
    proc = subprocess.Popen(
        args,
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )

    ws_url = await _parse_ws_url(proc, timeout=30)
    return ws_url, proc


async def _parse_ws_url(proc: subprocess.Popen, timeout: float) -> str:
    """Read Chrome's stderr until the DevTools WS URL appears."""
    pattern = re.compile(r"DevTools listening on (ws://\S+)")

    def _read_lines():
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            line = raw_line.decode("utf-8", errors="replace").strip()
            m = pattern.search(line)
            if m:
                return m.group(1)
        raise RuntimeError("Chrome exited without printing a DevTools URL")

    return await asyncio.wait_for(asyncio.to_thread(_read_lines), timeout=timeout)


# ---------------------------------------------------------------------------
# Pipe-based launch (Unix)
# ---------------------------------------------------------------------------

def launch_chrome_pipe_unix(tmp_path: str) -> Tuple[PipeTransport, subprocess.Popen]:
    """Launch Chrome with ``--remote-debugging-pipe`` on Unix/macOS.

    Chrome reads from FD 3 and writes to FD 4.  We create two OS pipes and
    use ``preexec_fn`` to dup2 the child ends onto FD 3 and 4.
    """
    chrome = find_chrome_binary()

    # parent_r  <-- Chrome writes (child_w → FD 4)
    # parent_w  --> Chrome reads  (child_r → FD 3)
    parent_r, child_w = os.pipe()
    child_r, parent_w = os.pipe()

    def _setup_child_fds():
        os.dup2(child_r, 3)
        os.dup2(child_w, 4)
        os.close(child_r)
        os.close(child_w)

    args = [
        chrome,
        "--remote-debugging-pipe",
        f"--user-data-dir={tmp_path}",
        *_CHROME_FLAGS,
        "about:blank",
    ]

    proc = subprocess.Popen(
        args,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        preexec_fn=_setup_child_fds,
        pass_fds=(child_r, child_w),
    )

    # Close the child ends in the parent
    os.close(child_r)
    os.close(child_w)

    transport = PipeTransport(read_fd=parent_r, write_fd=parent_w)
    return transport, proc


# ---------------------------------------------------------------------------
# Pipe-based launch (Windows)
# ---------------------------------------------------------------------------

def launch_chrome_pipe_windows(tmp_path: str):
    """Launch Chrome with ``--remote-debugging-pipe`` on Windows.

    Chrome expects CRT file descriptors 3 (read) and 4 (write).  On Windows,
    Python's ``subprocess.Popen`` cannot create extra CRT FDs for the child,
    so we call ``CreateProcessW`` directly via ctypes and pass an
    ``lpReserved2`` blob in ``STARTUPINFOW`` — the mechanism the UCRT uses to
    propagate a file-descriptor table to child processes.
    """
    import ctypes
    import msvcrt
    import struct as _struct
    from ctypes import byref, sizeof, wintypes

    from cdp_use.transport import WindowsPipeTransport

    chrome = find_chrome_binary()

    # ---- Create two anonymous pipes ----
    # Pipe 1: parent writes → Chrome reads (Chrome CRT FD 3)
    pw_r, pw_w = os.pipe()
    # Pipe 2: Chrome writes → parent reads (Chrome CRT FD 4)
    pr_r, pr_w = os.pipe()

    h_fd3 = msvcrt.get_osfhandle(pw_r)  # Chrome reads from this
    h_fd4 = msvcrt.get_osfhandle(pr_w)  # Chrome writes to this

    # Make the child-side handles inheritable
    kernel32 = ctypes.windll.kernel32
    HANDLE_FLAG_INHERIT = 0x00000001
    for h in (h_fd3, h_fd4):
        kernel32.SetHandleInformation(
            wintypes.HANDLE(h),
            wintypes.DWORD(HANDLE_FLAG_INHERIT),
            wintypes.DWORD(HANDLE_FLAG_INHERIT),
        )

    # ---- Build lpReserved2 (UCRT FD table for child) ----
    # Format: [count:uint32][flags:count bytes][handles:count*sizeof(ptr) bytes]
    FOPEN = 0x01
    FPIPE = 0x08
    num_fds = 5  # indices 0-4
    HANDLE_SIZE = _struct.calcsize("P")
    flags = bytes([0, 0, 0, FOPEN | FPIPE, FOPEN | FPIPE])
    handles = b"\x00" * (HANDLE_SIZE * 3)            # FDs 0-2: invalid
    handles += _struct.pack("P", h_fd3)              # FD 3
    handles += _struct.pack("P", h_fd4)              # FD 4
    reserved2 = _struct.pack("<I", num_fds) + flags + handles

    # ---- Define STARTUPINFOW with lpReserved2 support ----
    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    si = STARTUPINFOW()
    si.cb = sizeof(STARTUPINFOW)
    reserved2_buf = (ctypes.c_ubyte * len(reserved2))(*reserved2)
    si.cbReserved2 = len(reserved2)
    si.lpReserved2 = ctypes.cast(reserved2_buf, ctypes.POINTER(ctypes.c_ubyte))

    pi = PROCESS_INFORMATION()

    cmd_parts = [
        f'"{chrome}"',
        "--remote-debugging-pipe",
        f"--user-data-dir={tmp_path}",
        *_CHROME_FLAGS,
        "about:blank",
    ]
    cmd_line = " ".join(cmd_parts)

    ok = kernel32.CreateProcessW(
        None,           # lpApplicationName
        cmd_line,       # lpCommandLine
        None,           # lpProcessAttributes
        None,           # lpThreadAttributes
        True,           # bInheritHandles
        0,              # dwCreationFlags
        None,           # lpEnvironment
        None,           # lpCurrentDirectory
        byref(si),
        byref(pi),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"CreateProcessW failed (error {err})")

    kernel32.CloseHandle(pi.hThread)

    # Close child-side FDs in the parent
    os.close(pw_r)
    os.close(pr_w)

    # Wrap parent-side FDs into file objects for WindowsPipeTransport
    rfile = os.fdopen(pr_r, "rb", 0)
    wfile = os.fdopen(pw_w, "wb", 0)

    transport = WindowsPipeTransport(rfile=rfile, wfile=wfile)

    # Build a lightweight object that quacks like subprocess.Popen for cleanup
    class _WinProcess:
        def __init__(self, h_process, pid):
            self._handle = h_process
            self.pid = pid

        def terminate(self):
            kernel32.TerminateProcess(self._handle, 1)

        def wait(self, timeout=None):
            if timeout is not None:
                ms = int(timeout * 1000)
            else:
                ms = 0xFFFFFFFF  # INFINITE
            kernel32.WaitForSingleObject(self._handle, ms)

        def __del__(self):
            if self._handle:
                kernel32.CloseHandle(self._handle)
                self._handle = None

    proc = _WinProcess(pi.hProcess, pi.dwProcessId)
    return transport, proc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def attach_to_page(client: CDPClient) -> str:
    """Find the first ``type=="page"`` target and attach to it.

    Returns the ``sessionId`` for use with page-level CDP commands.
    """
    targets = await client.send_raw("Target.getTargets")
    page_target = None
    for t in targets.get("targetInfos", []):
        if t.get("type") == "page":
            page_target = t
            break
    assert page_target is not None, "No page target found"

    result = await client.send_raw(
        "Target.attachToTarget",
        {"targetId": page_target["targetId"], "flatten": True},
    )
    return result["sessionId"]


# ---------------------------------------------------------------------------
# Parameterized fixture: one CDPClient per transport type
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture(params=["port", "pipe"])
async def client(request, tmp_path) -> AsyncGenerator[CDPClient, None]:
    """Launch Chrome and yield a connected CDPClient.

    Parameterized over ``port`` (WebSocket) and ``pipe`` transports so every
    test using this fixture runs once per transport automatically.
    """
    transport_kind = request.param
    proc: subprocess.Popen

    if transport_kind == "port":
        ws_url, proc = await launch_chrome_port(str(tmp_path))
        cdp_client = CDPClient(url=ws_url)
    elif transport_kind == "pipe":
        system = platform.system()
        if system == "Windows":
            transport, proc = launch_chrome_pipe_windows(str(tmp_path))
        elif system in ("Linux", "Darwin"):
            transport, proc = launch_chrome_pipe_unix(str(tmp_path))
        else:
            pytest.skip(f"Pipe transport not supported on {system}")
        cdp_client = CDPClient(transport=transport)
    else:
        raise ValueError(f"Unknown transport: {transport_kind}")

    await cdp_client.start()
    try:
        yield cdp_client
    finally:
        # Terminate Chrome first so pipes get closed, unblocking any
        # blocking reads in WindowsPipeTransport before we stop the client.
        proc.terminate()
        proc.wait(timeout=10)
        await cdp_client.stop()
