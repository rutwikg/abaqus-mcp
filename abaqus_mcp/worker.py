"""The detached process behind one background run: ``python -m abaqus_mcp.worker <dir>``."""

from __future__ import annotations

import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict

from .launch import CANCEL, Cancelled
from .runs import HEARTBEAT_S, read_json, write_json


def _judged(job_name: str, quasi_static: bool) -> Dict[str, Any]:
    """Results plus the validity verdict for a job the solver called complete."""
    from .results import extract_results, format_results
    from .validity import assess
    res = extract_results(job_name)
    if not res.get("ok"):
        return {"outcome": "unverified",
                "text": "Results could not be extracted: %s" % res.get("error")}
    verdict = assess(res, quasi_static=quasi_static)
    outcome = ("rejected" if not verdict.valid
               else "valid" if verdict.checked else "unverified")
    return {"outcome": outcome, "steps": res["steps"],
            "text": "%s\n\nRESULTS\n%s" % (verdict.summary(), format_results(res))}


def _finish(solved: bool, text: str, job: str, quasi_static: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {"outcome": "not_converged", "summary": text}
    if solved:
        j = _judged(job, quasi_static)
        out.update(outcome=j["outcome"], summary=text + "\n\n" + j["text"],
                   steps=j.get("steps"))
    return out


def _prechecks(inp_path: str) -> str:
    from .preflight import check_deck, format_findings
    found = check_deck(inp_path)
    return format_findings(found) + "\n\n" if found else ""


def _simulate(target: str, p: Dict[str, Any]) -> Dict[str, Any]:
    from .runner import run_deck
    rep = run_deck(p["inp_path"], job_name=target, cpus=p["cpus"], timeout_s=p["timeout_s"])
    return _finish(rep.succeeded, _prechecks(p["inp_path"]) + rep.summary(), target, p["quasi_static"])


def _autocorrect(target: str, p: Dict[str, Any]) -> Dict[str, Any]:
    from .loop import autocorrect_run
    r = autocorrect_run(p["inp_path"], job_name=target, max_iters=p["max_iters"],
                        cpus=p["cpus"], timeout_s=p["timeout_s"])
    text = "%s%s\n\nWorking deck: %s" % (_prechecks(p["inp_path"]), r.narrative(), r.working_deck)
    return _finish(r.succeeded, text, target, p["quasi_static"])


def _build(target: str, p: Dict[str, Any]) -> Dict[str, Any]:
    from .authoring import build_deck_from_spec
    b = build_deck_from_spec(p["spec"], job_name=target)
    if b["ok"]:
        return {"outcome": "built", "summary": "Deck: %s\nStats: %s" % (b["inp"], b["stats"])}
    return {"outcome": "build_failed", "summary": "\n".join(
        ["CAE build failed:"] + b["errors"] + [b.get("traceback", "")[-1200:]])}


def _build_and_simulate(target: str, p: Dict[str, Any]) -> Dict[str, Any]:
    from .authoring import build_and_run_spec
    r = build_and_run_spec(p["spec"], job_name=target, max_iters=p["max_iters"],
                           cpus=p["cpus"])
    if r["phase"] == "build":
        return {"outcome": "build_failed", "summary": "\n".join(
            ["CAE build failed:"] + r["build"]["errors"]
            + [r["build"].get("traceback", "")[-1200:]])}
    text = "Build: %s\n\n%s" % (r["build"]["stats"], r["run"])
    for c in r["caveats"]:
        if c not in text:
            text += "\n\nCAVEAT: " + c
    return _finish(r["succeeded"], text, target, p["quasi_static"])


def _sweep(target: str, p: Dict[str, Any]) -> Dict[str, Any]:
    from .authoring import build_deck_from_spec
    from .sweep import Design, run_sweep, summarise, sweep_dir

    def build(d: Design):
        if not d.spec:
            return None
        b = build_deck_from_spec(d.spec, job_name=d.design_id)
        if not b["ok"]:
            print("%s build failed: %s" % (d.design_id, b["errors"]), flush=True)
        return b["inp"]

    state = run_sweep(target, [Design(**d) for d in p["designs"]], build_fn=build,
                      max_iters=p["max_iters"], cpus=p["cpus"],
                      quasi_static=p["quasi_static"])
    rows = ["%-24s %-10s %s" % (o.design_id, o.status, o.reason[:100])
            for o in sorted(state.values(), key=lambda o: o.design_id)]
    return {"outcome": "finished", "summary": "%s\n%s\n\nTable: %s" % (
        summarise(state), "\n".join(rows), sweep_dir(target) / "results.csv")}


def _reasoned_fix(target: str, p: Dict[str, Any]) -> Dict[str, Any]:
    from .sweep import apply_reasoned_fix
    e = apply_reasoned_fix(p["sweep"], target, p["edits"], p["rationale"],
                           max_iters=p["max_iters"], cpus=p["cpus"],
                           quasi_static=p["quasi_static"])
    return {"outcome": e["outcome"], "summary": "was: %s\nedits: %s\nnow: %s" % (
        e["was"], "; ".join(e["edits"]), e["reason"])}


KINDS: Dict[str, Callable[[str, Dict[str, Any]], Dict[str, Any]]] = {
    "simulate": _simulate, "autocorrect": _autocorrect, "build": _build,
    "build_and_simulate": _build_and_simulate, "sweep": _sweep,
    "reasoned_fix": _reasoned_fix,
}


def main(run_dir: str) -> int:
    d = Path(run_dir)
    req = read_json(d / "request.json")
    if req is None:
        print("no request.json in %s" % d, file=sys.stderr)
        return 2
    started = time.time()
    done = threading.Event()

    def beat() -> None:
        while True:
            if (d / "cancel").exists():
                CANCEL.set()
            write_json(d / "state.json", {"state": "running", "started": started,
                                          "heartbeat": time.time()})
            if done.wait(HEARTBEAT_S / 4 if CANCEL.is_set() else HEARTBEAT_S):
                return

    beater = threading.Thread(target=beat, daemon=True)
    beater.start()
    try:
        result = KINDS[req["kind"]](req["target"], req["params"])
        state = "completed"
    except Cancelled as exc:
        state, result = "cancelled", {"summary": str(exc)}
    except Exception as exc:
        traceback.print_exc()
        state, result = "failed", {"summary": "%s: %s" % (type(exc).__name__, exc)}
    done.set()
    beater.join()
    # Result first: a reader that sees a terminal state must find it.
    write_json(d / "result.json", result)
    now = time.time()
    write_json(d / "state.json", {"state": state, "started": started,
                                  "heartbeat": now, "finished": now})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
