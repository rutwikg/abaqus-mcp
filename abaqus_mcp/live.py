"""Work in an Abaqus/CAE window the user already has open.

Off unless both sides agree: the server needs ``ABAQUS_AGENT_LIVE_CAE=1``, and
the user has to choose Plug-ins > Abaqus MCP > Allow AI control in the window.

The two sides exchange files, so nothing listens on a port. Each window has a
folder under ``~/.abaqus-mcp/live/``:

  session.json     which process it is
  heartbeat        touched while idle, removed when the user stops
  <id>.req.json    a request, written here
  <id>.run.json    the same file, renamed by the window as it starts on it
  <id>.out.json    the answer

A request nobody has started is deleted when the caller stops waiting. Otherwise
a script could run minutes later, when neither side expects it.
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .runs import read_json, write_json

PROTOCOL = 1
# The window cannot touch its heartbeat while a kernel command or dialog holds it.
QUIET_AFTER_S = 5.0
PLUGIN_FILES = ("abaqus_mcp_live_plugin.py", "abaqus_mcp_live_kernel.py")

_SESSION = re.compile(r"\d{1,10}-[0-9a-f]{8}\Z")
_REQUEST = re.compile(r"(\d{1,10}-[0-9a-f]{8})\.([0-9a-f]{12})\Z")

HOW_TO_CONNECT = (
    "No Abaqus/CAE window is accepting control. The user has to do this: run "
    "'abaqus-mcp install-cae-plugin' once and restart Abaqus/CAE, then choose "
    "Plug-ins > Abaqus MCP > Allow AI control in the window.")


class LiveError(ValueError):
    pass


def enabled() -> bool:
    return os.environ.get("ABAQUS_AGENT_LIVE_CAE", "").strip().lower() in (
        "1", "true", "yes", "on")


def live_root() -> Path:
    override = os.environ.get("ABAQUS_AGENT_LIVE_DIR")
    return Path(override) if override else Path.home() / ".abaqus-mcp" / "live"


def install_plugin(folder: Optional[str] = None) -> Path:
    """Copy the plug-in where Abaqus/CAE looks for it."""
    dest = (Path(folder) if folder else Path.home() / "abaqus_plugins") / "abaqus_mcp_live"
    dest.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_FILES:
        shutil.copyfile(Path(__file__).parent / "cae_plugin" / name, dest / name)
    return dest


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = wintypes.DWORD()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


def _state(folder: Path) -> str:
    """ready, busy, quiet, stopped or closed."""
    info = read_json(folder / "session.json") or {}
    if not info or not _pid_alive(int(info["pid"])):
        return "closed"
    if any(not _out(p).exists() for p in folder.glob("*.run.json")):
        return "busy"
    try:
        age = time.time() - (folder / "heartbeat").stat().st_mtime
    except FileNotFoundError:
        return "stopped"
    return "ready" if age < QUIET_AFTER_S else "quiet"


def _out(run_file: Path) -> Path:
    return run_file.with_name(run_file.name.replace(".run.json", ".out.json"))


def sessions() -> List[Dict[str, Any]]:
    """Windows that are accepting control, newest first."""
    root = live_root()
    found = []
    for d in root.iterdir() if root.is_dir() else []:
        if d.is_dir() and _SESSION.match(d.name):
            state = _state(d)
            if state not in ("closed", "stopped"):
                info = read_json(d / "session.json") or {}
                found.append({"session": d.name, "state": state, "pid": info["pid"],
                              "started": info.get("started", 0),
                              "protocol": info.get("protocol")})
    return sorted(found, key=lambda s: s["started"], reverse=True)


def pick(session: Optional[str] = None) -> str:
    found = sessions()
    if not found:
        raise LiveError(HOW_TO_CONNECT)
    if session:
        found = [s for s in found if s["session"] == session]
        if not found:
            raise LiveError("No window '%s' is accepting control. Use cae_status." % session)
    elif len(found) > 1:
        raise LiveError("Several windows are accepting control, so say which session: "
                        + ", ".join(s["session"] for s in found))
    if found[0]["protocol"] != PROTOCOL:
        raise LiveError("The plug-in in Abaqus/CAE is from another version. Run "
                        "'abaqus-mcp install-cae-plugin' again and restart Abaqus/CAE.")
    return found[0]["session"]


def send(kind: str, session: Optional[str], wait_s: float, **params: Any) -> str:
    """Leave a request for a window and return its id."""
    name = pick(session)
    rid = uuid.uuid4().hex[:12]
    write_json(live_root() / name / (rid + ".req.json"),
               dict(params, kind=kind, expires=time.time() + wait_s))
    return "%s.%s" % (name, rid)


def _base(request_id: str) -> Path:
    m = _REQUEST.match(request_id) if isinstance(request_id, str) else None
    if not m:
        raise LiveError("Invalid request_id %r." % (request_id,))
    return live_root() / m.group(1) / m.group(2)


def _file(base: Path, suffix: str) -> Path:
    return base.with_name(base.name + suffix)


def poll(request_id: str) -> Optional[Dict[str, Any]]:
    """The answer, or None while there is not one yet."""
    base = _base(request_id)
    out = read_json(_file(base, ".out.json"))
    if out is None and _state(base.parent) == "closed":
        out = read_json(_file(base, ".out.json"))  # it may have finished just before
        if out is None:
            raise LiveError("Abaqus/CAE closed before answering. Unsaved work in that "
                            "window is probably lost; do not assume the script finished.")
    if out is None and not (_file(base, ".req.json").exists()
                            or _file(base, ".run.json").exists()):
        raise LiveError("There is no request %s. It was withdrawn, or never sent."
                        % request_id)
    return out


def withdraw(request_id: str) -> bool:
    """Take back a request. False if the window has already started on it."""
    try:
        _file(_base(request_id), ".req.json").unlink()
        return True
    except FileNotFoundError:
        return False


def png_path(request_id: str) -> Path:
    return _file(_base(request_id), ".png")
