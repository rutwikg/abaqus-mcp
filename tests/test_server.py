"""The server over real MCP sessions, driving a fake Abaqus through real processes.

No licence needed. Checks what a client sees, plus the defects 0.4.0 fixed:
missing tools under `python -m`, paths escaping the runs folder, stale success,
and solvers surviving a timeout or a cancel.
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="abaqus_mcp_"))
FAKE = ROOT / "tests" / "fake_abaqus" / "abaqus.py"
if os.name == "nt":
    LAUNCHER = TMP / "abaqus.bat"
    LAUNCHER.write_text('@"%s" "%s" %%*\r\n' % (sys.executable, FAKE))
else:
    LAUNCHER = TMP / "abaqus"
    LAUNCHER.write_text('#!/bin/sh\n"%s" "%s" "$@"\n' % (sys.executable, FAKE))
    LAUNCHER.chmod(0o755)
os.environ["ABAQUS_AGENT_COMMAND"] = str(LAUNCHER)
os.environ["ABAQUS_AGENT_RUNS_DIR"] = str(TMP / "runs")
sys.path.insert(0, str(ROOT))

from mcp import StdioServerParameters  # noqa: E402
from mcp.client import Client  # noqa: E402

from abaqus_mcp import __version__  # noqa: E402
from abaqus_mcp.server import server  # noqa: E402

LONG = {"run_simulation", "autocorrect_simulation", "build_model", "build_and_simulate",
        "start_sweep", "apply_reasoned_fix"}


def deck(name, mode):
    p = TMP / (name + ".inp")
    p.write_text("*HEADING\n%s\n*STEP\n*STATIC\n0.1, 1.0\n*OUTPUT, HISTORY\n*END STEP\n" % mode)
    return str(p)


def alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


async def call(c, name, **args):
    r = await c.call_tool(name, args)
    text = r.content[0].text if r.content else ""
    assert not r.is_error, "%s failed: %s" % (name, text)
    return r.structured_content if r.structured_content is not None else text


async def fails(c, name, needle, **args):
    r = await c.call_tool(name, args)
    assert r.is_error, "%s should have failed" % name
    assert needle in r.content[0].text, r.content[0].text


async def grandchild(job):
    f = TMP / "runs" / job / "grandchild.pid"
    for _ in range(150):
        if f.is_file() and f.read_text():
            return int(f.read_text())
        await asyncio.sleep(0.1)
    raise AssertionError("the solver never started")


async def test_surface(c):
    tools = {t.name: t for t in (await c.list_tools()).tools}
    assert LONG | {"get_run", "cancel_run", "list_runs", "check_validity"} <= set(tools)
    for t in tools.values():
        assert t.title and t.description and t.annotations, t.name
        assert "ctx" not in t.input_schema.get("properties", {}), t.name
    for n in LONG:
        assert not tools[n].annotations.read_only_hint and tools[n].output_schema, n
        assert "wait_s" in tools[n].input_schema["properties"], n
    assert tools["get_results"].annotations.read_only_hint
    env = await call(c, "check_environment")
    assert env["abaqus_available"] and env["server_version"] == __version__
    r = await c.read_resource("abaqus://changelog")
    assert __version__ in r.contents[0].text
    print("OK surface: %d tools, SDK %s" % (len(tools), env["sdk_version"]))
    return set(tools)


async def test_python_dash_m(expected):
    p = StdioServerParameters(command=sys.executable, args=["-m", "abaqus_mcp.server"],
                              cwd=str(ROOT), env=dict(os.environ))
    async with Client(p) as c:
        got = {t.name for t in (await c.list_tools()).tools}
        assert got == expected, expected - got
        r = await call(c, "run_simulation", inp_path=deck("stdio_ok", "ok"), wait_s=30)
        assert r["outcome"] == "valid", r
    print("OK python -m serves all %d tools and solves over stdio" % len(got))


async def test_outcomes(c):
    good, bad = await asyncio.gather(
        call(c, "run_simulation", inp_path=deck("good", "ok"), wait_s=30),
        call(c, "autocorrect_simulation", inp_path=deck("bad", "contaminated"), wait_s=30))
    assert (good["state"], good["outcome"]) == ("completed", "valid"), good
    assert (bad["state"], bad["outcome"]) == ("completed", "rejected"), bad
    assert "Do not report" in bad["next_step"]
    v = await call(c, "check_validity", job_name="bad")
    assert v["verdict"] == "rejected" and v["failures"] == ["artificial_energy"]
    print("OK outcomes: a completed but contaminated run is 'rejected'")


async def test_stale_success(c):
    a = await call(c, "run_simulation", inp_path=deck("stale", "ok"), wait_s=30)
    assert a["outcome"] == "valid"
    b = await call(c, "run_simulation", inp_path=deck("stale", "dies_early"), wait_s=30)
    assert b["outcome"] == "not_converged", b
    print("OK a run that dies early does not inherit the last run's success")


async def test_errors_and_names(c):
    (TMP / "outside.txt").write_text("SECRET")
    await fails(c, "get_job_status", "No job named", job_name="nope")
    await fails(c, "get_job_status", "Invalid job name", job_name="../runs")
    await fails(c, "read_job_file", "", job_name="good", extension="/../../../outside.txt")
    await fails(c, "run_simulation", "Invalid name", inp_path=deck("x", "ok"), job_name="a&calc")
    await fails(c, "run_simulation", "not found", inp_path=str(TMP / "none.inp"))
    await fails(c, "get_run", "Invalid run_id", run_id="../x-12345678")
    await fails(c, "validate_simulation_spec", "", spec="not json")
    assert not (await call(c, "validate_simulation_spec", spec={}))["valid"]
    print("OK bad input is an error, and nothing escapes the runs folder")


async def test_cancel_kills_the_solver(c):
    r = await call(c, "run_simulation", inp_path=deck("slowjob", "slow"), wait_s=0)
    assert r["state"] in ("queued", "running") and "get_run" in r["next_step"], r
    await fails(c, "run_simulation", "active run", inp_path=deck("slowjob", "slow"))
    pid = await grandchild("slowjob")
    assert alive(pid)
    r = await call(c, "cancel_run", run_id=r["run_id"], wait_s=30)
    assert r["state"] == "cancelled", r
    assert not alive(pid), "the solver outlived the cancel"
    print("OK cancel stops the whole process tree")


async def test_timeout_kills_the_solver(c):
    r = await call(c, "run_simulation", inp_path=deck("slowtime", "slow"), timeout_s=4, wait_s=40)
    assert r["outcome"] == "not_converged" and "timeout" in r["summary"], r
    pid = await grandchild("slowtime")
    assert not alive(pid), "the solver outlived the timeout"
    print("OK timeout stops the whole process tree")


async def test_run_outlives_its_starter(c):
    """An ordinary parent may exit; a job-object client must be reported as fatal."""
    code = ("from abaqus_mcp import runs; print(runs.submit('simulate', 'outlive', "
            "{'inp_path': %r, 'cpus': 1, 'timeout_s': 100, 'quasi_static': False}))"
            % deck("outlive", "slow"))
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, cwd=str(ROOT), stdout=asyncio.subprocess.PIPE)
    run_id = (await p.communicate())[0].decode().strip()
    pid = await grandchild("outlive")
    assert alive(pid), "the solver died with the process that started it"
    active = await call(c, "list_runs", active_only=True)
    assert run_id in [x["run_id"] for x in active["runs"]]
    assert (await call(c, "cancel_run", run_id=run_id, wait_s=30))["state"] == "cancelled"

    params = StdioServerParameters(command=sys.executable, args=["-m", "abaqus_mcp.server"],
                                   cwd=str(ROOT), env=dict(os.environ))
    async with Client(params) as c2:
        r = await call(c2, "run_simulation", inp_path=deck("tied", "slow"), wait_s=0)
        pid = await grandchild("tied")
    await asyncio.sleep(1)
    assert alive(pid) or not r["survives_client"], "promised to survive, and did not"
    if alive(pid):
        await call(c, "cancel_run", run_id=r["run_id"], wait_s=30)
    print("OK a run outlives its starter; survives_client=%s was true to its word here"
          % r["survives_client"])


async def test_sweep(c):
    r = await call(c, "start_sweep", sweep_name="sw", wait_s=50, designs=[
        {"design_id": "s_good", "inp": deck("s1", "ok"), "params": {"t": 1}},
        {"design_id": "s_bad", "inp": deck("s2", "contaminated"), "params": {"t": 2}}])
    assert r["state"] == "completed" and r["outcome"] == "finished", r
    assert (await call(c, "sweep_status", sweep="sw"))["counts"] == {"valid": 1, "parked": 1}
    assert "s_bad" in await call(c, "list_parked_failures", sweep="sw")
    r = await call(c, "apply_reasoned_fix", sweep="sw", design_id="s_bad", wait_s=50,
                   edits=[{"find": "contaminated", "replace": "ok"}], rationale="test")
    assert r["outcome"] == "valid", r
    assert (await call(c, "sweep_status", sweep="sw"))["counts"] == {"valid": 2}
    print("OK sweep parks the contaminated design, and a reasoned fix resolves it")


async def main():
    async with Client(server) as c:
        names = await test_surface(c)
        await test_outcomes(c)
        await asyncio.gather(test_python_dash_m(names), test_stale_success(c),
                             test_errors_and_names(c), test_sweep(c),
                             test_cancel_kills_the_solver(c),
                             test_timeout_kills_the_solver(c), test_run_outlives_its_starter(c))


if __name__ == "__main__":
    t = time.time()
    asyncio.run(main())
    print("\nAll server tests passed in %.0fs." % (time.time() - t))
