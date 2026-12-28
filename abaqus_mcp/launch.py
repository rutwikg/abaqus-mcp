"""Start Abaqus processes, and be able to stop them again.

``subprocess.run(timeout=...)`` kills only the direct child. For Abaqus that is
``cmd.exe`` or a launcher script, so the solver underneath carries on, holding
its licence tokens. Everything here works on the whole process tree.
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Union

from .config import AbaqusConfig

# Set by the background worker when the user cancels a run.
CANCEL = threading.Event()


class Cancelled(RuntimeError):
    """The run was cancelled while, or before, an Abaqus process was active."""


@dataclass
class Completed:
    returncode: Optional[int]
    output: str
    timed_out: bool = False


def abaqus_argv(cfg: AbaqusConfig, *args: str) -> List[str]:
    # CreateProcess cannot execute a .bat, so Windows goes through cmd.
    prefix = ["cmd", "/c"] if os.name == "nt" else []
    return prefix + [cfg.command] + list(args)


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdin=subprocess.DEVNULL, capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


def run_abaqus(
    cfg: AbaqusConfig,
    args: List[str],
    cwd: Union[str, Path],
    timeout_s: float,
) -> Completed:
    """Run one Abaqus command to completion, timeout or cancellation."""
    if CANCEL.is_set():
        raise Cancelled("cancelled before 'abaqus %s' started" % " ".join(args))
    # stdin is closed off on purpose: over stdio this process's stdin is the MCP
    # channel, and a child that inherits it can swallow protocol messages.
    with tempfile.TemporaryFile() as out:
        kwargs = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NO_WINDOW}
        proc = subprocess.Popen(
            abaqus_argv(cfg, *args), cwd=str(cwd), stdin=subprocess.DEVNULL,
            stdout=out, stderr=subprocess.STDOUT, **kwargs)
        deadline = time.monotonic() + timeout_s
        timed_out = cancelled = False
        while proc.poll() is None:
            if CANCEL.wait(0.2):
                cancelled = True
            elif time.monotonic() >= deadline:
                timed_out = True
            if cancelled or timed_out:
                kill_tree(proc)
                break
        out.seek(0)
        text = out.read().decode("utf-8", errors="replace")
    if cancelled:
        raise Cancelled("cancelled while running 'abaqus %s'" % " ".join(args))
    return Completed(None if timed_out else proc.returncode, text, timed_out)
