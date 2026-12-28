"""A stand-in for the Abaqus launcher, so process handling is tested for real.

The deck's *HEADING line picks the behaviour: ok, contaminated, dies_early or slow.
"slow" starts a grandchild, as the real launcher does, and records its PID.
"""
import json
import pathlib
import subprocess
import sys
import time

args = sys.argv[1:]
if args[0] == "python":
    job = pathlib.Path(args[2]).stem
    ratio = json.loads(pathlib.Path(args[2]).read_text())["ae"]
    pathlib.Path("results.json").write_text(json.dumps({"status": "ok", "steps": [{
        "step": "Step-1", "max_von_mises": 100.0,
        "energy": {"max_ALLAE_over_ALLIE": ratio, "ETOTAL_drift_over_ALLIE": 0.0}}]}))
    raise SystemExit(0)

job = args[0].split("=", 1)[1]
mode = pathlib.Path(job + ".inp").read_text().splitlines()[1].strip()
if mode == "dies_early":
    raise SystemExit(1)
if mode == "slow":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    pathlib.Path("grandchild.pid").write_text(str(child.pid))
    time.sleep(120)
pathlib.Path(job + ".odb").write_text(json.dumps({"ae": 0.99 if mode == "contaminated" else 0.01}))
pathlib.Path(job + ".sta").write_text(" THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n")
