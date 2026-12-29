"""Checks on a deck before it is run.

Aimed at mistakes the solver accepts without complaint, so that the job completes
and the answer is wrong. These read the file only: no solver and no licence.

They are heuristics, so each finding says what was seen, and nothing here blocks
a run. When a deck uses *INCLUDE, part of the model is out of sight and the
"nothing defines this" checks are skipped.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Union

from .inp import Block, Deck

LINE_LIMIT = 256


@dataclass
class Finding:
    level: str  # "error" or "warning"
    check: str
    message: str

    def __str__(self) -> str:
        return "%s [%s] %s" % (self.level.upper(), self.check, self.message)


def _first_number(block: Block, column: int = 0) -> Optional[float]:
    for line in block.data_lines:
        cells = line.split(",")
        if len(cells) > column:
            try:
                return float(cells[column].strip().lower().replace("d", "e"))
            except ValueError:
                return None
    return None


def _unit_problem(name: str, e: float, rho: float) -> Optional[Finding]:
    """Stiffness and density that do not belong to one set of units.

    Only the two common systems are judged, where a metal's modulus gives away
    which one is meant. Anything else is left alone.
    """
    if 5e4 <= e <= 5e5:  # a metal in MPa, so lengths are in mm
        ok = 1e-9 <= rho <= 2.5e-8 or 1e-3 <= rho <= 2.5e-2
        want = "about 7.85e-9 for steel (tonne/mm3)"
    elif 5e10 <= e <= 5e11:  # a metal in Pa, so lengths are in m
        ok = 1e3 <= rho <= 2.5e4
        want = "about 7850 for steel (kg/m3)"
    else:
        return None
    if ok:
        return None
    return Finding("warning", "units", (
        "Material '%s' has modulus %g with density %g. With that modulus the density "
        "should be %s. Mixed units run without error and give wrong inertia." %
        (name, e, rho, want)))


def check_text(text: str) -> List[Finding]:
    out: List[Finding] = []
    long_lines = [i for i, line in enumerate(text.splitlines(), 1)
                  if len(line.rstrip()) > LINE_LIMIT and not line.startswith("**")]
    if long_lines:
        out.append(Finding("error", "long_line", (
            "Line(s) %s are over %d characters. Abaqus can cut the rest off without an "
            "error, dropping nodes from a set, for example. Split them." %
            (", ".join(map(str, long_lines[:8])), LINE_LIMIT))))

    deck = Deck.parse(text)
    blocks = [b for b in deck.blocks if not b.is_comment]
    has = {b.keyword for b in blocks}
    partial = "INCLUDE" in has

    materials = []  # (name, modulus, density)
    for b in blocks:
        if b.keyword == "MATERIAL":
            materials.append([b.param("NAME") or "?", None, None])
        elif materials and b.keyword == "ELASTIC" and (
                b.param("TYPE") or "ISOTROPIC").upper().startswith("ISO"):
            materials[-1][1] = _first_number(b)
        elif materials and b.keyword == "DENSITY":
            materials[-1][2] = _first_number(b)
    for name, e, rho in materials:
        if e and rho:
            f = _unit_problem(name, e, rho)
            if f:
                out.append(f)

    if partial:
        return out

    if "STEP" not in has:
        out.append(Finding("error", "no_step", "There is no *STEP, so nothing is analysed."))
        return out

    inertial = [k for k in ("DYNAMIC", "FREQUENCY") if k in has]
    inertial += [b.keyword + " " + word for b in blocks if b.keyword in ("DLOAD", "DSLOAD")
                 for word in ("GRAV", "CENTRIF") if any(word in d.upper() for d in b.data_lines)]
    if inertial and "DENSITY" not in has and "MASS" not in has:
        out.append(Finding("error", "no_density",
                           "*%s needs mass, but no *DENSITY is defined." % inertial[0]))

    if "STATIC" in has and "BOUNDARY" not in has and "INERTIA RELIEF" not in has:
        out.append(Finding("warning", "no_restraint", (
            "A static step with no *BOUNDARY. Unless something else holds it, the model "
            "can move freely.")))

    energy = "ENERGY OUTPUT" in has or any(
        b.keyword == "OUTPUT" and b.has_param("HISTORY")
        and (b.param("VARIABLE") or "").upper() in ("PRESELECT", "ALL") for b in blocks)
    if not energy and ("STATIC" in has or "DYNAMIC" in has):
        out.append(Finding("warning", "no_energy_output", (
            "No energy history is requested, so the result cannot be checked and will "
            "be reported as 'unverified'. Add '*OUTPUT, HISTORY, VARIABLE=PRESELECT'.")))
    return out


def check_deck(path: Union[str, Path]) -> List[Finding]:
    return check_text(Path(path).read_text(errors="replace"))


def format_findings(findings: List[Finding]) -> str:
    if not findings:
        return "Checks before running: nothing found."
    return "CHECKS BEFORE RUNNING\n" + "\n".join("  %s" % f for f in findings)
