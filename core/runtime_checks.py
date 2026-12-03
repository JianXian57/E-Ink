"""Local execution safeguards. Never writes, copies or restores authentication data."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import subprocess


def windows_username():
    if os.name != "nt":
        return None
    size = ctypes.c_ulong(256)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not ctypes.windll.advapi32.GetUserNameW(buffer, ctypes.byref(size)):
        raise RuntimeError("Cannot identify the Windows execution account")
    return buffer.value


def require_user_context():
    name = windows_username()
    if name and name.lower().startswith("codexsandbox"):
        raise RuntimeError("Run this refresh from the signed-in Windows user's terminal, outside the Codex sandbox")


def require_decryptable_profile(profile):
    """Check the Windows DPAPI key before Chromium can open the existing profile."""
    if not profile.is_dir():
        raise RuntimeError("Existing JoyAgent profile is missing; automatic creation is disabled")
    if os.name != "nt":
        return
    import base64
    from ctypes import wintypes

    state = json.loads((profile / "Local State").read_text(encoding="utf-8"))
    encrypted = base64.b64decode(state.get("os_crypt", {}).get("encrypted_key", ""))
    if not encrypted.startswith(b"DPAPI"):
        raise RuntimeError("Existing profile encryption scheme could not be verified; browser was not started")

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(encrypted[5:])
    source = Blob(len(encrypted) - 5, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(output)):
        raise RuntimeError("The current Windows account cannot decrypt the existing profile; browser was not started")
    # Release the key without exporting or saving it.
    ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    ctypes.windll.kernel32.LocalFree(output.data)


def require_profile_idle(profile):
    if os.name != "nt":
        return
    powershell = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = (
        "$ErrorActionPreference='Stop'; "
        "$matches=@(Get-CimInstance Win32_Process -Filter \"name = 'chrome.exe' OR name = 'chromium.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($env:EINK_CHECK_PROFILE,[StringComparison]::OrdinalIgnoreCase) -ge 0 }); "
        "if ($matches.Count -gt 0) { exit 3 }"
    )
    result = subprocess.run([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
                            env={**os.environ, "EINK_CHECK_PROFILE": str(profile)}, capture_output=True, timeout=20)
    if result.returncode:
        raise RuntimeError("Existing JoyAgent profile is in use or its process lock could not be verified")


@contextmanager
def profile_query_lock(profile):
    """Serialize this project's refreshes without writing inside the browser profile."""
    import msvcrt
    path = profile.parent / ".joyagent_query.lock"
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("Another JoyAgent refresh is already running") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
