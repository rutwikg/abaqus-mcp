"""Pre-run deck checks, launcher discovery, and Python 3 kernels. No solver needed."""
import ast
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from abaqus_mcp.config import _versioned_launchers
from abaqus_mcp.preflight import check_deck, check_text

GOOD = """*HEADING
ok
*MATERIAL, NAME=STEEL
*ELASTIC
%s, 0.3
*DENSITY
%s,
*STEP
*DYNAMIC, EXPLICIT
, 0.01
*BOUNDARY
FIXED, 1, 3
*OUTPUT, HISTORY, VARIABLE=PRESELECT
*END STEP
"""


def names(text):
    return [f.check for f in check_text(text)]


def test_consistent_units_pass():
    for e, rho in (("210000.", "7.85e-9"), ("210000.", "7.85e-3"), ("2.1E11", "7850."),
                   ("70000.", "2.7D-9"), ("3.0E7", "7.3e-4"), ("5.0", "1.1e-9")):
        assert names(GOOD % (e, rho)) == [], (e, rho, names(GOOD % (e, rho)))
    print("OK consistent and unfamiliar unit systems raise nothing")


def test_mixed_units_are_caught():
    for e, rho in (("210000.", "7850."), ("210000.", "7.85e-6"), ("2.1E11", "7.85e-9")):
        assert names(GOOD % (e, rho)) == ["units"], (e, rho)
    print("OK mixed units caught")


def test_missing_pieces_are_caught():
    deck = GOOD % ("210000.", "7.85e-9")
    assert names(deck.replace("*DENSITY\n7.85e-9,\n", "")) == ["no_density"]
    assert names(deck.replace("*OUTPUT, HISTORY, VARIABLE=PRESELECT\n", "")) == ["no_energy_output"]
    assert names(deck.replace("*DYNAMIC, EXPLICIT", "*STATIC").replace(
        "*BOUNDARY\nFIXED, 1, 3\n", "")) == ["no_restraint"]
    assert "no_step" in names("*HEADING\nx\n")
    assert names("*HEADING\nx\n*INCLUDE, INPUT=rest.inp\n") == []
    print("OK missing density, output, restraint and step caught; *INCLUDE respected")


def test_long_lines_are_caught():
    deck = GOOD % ("210000.", "7.85e-9")
    ids = ", ".join(str(100000 + i) for i in range(40))
    assert names(deck + "*NSET, NSET=A\n" + ids + "\n") == ["long_line"]
    assert names(deck + "** " + "x" * 400 + "\n") == []
    print("OK over-long data lines caught, comments ignored")


def test_reference_decks():
    assert check_deck(ROOT / "tests/models/hourglass_demo.inp") == []
    print("OK a clean reference deck raises nothing")


def test_newest_launcher_first():
    d = Path(tempfile.mkdtemp())
    for n in ("abq2022", "abq2026", "abq2024", "abq_cae_open", "abaqus"):
        (d / (n + ".bat")).touch()
    assert [p.stem for p in _versioned_launchers(d)] == ["abq2026", "abq2024", "abq2022"]
    print("OK newest Abaqus launcher preferred")


def test_kernel_scripts_suit_python_3():
    for f in (ROOT / "abaqus_mcp" / "scripts_py27").glob("*.py"):
        ast.parse(f.read_text(encoding="utf-8"))
    src = (ROOT / "abaqus_mcp/scripts_py27/build_from_spec.py").read_text(encoding="utf-8")
    fn = next(n for n in ast.parse(src).body
              if isinstance(n, ast.FunctionDef) and n.name == "to_str")
    scope = {}
    exec(compile(ast.Module([fn], []), "to_str", "exec"), scope)
    assert scope["to_str"]({"a": ["b", 1]}) == {"a": ["b", 1]}
    print("OK the model builder's string handling works on Python 3")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("\nAll preflight tests passed.")
