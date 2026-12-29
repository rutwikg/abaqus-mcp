"""MCP server exposing the Abaqus engine as tools.

Written for the 2026-07-28 protocol revision, and still serving older clients.
Four conventions hold throughout:

* **Anything that solves or meshes is a background run.** Those tools start a
  detached worker, wait ``wait_s`` in case it is quick, and return a ``run_id``.
  ``get_run`` follows it and ``cancel_run`` stops the solver. See :mod:`runs`.
* **Failure is an error.** A bad name or a missing job raises ``ToolError``, so
  the client sees ``isError`` rather than a cheerful sentence. A solve that does
  not converge is not a tool failure: it is a result, given in ``outcome``.
* **Results carry a verdict.** ``outcome`` separates "the solver finished" from
  "the answer can be believed".
* **Tools say what they do** through annotations, so a client can wave through
  the read-only ones and ask about the rest.

Run it with ``abaqus-mcp`` or ``python -m abaqus_mcp.server``.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import os
import sys
import time
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__, live, runs
from .config import CONFIG
from .names import InvalidName, check_name, name_from_stem
from .report import build_report
from .results import extract_results
from .runner import SolverNotFound
from .spec import PARAM_SHAPES, example_parametric_spec, example_spec, validate_spec

server = MCPServer(
    name="abaqus-mcp",
    title="Abaqus FEA",
    version=__version__,
    instructions=(
        "Build, run, repair and judge Abaqus simulations. Start with "
        "check_environment, and use inspect_deck before running a deck you did not "
        "write. Solving tools return a run_id: if state is 'queued' or "
        "'running', call get_run with it rather than starting the job again. Read "
        "'outcome', not just 'state': 'completed' means the work finished, 'valid' "
        "means the energy balance supports the answer, 'unverified' means it could "
        "not be checked, and 'rejected' means the solver converged to something that "
        "should not be believed. Prefer autocorrect_simulation for a deck that may "
        "have problems. Use start_sweep for many designs, then list_parked_failures "
        "for the ones that need judgement."
    ),
)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# Re-running a job name overwrites that job's previous output.
RUN = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                      idempotent_hint=False, open_world_hint=False)
STOP = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                       idempotent_hint=True, open_world_hint=False)

MAX_WAIT_S = 55  # under the 60 s after which many clients give up on a call
_EXPECTED = (InvalidName, runs.RunError, SolverNotFound, FileNotFoundError, ValueError)


def tool(title: str, annotations: ToolAnnotations, text: bool = False):
    """Register a tool, turning expected failures into messages the model sees.

    The SDK hides the text of any other exception from the client, which is
    right for a bug and useless for "no such job".
    """
    def wrap(fn):
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def inner(*a, **k):
                try:
                    return await fn(*a, **k)
                except _EXPECTED as exc:
                    raise ToolError(str(exc)) from exc
        else:
            @functools.wraps(fn)
            def inner(*a, **k):
                try:
                    return fn(*a, **k)
                except _EXPECTED as exc:
                    raise ToolError(str(exc)) from exc
        server.tool(title=title, annotations=annotations,
                    structured_output=False if text else None)(inner)
        return fn
    return wrap


def _is_name(value: str) -> bool:
    try:
        check_name(value)
        return True
    except InvalidName:
        return False


def _job_dir(job_name: str) -> Path:
    return CONFIG.runs_dir / check_name(job_name)


def _existing_job(job_name: str) -> Path:
    d = _job_dir(job_name)
    if not d.is_dir():
        raise ToolError("No job named '%s' under %s. Use list_jobs."
                        % (job_name, CONFIG.runs_dir))
    return d


# --------------------------------------------------------------------------
# result types
# --------------------------------------------------------------------------

class Environment(BaseModel):
    server_version: str
    sdk_version: str
    abaqus_command: str
    abaqus_available: bool
    runs_dir: str
    default_cpus: int
    job_timeout_s: int
    live_cae: str = Field(description="Whether the tools that work in an open Abaqus/CAE window are on")
    advice: Optional[str] = None


class RunStatus(BaseModel):
    run_id: str
    kind: str
    target: str = Field(description="Job or sweep name the run works on")
    state: Literal["queued", "running", "completed", "failed", "cancelled", "lost"]
    elapsed_s: float
    outcome: Optional[Literal[
        "valid", "unverified", "rejected", "not_converged", "built", "build_failed",
        "finished", "parked", "abandoned"]] = Field(
            None, description="Judgement on the work, once state is 'completed'")
    survives_client: Optional[bool] = Field(
        None, description="False if closing this client may also stop the run")
    progress: Optional[str] = Field(None, description="Latest solver or sweep line")
    summary: Optional[str] = None
    steps: Optional[List[Dict[str, Any]]] = Field(
        None, description="Per-step peak values and energy ratios")
    next_step: Optional[str] = None


class RunList(BaseModel):
    runs: List[RunStatus]


class JobStatusResult(BaseModel):
    job_name: str
    status: str
    error_categories: List[str]
    summary: str


class JobList(BaseModel):
    runs_dir: str
    jobs: List[str]


class Results(BaseModel):
    job_name: str
    steps: List[Dict[str, Any]]


class Validity(BaseModel):
    job_name: str
    verdict: Literal["valid", "unverified", "rejected"]
    failures: List[str]
    checks: List[str]
    metrics: Dict[str, float]
    remedy: Optional[str] = None


class SpecCheck(BaseModel):
    valid: bool
    problems: List[str]


class SpecTemplate(BaseModel):
    spec: Dict[str, Any]
    parametric_shapes: Dict[str, Any] = Field(description="Shape name to required params")


class SweepStatus(BaseModel):
    sweep: str
    counts: Dict[str, int]
    results_table: str
    fix_log: str


class DesignInput(BaseModel):
    design_id: str = Field(description="Also the job name: a letter, then letters, digits, _ or -")
    inp: Optional[str] = Field(None, description="Path to a deck to run")
    spec: Optional[Dict[str, Any]] = Field(None, description="Or a spec to build a deck from")
    params: Dict[str, Any] = Field(default_factory=dict, description="Sweep variables, for the table")


class DeckEdit(BaseModel):
    find: str = Field(description="Literal text that must occur in the deck")
    replace: str


# --------------------------------------------------------------------------
# background runs
# --------------------------------------------------------------------------

_NEXT = {
    "rejected": "Do not report these numbers as results. Apply the remedy and re-run.",
    "unverified": "Request ALLIE, ALLAE, ALLKE and ETOTAL history output so it can be checked.",
    "not_converged": "Read the summary; read_job_file has the full .msg and .dat.",
    "parked": "Still needs judgement: read it with get_parked_failure.",
}


def _view(d: Dict[str, Any]) -> RunStatus:
    r = RunStatus(**d)
    if r.state in runs.ACTIVE:
        r.next_step = "Still working. Call get_run with this run_id; do not start it again."
        if r.survives_client is False:
            r.next_step += " Closing this client may stop it, so keep the client open."
    else:
        r.next_step = _NEXT.get(r.outcome or "")
    return r


async def _follow(run_id: str, wait_s: int, ctx: Optional[Context]) -> RunStatus:
    """Wait up to ``wait_s`` for a run, reporting progress to clients that ask."""
    deadline = time.monotonic() + max(0, min(wait_s, MAX_WAIT_S))
    last = None
    while True:
        d = await asyncio.to_thread(runs.status, run_id)
        if d["state"] not in runs.ACTIVE or time.monotonic() >= deadline:
            return _view(d)
        if ctx is not None and d["progress"] != last:
            last = d["progress"]
            await ctx.report_progress(d["elapsed_s"], message=last)
        await asyncio.sleep(0.5)


async def _start(kind: str, target: str, params: Dict[str, Any], wait_s: int,
                 ctx: Optional[Context]) -> RunStatus:
    if not CONFIG.available():
        raise SolverNotFound("No Abaqus launcher found (tried '%s'). Set "
                             "ABAQUS_AGENT_COMMAND to its full path." % CONFIG.command)
    run_id = await asyncio.to_thread(runs.submit, kind, target, params)
    return await _follow(run_id, wait_s, ctx)


def _deck(inp_path: str) -> Path:
    p = Path(inp_path).expanduser().resolve()
    if not p.is_file():
        raise ToolError("Input deck not found: %s" % p)
    return p


def _spec_target(spec: Dict[str, Any], job_name: Optional[str]) -> str:
    problems = validate_spec(spec)
    if problems:
        raise ToolError("The spec is not valid:\n- " + "\n- ".join(problems))
    return job_name or name_from_stem(str(spec.get("model_name", "model")))


@tool("Run a deck", RUN)
async def run_simulation(
    inp_path: str,
    job_name: Optional[str] = None,
    cpus: int = 1,
    timeout_s: int = 3600,
    quasi_static: bool = False,
    wait_s: int = 25,
    ctx: Context = None,
) -> RunStatus:
    """Run an Abaqus input deck once, then judge the result.

    Args:
        inp_path: Path to the .inp deck. It is copied; the original is not changed.
        job_name: Defaults to the file name. Re-using a name overwrites that job.
        cpus: CPUs for the solver. More CPUs use more licence tokens.
        timeout_s: The solver is stopped after this many seconds.
        quasi_static: True for a slow event such as a crush or a press, where high
            kinetic energy means the answer is wrong.
        wait_s: How long to wait before returning a run_id to follow (55 at most).
    """
    src = _deck(inp_path)
    return await _start("simulate", job_name or name_from_stem(src.stem), {
        "inp_path": str(src), "cpus": cpus, "timeout_s": timeout_s,
        "quasi_static": quasi_static}, wait_s, ctx)


@tool("Run and repair a deck", RUN)
async def autocorrect_simulation(
    inp_path: str,
    job_name: Optional[str] = None,
    max_iters: int = 5,
    cpus: int = 1,
    timeout_s: int = 3600,
    quasi_static: bool = False,
    wait_s: int = 25,
    ctx: Context = None,
) -> RunStatus:
    """Run a deck and repair failures from the solver's own diagnostics, retrying.

    Repairs misspelled keywords and names, singularities, instability and
    convergence problems on a copy of the deck. It never invents material data,
    loads or thicknesses: those come back as guidance instead.

    Args:
        inp_path: Path to the .inp deck. It is copied; the original is not changed.
        job_name: Defaults to the file name. Re-using a name overwrites that job.
        max_iters: Most solver runs to attempt.
        cpus: CPUs for the solver.
        timeout_s: Limit for each solver run, in seconds.
        quasi_static: True for a slow event such as a crush or a press.
        wait_s: How long to wait before returning a run_id to follow (55 at most).
    """
    src = _deck(inp_path)
    return await _start("autocorrect", job_name or name_from_stem(src.stem), {
        "inp_path": str(src), "max_iters": max_iters, "cpus": cpus,
        "timeout_s": timeout_s, "quasi_static": quasi_static}, wait_s, ctx)


@tool("Build a model", RUN)
async def build_model(
    spec: Dict[str, Any],
    job_name: Optional[str] = None,
    wait_s: int = 25,
    ctx: Context = None,
) -> RunStatus:
    """Build and mesh a model from a spec in Abaqus/CAE and export its deck.

    Args:
        spec: The simulation spec. See get_spec_template.
        job_name: Defaults to the spec's model_name.
        wait_s: How long to wait before returning a run_id to follow (55 at most).
    """
    return await _start("build", _spec_target(spec, job_name), {"spec": spec}, wait_s, ctx)


@tool("Build, run and repair a model", RUN)
async def build_and_simulate(
    spec: Dict[str, Any],
    job_name: Optional[str] = None,
    max_iters: int = 5,
    cpus: int = 1,
    quasi_static: bool = False,
    wait_s: int = 25,
    ctx: Context = None,
) -> RunStatus:
    """Build a model from a spec, run it, repair it and judge the result.

    A distorted mesh is refined and rebuilt, since no deck edit can fix one.

    Args:
        spec: The simulation spec. See get_spec_template.
        job_name: Defaults to the spec's model_name.
        max_iters: Most solver runs to attempt per mesh.
        cpus: CPUs for the solver.
        quasi_static: True for a slow event such as a crush or a press.
        wait_s: How long to wait before returning a run_id to follow (55 at most).
    """
    return await _start("build_and_simulate", _spec_target(spec, job_name), {
        "spec": spec, "max_iters": max_iters, "cpus": cpus,
        "quasi_static": quasi_static}, wait_s, ctx)


@tool("Start a sweep", RUN)
async def start_sweep(
    sweep_name: str,
    designs: List[DesignInput],
    max_iters: int = 3,
    cpus: int = 4,
    quasi_static: bool = False,
    wait_s: int = 5,
    ctx: Context = None,
) -> RunStatus:
    """Run many designs unattended, repairing and judging each one.

    It carries on if this client closes, unless survives_client is false. Designs that cannot be resolved are
    parked with their diagnostics, never dropped. Starting the same sweep name
    again resumes it, skipping designs that already finished.

    Args:
        sweep_name: Also the results folder.
        designs: The designs. Each needs a design_id and either inp or spec.
        max_iters: Most solver runs per design.
        cpus: CPUs per solver run. Designs run one after another.
        quasi_static: True for a slow event such as a crush or a press.
        wait_s: How long to wait before returning a run_id to follow (55 at most).
    """
    if not designs:
        raise ToolError("designs is empty.")
    seen = set()
    for d in designs:
        check_name(d.design_id, "design_id")
        if d.design_id.lower() in seen:
            raise ToolError("design_id '%s' appears twice; it names a folder." % d.design_id)
        seen.add(d.design_id.lower())
        if (d.inp is None) == (d.spec is None):
            raise ToolError("Design '%s' needs exactly one of inp or spec." % d.design_id)
        if d.inp:
            d.inp = str(_deck(d.inp))
    return await _start("sweep", sweep_name, {
        "designs": [d.model_dump() for d in designs], "max_iters": max_iters,
        "cpus": cpus, "quasi_static": quasi_static}, wait_s, ctx)


@tool("Fix a parked design", RUN)
async def apply_reasoned_fix(
    sweep: str,
    design_id: str,
    edits: List[DeckEdit],
    rationale: str,
    max_iters: int = 3,
    cpus: int = 4,
    quasi_static: bool = False,
    wait_s: int = 25,
    ctx: Context = None,
) -> RunStatus:
    """Edit a parked design's deck and re-run it, recording the reasoning.

    Edits that remove an output request, or most of the deck, are refused: a run
    is judged on its output, so deleting the output is not a fix.

    Args:
        sweep: The sweep name.
        design_id: The parked design to repair.
        edits: Literal find and replace pairs, applied in order.
        rationale: Why this should fix the diagnosed failure. Kept in the fix log.
        max_iters: Most solver runs to attempt.
        cpus: CPUs for the solver.
        quasi_static: True for a slow event such as a crush or a press.
        wait_s: How long to wait before returning a run_id to follow (55 at most).
    """
    from .sweep import get_parked
    if get_parked(sweep, design_id) is None:
        raise ToolError("No parked design '%s' in sweep '%s'." % (design_id, sweep))
    return await _start("reasoned_fix", design_id, {
        "sweep": sweep, "edits": [e.model_dump() for e in edits], "rationale": rationale,
        "max_iters": max_iters, "cpus": cpus, "quasi_static": quasi_static}, wait_s, ctx)


@tool("Follow a run", READ)
async def get_run(run_id: str, wait_s: int = 0, ctx: Context = None) -> RunStatus:
    """State, progress and result of a background run.

    Args:
        run_id: As returned by the tool that started it.
        wait_s: Wait up to this long (55 at most) for it to finish.
    """
    return await _follow(run_id, wait_s, ctx)


@tool("List runs", READ)
def list_runs(active_only: bool = False, limit: int = 20) -> RunList:
    """Background runs, newest first. Use this to pick up work after a restart.

    Args:
        active_only: Only runs that are queued or running.
        limit: Most runs to return.
    """
    found = [r for r in runs.list_runs() if not active_only or r["state"] in runs.ACTIVE]
    out = []
    for r in found[:max(1, limit)]:
        r.pop("steps", None)  # get_run has the detail
        if r.get("summary"):
            r["summary"] = r["summary"].splitlines()[0]
        out.append(_view(r))
    return RunList(runs=out)


@tool("Cancel a run", STOP)
async def cancel_run(run_id: str, wait_s: int = 20) -> RunStatus:
    """Stop a run and the solver under it, releasing its licence tokens.

    Args:
        run_id: The run to stop. One that has already finished is left alone.
        wait_s: Wait up to this long for the solver to stop.
    """
    await asyncio.to_thread(runs.cancel, run_id)
    return await _follow(run_id, wait_s, None)


# --------------------------------------------------------------------------
# inspection
# --------------------------------------------------------------------------

@tool("Check the environment", READ)
def check_environment() -> Environment:
    """Whether Abaqus was found, where jobs run, and what to do if it was not."""
    ok = CONFIG.available()
    return Environment(
        server_version=__version__, sdk_version=_pkg_version("mcp"),
        abaqus_command=CONFIG.command, abaqus_available=ok,
        runs_dir=str(Path(CONFIG.runs_dir).resolve()),
        default_cpus=CONFIG.default_cpus, job_timeout_s=CONFIG.job_timeout_s,
        live_cae="on" if _live_on else (
            "off. To let this server work in an open Abaqus/CAE window, the user sets "
            "ABAQUS_AGENT_LIVE_CAE=1 in its configuration (stdio only) and restarts it."),
        advice=None if ok else (
            "No Abaqus launcher was found, so nothing can be solved or built. Put it "
            "on PATH, or set ABAQUS_AGENT_COMMAND to its full path. In a container, "
            "mount the host's Abaqus and make its licence server reachable. Reading "
            "decks and checking specs still works."))


@tool("Inspect a deck", READ, text=True)
def inspect_deck(inp_path: str) -> str:
    """Summarise what is actually in an Abaqus input deck.

    Reports the mesh, materials, sections, sets, steps, loads and boundary
    conditions a deck defines, plus any references pointing at names the deck
    never defines. Also checks for mistakes Abaqus accepts silently: mixed
    units, missing density, over-long lines, nothing holding the model, no energy
    output. Reads the file only: no solver, no licence token.

    Args:
        inp_path: Path to the .inp deck, or a job name under the runs directory.
    """
    from .inp import Deck
    from .fixes import _referenced_names
    p = Path(inp_path)
    if not p.is_file():
        if not _is_name(inp_path):
            raise ToolError("No deck at %s" % inp_path)
        cand = _job_dir(inp_path) / ("%s.inp" % inp_path)
        if cand.is_file():
            p = cand
        else:
            raise ToolError("No deck at %s (also tried %s)" % (inp_path, cand))

    deck = Deck.load(p)
    defined = deck.defined_names()
    counts = {}
    for b in deck.blocks:
        if not b.is_comment and b.keyword:
            counts[b.keyword] = counts.get(b.keyword, 0) + 1

    out = ["Deck: %s" % p, "%d keyword blocks" % sum(counts.values()), ""]
    groups = (
        ("MESH", ("NODE", "ELEMENT")),
        ("SECTIONS", ("SOLID SECTION", "SHELL SECTION", "BEAM SECTION",
                      "MEMBRANE SECTION")),
        ("MATERIALS", ("MATERIAL", "ELASTIC", "PLASTIC", "DENSITY")),
        ("STEPS", ("STEP", "STATIC", "DYNAMIC", "VISCO", "FREQUENCY", "BUCKLE",
                   "HEAT TRANSFER")),
        ("LOADS/BCs", ("BOUNDARY", "CLOAD", "DLOAD", "DSLOAD", "TEMPERATURE",
                       "INITIAL CONDITIONS")),
        ("INTERACTIONS", ("CONTACT", "CONTACT PAIR", "TIE", "SURFACE",
                          "SURFACE INTERACTION")),
        ("OUTPUT", ("OUTPUT", "NODE OUTPUT", "ELEMENT OUTPUT", "ENERGY OUTPUT",
                    "NODE PRINT", "EL PRINT")),
    )
    for title, kws in groups:
        present = ["*%s x%d" % (k, counts[k]) for k in kws if k in counts]
        if present:
            out.append("%-14s %s" % (title + ":", ", ".join(present)))

    out.append("")
    for cat in ("material", "nset", "elset", "surface"):
        names = sorted(defined.get(cat) or [])
        if names:
            shown = ", ".join(names[:12])
            if len(names) > 12:
                shown += ", ... (%d total)" % len(names)
            out.append("%-9s %s" % (cat + ":", shown))

    # Dangling references are the commonest reason a deck refuses to run.
    refs = _referenced_names(deck)
    dangling = []
    for name in refs["material"]:
        if name not in defined["material"]:
            dangling.append("material '%s'" % name)
    for name in refs["set"]:
        if name not in (defined["nset"] | defined["elset"]):
            dangling.append("set '%s'" % name)
    out.append("")
    if dangling:
        out.append("DANGLING REFERENCES (this deck will not run):")
        for d in dangling:
            out.append("  " + d)
        out.append("autocorrect_simulation can usually repair these.")
    else:
        out.append("No dangling set/material references.")
    from .preflight import check_deck, format_findings
    out += ["", format_findings(check_deck(p))]
    return "\n".join(out)


@tool("List jobs", READ)
def list_jobs() -> JobList:
    """Every job folder under the runs directory."""
    root = Path(CONFIG.runs_dir)
    names = sorted(p.name for p in root.iterdir()
                   if p.is_dir() and not p.name.startswith("_")) if root.is_dir() else []
    return JobList(runs_dir=str(root.resolve()), jobs=names)


@tool("Job status", READ)
def get_job_status(job_name: str) -> JobStatusResult:
    """Parse a job's .sta, .msg and .dat into one status and its diagnostics.

    Args:
        job_name: The job to read.
    """
    rep = build_report(job_name, _existing_job(job_name))
    return JobStatusResult(job_name=job_name, status=rep.status.value,
                           error_categories=rep.error_categories, summary=rep.summary())


_READABLE = ("inp", "sta", "msg", "dat", "log")


@tool("Read a job file", READ, text=True)
def read_job_file(
    job_name: str,
    extension: Literal["inp", "sta", "msg", "dat", "log"] = "msg",
    max_lines: int = 200,
) -> str:
    """The last lines of one of a job's text files.

    Args:
        job_name: The job to read.
        extension: Which file.
        max_lines: How many lines, counted from the end.
    """
    if extension not in _READABLE:
        raise ToolError("extension must be one of %s" % ", ".join(_READABLE))
    f = _existing_job(job_name) / ("%s.%s" % (job_name, extension))
    if not f.is_file():
        raise ToolError("Job '%s' has no .%s file." % (job_name, extension))
    lines = f.read_text(errors="replace").splitlines()
    return "\n".join(lines[-max(1, max_lines):])


def _extracted(job_name: str) -> Dict[str, Any]:
    _existing_job(job_name)
    res = extract_results(job_name)
    if not res.get("ok"):
        raise ToolError("Results unavailable for '%s': %s" % (job_name, res.get("error")))
    return res


@tool("Get results", READ)
def get_results(job_name: str) -> Results:
    """Peak stress, displacement, plastic strain, reactions and energy ratios.

    These are the solver's numbers. Use check_validity before relying on them.

    Args:
        job_name: A job with an .odb.
    """
    return Results(job_name=job_name, steps=_extracted(job_name)["steps"])


@tool("Judge a result", READ)
def check_validity(job_name: str, quasi_static: bool = False) -> Validity:
    """Whether a completed job can be believed, from its energy balance.

    A solver that finishes has not shown the answer is right: hourglassing can
    carry the load, or energy can drift, and the job still reports success.

    Args:
        job_name: The job to judge.
        quasi_static: True for a slow event such as a crush or a press. High
            kinetic energy is only a fault when it is.
    """
    from .validity import assess
    v = assess(_extracted(job_name), quasi_static=quasi_static)
    return Validity(
        job_name=job_name,
        verdict="rejected" if not v.valid else "valid" if v.checked else "unverified",
        failures=v.failures, checks=v.checks, metrics=v.metrics, remedy=v.remedy)


@tool("Render a contour plot",
      ToolAnnotations(read_only_hint=False, destructive_hint=False,
                      idempotent_hint=True, open_world_hint=False), text=True)
def render_result_image(
    job_name: str,
    variable: str = "S",
    view: Literal["iso", "front", "back", "left", "right", "top", "bottom"] = "iso",
    frame: int = -1,
    deformation_scale: float = 1.0,
) -> list:
    """A picture of the results on the deformed shape, returned as an image.

    Takes around 20 seconds and borrows an Abaqus/CAE or Viewer licence token.

    Args:
        job_name: A job with an .odb.
        variable: Field to contour, such as S, PEEQ, U, SDEG or STATUS. If the
            frame does not have it, another field is used and named.
        view: Camera direction.
        frame: Frame index; -1 is the last.
        deformation_scale: Displacement magnification; 1 is true scale.
    """
    from .render import format_render, render_odb
    _existing_job(job_name)
    res = render_odb(job_name, variable=variable, view=view, frame=frame,
                     deformation_scale=deformation_scale)
    if not res.get("ok"):
        raise ToolError(format_render(res))
    return [format_render(res), Image(path=res["png"])]


# --------------------------------------------------------------------------
# specs
# --------------------------------------------------------------------------

@tool("Get a spec template", READ)
def get_spec_template(kind: Literal["parametric", "cad"] = "parametric") -> SpecTemplate:
    """A complete example spec to adapt for build_model or build_and_simulate.

    Args:
        kind: "parametric" builds a shape from dimensions; "cad" imports a STEP
            or IGES file.
    """
    return SpecTemplate(spec=example_spec() if kind == "cad" else example_parametric_spec(),
                        parametric_shapes=dict(PARAM_SHAPES))


@tool("Check a spec", READ)
def validate_simulation_spec(spec: Dict[str, Any]) -> SpecCheck:
    """Check a spec against the schema without building anything.

    Args:
        spec: The simulation spec.
    """
    problems = validate_spec(spec)
    return SpecCheck(valid=not problems, problems=problems)


# --------------------------------------------------------------------------
# sweeps
# --------------------------------------------------------------------------

@tool("Sweep status", READ)
def sweep_status(sweep: str) -> SweepStatus:
    """How many designs are valid, parked or abandoned so far.

    Args:
        sweep: The sweep name.
    """
    from .sweep import load_state
    d = CONFIG.runs_dir / "_sweeps" / check_name(sweep, "sweep name")
    if not d.is_dir():
        raise ToolError("No sweep named '%s'." % sweep)
    counts: Dict[str, int] = {}
    for o in load_state(sweep).values():
        counts[o.status] = counts.get(o.status, 0) + 1
    return SweepStatus(sweep=sweep, counts=counts, results_table=str(d / "results.csv"),
                       fix_log=str(d / "fixlog.jsonl"))


@tool("List parked designs", READ, text=True)
def list_parked_failures(sweep: str) -> str:
    """List the designs a sweep could not resolve on its own.

    These are waiting for judgement: each either failed to converge, or
    converged to something the physical-validity gate rejected. Use
    get_parked_failure to read the diagnostics for one.

    Args:
        sweep: The sweep name.
    """
    from .sweep import list_parked
    parked = list_parked(sweep)
    if not parked:
        return "Nothing parked in sweep '%s' -- either all designs resolved, or it has not run." % sweep
    lines = ["%d design(s) awaiting judgement in '%s':" % (len(parked), sweep)]
    for p in parked:
        bits = []
        if p["error_categories"]:
            bits.append("errors: " + ", ".join(p["error_categories"]))
        if p["validity_failures"]:
            bits.append("rejected: " + ", ".join(p["validity_failures"]))
        if p["fixes_already_tried"]:
            bits.append("already tried: " + ", ".join(p["fixes_already_tried"]))
        lines.append("  %-24s %s" % (p["design_id"], p["parked_because"][:90]))
        for b in bits:
            lines.append("      " + b)
    return "\n".join(lines)


@tool("Read a parked design", READ, text=True)
def get_parked_failure(sweep: str, design_id: str, deck_chars: int = 8000) -> str:
    """Full diagnostics for one parked design, to reason about before fixing.

    Returns the solver status, the error-level diagnostics, the tail of the
    .sta and .msg, any input-processor errors, the validity verdict, the fixes
    already attempted, and the deck itself.

    Args:
        sweep: The sweep name.
        design_id: Which parked design to inspect.
        deck_chars: How much of the .inp to include (from the start).
    """
    from .sweep import get_parked
    b = get_parked(sweep, design_id)
    if b is None:
        raise ToolError("No parked design '%s' in sweep '%s'." % (design_id, sweep))

    out = ["design: %s" % design_id,
           "params: %s" % json.dumps(b.get("params") or {}),
           "parked because: %s" % b.get("parked_because", ""),
           "solver status: %s (succeeded=%s)"
           % (b.get("solver_status"), b.get("succeeded"))]

    val = b.get("validity")
    if val:
        out.append("")
        out.append("VALIDITY: %s" % ("valid" if val.get("valid") else "REJECTED"))
        for c in val.get("checks", []):
            out.append("  " + c)
        if val.get("remedy"):
            out.append("  remedy: " + val["remedy"])

    if b.get("errors"):
        out.append("")
        out.append("ERROR-LEVEL DIAGNOSTICS:")
        for e in b["errors"]:
            loc = ""
            if e.get("node"):
                loc = " (node %s%s)" % (e["node"], ", DOF %s" % e["dof"] if e.get("dof") else "")
            elif e.get("element"):
                loc = " (element %s)" % e["element"]
            out.append("  [%s]%s %s" % (e.get("category"), loc, (e.get("text") or "")[:300]))

    if b.get("dat_errors"):
        out.append("")
        out.append("INPUT-PROCESSOR ERRORS (.dat):")
        out.append(b["dat_errors"])

    for key, title in (("sta_tail", "STATUS FILE (.sta) tail"),
                       ("msg_tail", "MESSAGE FILE (.msg) tail")):
        if b.get(key):
            out.append("")
            out.append(title + ":")
            out.append(b[key])

    if b.get("fixes_already_tried"):
        out.append("")
        out.append("ALREADY TRIED (do not repeat): "
                   + ", ".join(b["fixes_already_tried"]))
    if b.get("stopped_reason"):
        out.append("loop stopped: " + b["stopped_reason"])

    if b.get("deck"):
        out.append("")
        out.append("DECK (%s):" % b.get("deck_path", ""))
        out.append(b["deck"][:max(0, deck_chars)])
    return "\n".join(out)


@tool("Read the fix log", READ, text=True)
def get_fix_log(sweep: str) -> str:
    """The record of every reasoned fix attempted in a sweep, successful or not.

    What failed, what was diagnosed, what changed, and whether it then
    converged.

    Args:
        sweep: The sweep name.
    """
    from .sweep import fix_log
    entries = fix_log(sweep)
    if not entries:
        return "No reasoned fixes recorded for sweep '%s' yet." % sweep
    lines = ["%d reasoned fix attempt(s) in '%s':" % (len(entries), sweep)]
    for e in entries:
        lines.append("")
        lines.append("%s  %s -> %s" % (e.get("at", ""), e["design_id"], e["outcome"]))
        lines.append("  was      : %s" % e.get("was", ""))
        lines.append("  rationale: %s" % e.get("rationale", ""))
        for ed in e.get("edits", []):
            lines.append("  edit     : %s" % ed)
        lines.append("  result   : %s" % e.get("reason", ""))
    return "\n".join(lines)


@tool("What changed", READ, text=True)
def whats_new(version: str = "") -> str:
    """What changed in this release, and in earlier ones.

    Args:
        version: A specific version such as "0.3.0". Omit for the current
            release, or pass "all" for the whole history.
    """
    from .changelog import render_changelog
    return render_changelog(version or None)


# --------------------------------------------------------------------------
# resources: the same files, for clients that attach context
# --------------------------------------------------------------------------

@server.resource("abaqus://jobs/{job_name}/{extension}", title="Abaqus job file",
                 mime_type="text/plain")
def job_file(job_name: str, extension: str) -> str:
    """The tail of a job's inp, sta, msg, dat or log file."""
    return read_job_file(job_name, extension, 500)  # type: ignore[arg-type]


