"""Drive the Abaqus solver: stage a deck, run it headless, collect a report.

Processes are started by :mod:`launch`. We run with ``interactive`` so the subprocess lifetime equals the analysis lifetime, which
makes completion detection trivial (process exit) while we still read the
progress files afterwards.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Optional, Union

from .config import CONFIG, AbaqusConfig
from .launch import run_abaqus
from .names import check_name, name_from_stem
from .parsers import Diagnostic, JobStatus
from .report import JobReport, build_report

# Cleared before a job name is re-run. The outputs matter as much as the locks:
# a finished .sta is taken as proof of success, so one left over from the last
# run turns a job that dies early into a false COMPLETED.
_STALE_ARTIFACTS = (".lck", ".023", ".mdl", ".stt", ".prt", ".sim", ".odb_f",
                    ".sta", ".msg", ".dat", ".odb", ".log", ".abq", ".pac",
                    ".res", ".sel")


class SolverNotFound(RuntimeError):
    pass


def stage_deck(inp_path: Union[str, Path], job_name: str, cfg: AbaqusConfig = CONFIG) -> Path:
    """Copy an .inp into a clean per-job run directory. Returns the staged path."""
    src = Path(inp_path)
    if not src.is_file():
        raise FileNotFoundError("Input deck not found: %s" % src)
    job_dir = cfg.job_dir(check_name(job_name))
    dst = job_dir / (job_name + ".inp")
    # The deck may already be the staged file (e.g. exported here by the CAE
    # builder); copying it onto itself would raise SameFileError.
    if src.resolve() != dst.resolve():
        shutil.copyfile(src, dst)
    return dst


def _clear_stale(job_dir: Path, job_name: str) -> None:
    """Remove everything a previous run of this job name left behind."""
    for ext in _STALE_ARTIFACTS:
        f = job_dir / (job_name + ext)
        for attempt in range(10):
            try:
                f.unlink()
                break
            except FileNotFoundError:
                break
            except OSError as exc:  # a dying solver can hold a file briefly
                if attempt == 9:
                    raise RuntimeError(
                        "Cannot clear %s from the previous run (%s). Is it open in "
                        "Abaqus/Viewer?" % (f.name, exc)) from exc
                time.sleep(0.3)


def run_job(
    job_name: str,
    cpus: Optional[int] = None,
    timeout_s: Optional[int] = None,
    cfg: AbaqusConfig = CONFIG,
) -> JobReport:
    """Run an already-staged job to completion and return its report.

    Assumes ``<job_name>.inp`` exists in ``cfg.job_dir(job_name)`` (use
    ``stage_deck`` first). Blocks until the solver exits or the timeout fires.
    """
    if not cfg.available():
        raise SolverNotFound(
            "Abaqus command '%s' not found. Set ABAQUS_AGENT_COMMAND." % cfg.command
        )
    job_dir = cfg.job_dir(job_name)
    if not (job_dir / (job_name + ".inp")).is_file():
        raise FileNotFoundError(
            "No staged deck %s.inp in %s (call stage_deck first)." % (job_name, job_dir)
        )

    _clear_stale(job_dir, job_name)
    cpus = cpus or cfg.default_cpus
    timeout_s = timeout_s or cfg.job_timeout_s
    args = ["job=%s" % job_name, "interactive", "ask_delete=OFF"]
    if cpus > 1:
        args.append("cpus=%d" % cpus)

    start = time.time()
    done = run_abaqus(cfg, args, job_dir, timeout_s)
    returncode, stdout = done.returncode, done.output
    wallclock = time.time() - start

    stdout_tail = "\n".join(stdout.splitlines()[-40:])
    report = build_report(
        job_name=job_name,
        job_dir=job_dir,
        returncode=returncode,
        wallclock_s=wallclock,
        stdout_tail=stdout_tail,
    )
    if done.timed_out:
        # The solver is dead, so a half-written .sta must not read as RUNNING.
        report.status = JobStatus.ABORTED
        report.msg.diagnostics.append(Diagnostic(
            kind="error", category="timeout", source="runner",
            text="stopped after the %ds time limit; raise timeout_s or cut the "
                 "model down" % timeout_s))
    return report


def run_deck(
    inp_path: Union[str, Path],
    job_name: Optional[str] = None,
    cpus: Optional[int] = None,
    timeout_s: Optional[int] = None,
    cfg: AbaqusConfig = CONFIG,
) -> JobReport:
    """Convenience: stage an arbitrary .inp then run it."""
    src = Path(inp_path)
    job_name = job_name or name_from_stem(src.stem)
    stage_deck(src, job_name, cfg)
    return run_job(job_name, cpus=cpus, timeout_s=timeout_s, cfg=cfg)
