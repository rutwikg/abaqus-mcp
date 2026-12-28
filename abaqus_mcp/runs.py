"""Durable background runs.

A solve lasts minutes to hours; an MCP tool call does not. So the server starts
a detached worker process and returns a ``run_id`` straight away. The handle is
an ordinary string, which is what the 2026-07-28 spec recommends for state that
outlives a call, and it works in every client whether or not it supports the
Tasks extension.

All state is on disk, under ``<runs>/_runs/<run_id>/``:

  request.json   what was asked for
  state.json     written by the worker, refreshed as a heartbeat
  result.json    written once, when the worker finishes
  cancel         created by ``cancel``; the worker watches for it
  worker.log     the worker's own output

so a run can outlive the client and the server. One exception, on Windows: a
client may place the server in a job object that kills every child when it closes
and forbids leaving. That is the client's decision, so it is reported
(``survives_client: false``, meaning it may be stopped) rather than worked around.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import CONFIG, AbaqusConfig
from .names import check_name

ACTIVE = ("queued", "running")
HEARTBEAT_S = 2.0
# Generous, so a machine under heavy load is not mistaken for a dead worker.
LOST_AFTER_S = 90.0

_RUN_ID = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{0,79}-[0-9a-f]{8}\Z")


class RunError(RuntimeError):
    pass


def runs_root(cfg: AbaqusConfig = CONFIG) -> Path:
    return Path(cfg.runs_dir).resolve() / "_runs"


def run_path(run_id: str, cfg: AbaqusConfig = CONFIG) -> Path:
    if not isinstance(run_id, str) or not _RUN_ID.match(run_id):
        raise RunError("Invalid run_id %r." % (run_id,))
    p = runs_root(cfg) / run_id
    if not p.is_dir():
        raise RunError("No run %r. Use list_runs to see what exists." % run_id)
    return p


def write_json(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    # On Windows a replace fails while another process has the file open.
    for attempt in range(50):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 49:
                raise
            time.sleep(0.05)


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    for _ in range(20):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (PermissionError, json.JSONDecodeError):
            time.sleep(0.05)
    return None


def _in_job_object(proc: subprocess.Popen) -> bool:
    """Whether Windows still ties this process to a job object.

    Asked directly because a breakaway can fail silently: with nested jobs the
    process leaves the inner one and stays in the outer, and no error is raised.
    """
    import ctypes
    from ctypes import wintypes
    inside = wintypes.BOOL()
    ok = ctypes.windll.kernel32.IsProcessInJob(
        wintypes.HANDLE(int(proc._handle)), None, ctypes.byref(inside))
    return bool(inside.value) or not ok


def submit(kind: str, target: str, params: Dict[str, Any],
           cfg: AbaqusConfig = CONFIG) -> str:
    """Start ``kind`` in a detached worker. ``target`` is the job or sweep name."""
    check_name(target, "name")
    for r in list_runs(cfg):
        if r["target"] == target and r["state"] in ACTIVE:
            raise RunError(
                "'%s' already has an active run (%s). Two solvers writing the same "
                "files would corrupt both: wait for it, cancel it, or use another "
                "name." % (target, r["run_id"]))

    run_id = "%s-%s" % (target, uuid.uuid4().hex[:8])
    d = runs_root(cfg) / run_id
    d.mkdir(parents=True)
    now = time.time()
    write_json(d / "request.json", {"run_id": run_id, "kind": kind, "target": target,
                                    "params": params, "submitted": now})
    write_json(d / "state.json", {"state": "queued", "heartbeat": now})

    env = dict(os.environ)
    env["ABAQUS_AGENT_RUNS_DIR"] = str(Path(cfg.runs_dir).resolve())
    env["ABAQUS_AGENT_COMMAND"] = cfg.command
    # The worker must import this copy of the package, however we were started.
    here = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(p for p in (here, env.get("PYTHONPATH")) if p)

    survives = True
    with (d / "worker.log").open("ab") as log:
        argv = [sys.executable, "-m", "abaqus_mcp.worker", str(d)]
        common = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env)
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                # Leave the client's job object, if it lets us.
                proc = subprocess.Popen(argv, creationflags=flags |
                                        subprocess.CREATE_BREAKAWAY_FROM_JOB, **common)
            except PermissionError:
                proc = subprocess.Popen(argv, creationflags=flags, **common)
            survives = not _in_job_object(proc)
        else:
            subprocess.Popen(argv, start_new_session=True, **common)
    write_json(d / "launch.json", {"survives_client": survives})
    return run_id


def _progress(req: Dict[str, Any], cfg: AbaqusConfig) -> Optional[str]:
    """The last informative line of whatever this run is writing."""
    target = req["target"]
    if req["kind"] == "sweep":
        path = Path(cfg.runs_dir) / "_sweeps" / target / "sweep.log"
    else:
        path = Path(cfg.runs_dir) / target / (target + ".sta")
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.strip():
            return " ".join(line.split())[:200]
    return None


def status(run_id: str, cfg: AbaqusConfig = CONFIG) -> Dict[str, Any]:
    d = run_path(run_id, cfg)
    req = read_json(d / "request.json") or {}
    st = read_json(d / "state.json") or {"state": "queued", "heartbeat": 0}
    state = st["state"]
    now = time.time()
    if state in ACTIVE and now - st.get("heartbeat", 0) > LOST_AFTER_S:
        state = "lost"
    end = now if state in ACTIVE else st.get("finished", st.get("heartbeat", now))
    out = {
        "run_id": run_id, "kind": req.get("kind", "?"), "target": req.get("target", "?"),
        "state": state,
        "elapsed_s": round(max(0.0, end - req.get("submitted", end)), 1),
        "progress": _progress(req, cfg) if state == "running" else None,
        "survives_client": (read_json(d / "launch.json") or {}).get("survives_client"),
    }
    result = read_json(d / "result.json") if state not in ACTIVE else None
    if result:
        out.update(result)
    elif state == "lost":
        out["summary"] = ("The worker stopped without reporting (a reboot or a kill). "
                          "Its log is %s" % (d / "worker.log"))
    return out


def list_runs(cfg: AbaqusConfig = CONFIG) -> List[Dict[str, Any]]:
    root = runs_root(cfg)
    if not root.is_dir():
        return []
    found = [(p.stat().st_mtime, p.name) for p in root.iterdir()
             if p.is_dir() and _RUN_ID.match(p.name)]
    return [status(name, cfg) for _, name in sorted(found, reverse=True)]


def cancel(run_id: str, cfg: AbaqusConfig = CONFIG) -> Dict[str, Any]:
    d = run_path(run_id, cfg)
    if status(run_id, cfg)["state"] in ACTIVE:
        (d / "cancel").touch()
    return status(run_id, cfg)