@server.resource("abaqus://changelog", title="abaqus-mcp changelog",
                 mime_type="text/markdown")
def changelog() -> str:
    """Release notes for every version."""
    return whats_new("all")


_live_on = False


def enable_live_cae() -> None:
    """Add the cae_* tools. Off by default: they run arbitrary Python."""
    global _live_on
    if not _live_on:
        from .live_tools import register
        register(tool)
        _live_on = True


def main() -> None:
    """``abaqus-mcp [stdio | streamable-http]``, or set ABAQUS_AGENT_TRANSPORT.

    ``abaqus-mcp install-cae-plugin [folder]`` installs the Abaqus/CAE plug-in
    that live control needs.

    HTTP binds to 127.0.0.1:8000 unless ABAQUS_AGENT_HOST and ABAQUS_AGENT_PORT
    say otherwise. The server has no authentication, so keep it on localhost.
    """
    if sys.argv[1:2] == ["install-cae-plugin"]:
        dest = live.install_plugin(*sys.argv[2:3])
        print("Installed in %s\nRestart Abaqus/CAE, then choose Plug-ins > Abaqus MCP > "
              "Allow AI control.\nThe server also needs ABAQUS_AGENT_LIVE_CAE=1." % dest)
        return
    transport = (sys.argv[1] if len(sys.argv) > 1
                 else os.environ.get("ABAQUS_AGENT_TRANSPORT", "stdio"))
    if transport not in ("stdio", "streamable-http"):
        extra = (" The sse transport is deprecated in MCP and was removed here in 0.4.0."
                 if transport == "sse" else "")
        sys.stderr.write("Unknown transport '%s'; use stdio or streamable-http.%s\n"
                         % (transport, extra))
        raise SystemExit(2)

    if live.enabled():
        if transport == "stdio":
            enable_live_cae()
        else:
            # No authentication here, so anyone reaching the port could run code.
            sys.stderr.write("[abaqus-mcp] ABAQUS_AGENT_LIVE_CAE ignored: live control "
                             "works over stdio only.\n")

    # stderr only: over stdio, stdout is the protocol channel.
    sys.stderr.write("[abaqus-mcp] v%s, %s, Abaqus: %s (available=%s), runs: %s\n" % (
        __version__, transport, CONFIG.command, CONFIG.available(), CONFIG.runs_dir))
    sys.stderr.flush()

    if transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport="streamable-http",
                   host=os.environ.get("ABAQUS_AGENT_HOST", "127.0.0.1"),
                   port=int(os.environ.get("ABAQUS_AGENT_PORT", "8000")))


# Keep this last: tools registered below it would not exist under `python -m`.
if __name__ == "__main__":
    main()
