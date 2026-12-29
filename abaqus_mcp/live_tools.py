"""The cae_* tools. Registered only when live control is switched on.

Not imported by default, and handed the ``tool`` decorator rather than importing
it, because under ``python -m`` the server module is called ``__main__``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Literal, Optional

from mcp.server.mcpserver import Image
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import live

MAX_WAIT_S = 55
READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# A script can do anything the user can, including files and other programs.
SCRIPT = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                         idempotent_hint=False, open_world_hint=True)


class CaeWindow(BaseModel):
    session: str
    state: Literal["ready", "busy", "quiet"] = Field(
        description="busy: running a script. quiet: held up by a dialog or by the user's own work")


class CaeStatus(BaseModel):
    windows: List[CaeWindow]
    contents: Optional[Dict[str, Any]] = Field(
        None, description="Models, jobs and files open in the window")
    advice: Optional[str] = None


class CaeResult(BaseModel):
    request_id: str
    state: Literal["completed", "failed", "running"]
    result: Any = Field(None, description="What the script assigned to 'result'")
    output: str = Field("", description="What the script printed")
    error: Optional[str] = None
    elapsed_s: Optional[float] = None
    next_step: Optional[str] = None


async def _wait(request_id: str, wait_s: float) -> Optional[Dict[str, Any]]:
    deadline = time.monotonic() + max(0, min(wait_s, MAX_WAIT_S))
    while True:
        out = await asyncio.to_thread(live.poll, request_id)
        if out is not None or time.monotonic() >= deadline:
            return out
        await asyncio.sleep(0.15)


async def _ask(kind: str, session: Optional[str], wait_s: float, **params: Any):
    wait_s = max(5, min(wait_s, MAX_WAIT_S))
    request_id = await asyncio.to_thread(live.send, kind, session, wait_s, **params)
    try:
        out = await _wait(request_id, wait_s)
    except asyncio.CancelledError:
        live.withdraw(request_id)
        raise
    if out is None and live.withdraw(request_id):
        raise live.LiveError(
            "Abaqus/CAE did not get to this in %d s, so it was withdrawn and has not run. "
            "The window is probably showing a dialog or busy with the user's own work."
            % wait_s)
    return request_id, out


def _result(request_id: str, out: Optional[Dict[str, Any]]) -> CaeResult:
    if out is None:
        return CaeResult(request_id=request_id, state="running", next_step=(
            "Still running, and the window is frozen until it ends. Call cae_get_result; "
            "do not send it again."))
    return CaeResult(
        request_id=request_id, state="completed" if out["ok"] else "failed",
        result=out.get("result"), output=out.get("output", ""), error=out.get("error"),
        elapsed_s=out.get("elapsed_s"), next_step=None if out["ok"] else (
            "Lines before the error have already changed the model, and there is no undo. "
            "Check with cae_status before trying again."))


async def cae_status(session: Optional[str] = None) -> CaeStatus:
    """What is open in the user's Abaqus/CAE window: models, parts, steps, jobs.

    Args:
        session: Which window, if several are connected.
    """
    found = await asyncio.to_thread(live.sessions)
    windows = [CaeWindow(session=s["session"], state=s["state"]) for s in found]
    if not found:
        return CaeStatus(windows=[], advice=live.HOW_TO_CONNECT)
    if session is None and len(found) > 1:
        return CaeStatus(windows=windows, advice="Pass session to see inside one of them.")
    _, out = await _ask("status", session, 15)
    if out is None or not out["ok"]:
        return CaeStatus(windows=windows, advice="Could not read the window: %s"
                         % ((out or {}).get("error") or "it is still busy"))
    return CaeStatus(windows=windows, contents=out["result"])


async def cae_run_script(code: str, purpose: str, session: Optional[str] = None,
                         wait_s: int = 30) -> CaeResult:
    """Run Abaqus Python in the window the user has open, where they can watch.

    Work in small steps and look with cae_screenshot between them. There is no
    undo, so do not delete or overwrite the user's models unless asked. The names
    from abaqus, abaqusConstants and caeModules are already imported, and each
    script starts with fresh variables. Assign to `result` to return data.
    Abaqus 2023 and earlier run Python 2.7.

    The window freezes while a script runs, so never wait for a job here. Write
    the deck with mdb.jobs[name].writeInput() and pass it to run_simulation,
    which also judges the result.

    Args:
        code: The script.
        purpose: What it does, in a few words. Shown to the user in Abaqus/CAE.
        session: Which window, if several are connected.
        wait_s: How long to wait for it to finish (5 to 55).
    """
    if not code.strip():
        raise live.LiveError("code is empty.")
    return _result(*await _ask("script", session, wait_s, code=code, purpose=purpose[:200]))


async def cae_get_result(request_id: str, wait_s: int = 0) -> CaeResult:
    """The result of a cae_run_script call that was still running.

    Args:
        request_id: As returned by cae_run_script.
        wait_s: Wait up to this long (55 at most).
    """
    return _result(request_id, await _wait(request_id, wait_s))


async def cae_screenshot(session: Optional[str] = None) -> list:
    """A picture of the current viewport in the user's Abaqus/CAE window.

    Shows it as the user has it: the camera is not moved.

    Args:
        session: Which window, if several are connected.
    """
    request_id, out = await _ask("screenshot", session, 30)
    if out is None or not out["ok"]:
        raise live.LiveError("No picture: %s" % ((out or {}).get("error") or "still busy"))
    return ["The current viewport.", Image(path=str(live.png_path(request_id)))]


def register(tool) -> None:
    tool("Look inside Abaqus/CAE", READ)(cae_status)
    tool("Run a script in Abaqus/CAE", SCRIPT)(cae_run_script)
    tool("Follow an Abaqus/CAE script", READ)(cae_get_result)
    tool("Picture of the Abaqus/CAE viewport", READ, text=True)(cae_screenshot)
