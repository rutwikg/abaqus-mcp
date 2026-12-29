"""Live control, using the real plug-in files in a stand-in window. No licence needed."""
import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# A dot in the folder name on purpose: printToFile fails silently on one.
TMP = Path(tempfile.mkdtemp(prefix="abaqus.live_"))
os.environ["ABAQUS_AGENT_LIVE_DIR"] = str(TMP / "live")
os.environ["ABAQUS_AGENT_RUNS_DIR"] = str(TMP / "runs")
os.environ.pop("ABAQUS_AGENT_LIVE_CAE", None)
sys.path.insert(0, str(ROOT))

from mcp import StdioServerParameters  # noqa: E402
from mcp.client import Client  # noqa: E402

from abaqus_mcp import live  # noqa: E402
from abaqus_mcp.server import enable_live_cae, server  # noqa: E402

CAE = {"cae_status", "cae_run_script", "cae_get_result", "cae_screenshot"}


class Window:
    def __init__(self):
        self.p = subprocess.Popen([sys.executable, str(ROOT / "tests/fake_cae/window.py")],
                                  stdin=subprocess.PIPE, text=True)

    def say(self, c):
        self.p.stdin.write(c + "\n")
        self.p.stdin.flush()

    def kill(self):
        self.p.kill()
        self.p.wait()


async def until(check, what):
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out waiting for " + what)


async def call(c, name, **args):
    r = await c.call_tool(name, args)
    assert not r.is_error, "%s failed: %s" % (name, r.content[0].text)
    return r.structured_content


async def fails(c, name, needle, **args):
    r = await c.call_tool(name, args)
    assert r.is_error and needle in r.content[0].text, r


async def script(c, code, **args):
    return await call(c, "cae_run_script", code=code, purpose="test", **args)


async def tools_over_stdio(*argv, **env):
    p = StdioServerParameters(command=sys.executable, args=["-m", "abaqus_mcp.server", *argv],
                              cwd=str(ROOT), env=dict(os.environ, **env))
    async with Client(p) as c:
        return {t.name for t in (await c.list_tools()).tools}


async def test_off_by_default():
    off, on = await asyncio.gather(tools_over_stdio(),
                                   tools_over_stdio(ABAQUS_AGENT_LIVE_CAE="1"))
    assert not CAE & off and on - off == CAE
    print("OK off by default, and four more tools when switched on")


async def test_never_over_http():
    env = dict(os.environ, ABAQUS_AGENT_LIVE_CAE="1", ABAQUS_AGENT_PORT="48917")
    p = subprocess.Popen([sys.executable, "-m", "abaqus_mcp.server", "streamable-http"],
                         cwd=str(ROOT), env=env, stderr=subprocess.PIPE, text=True)
    try:
        line = await asyncio.wait_for(asyncio.to_thread(p.stderr.readline), 30)
        assert "ignored" in line, line
    finally:
        p.kill()
    print("OK not offered over HTTP, which has no authentication")


async def test_needs_the_user(c, w):
    await fails(c, "cae_run_script", "Allow AI control", code="1", purpose="x")
    assert "Allow AI control" in (await call(c, "cae_status"))["advice"]
    w.say("start")
    await until(live.sessions, "the window to connect")
    s = await call(c, "cae_status")
    assert s["windows"][0]["state"] == "ready" and "Model-1" in s["contents"]["models"], s
    print("OK nothing runs until the user allows it in the window")


async def test_scripts(c):
    r = await script(c, "print('h\u00e9llo')\nresult = {'n': 1, 'm': mdb.models.keys()}")
    assert r["state"] == "completed" and "h\u00e9llo" in r["output"], r
    assert r["result"]["n"] == 1 and "Model-1" in r["result"]["m"]
    r = await script(c, "x = 1\nraise ValueError('boom')")
    assert r["state"] == "failed" and "boom" in r["error"] and "line 2" in r["error"]
    assert "no undo" in r["next_step"]
    assert (await script(c, "x"))["state"] == "failed", "variables leaked between scripts"
    assert (await script(c, "def (:"))["state"] == "failed"
    assert (await script(c, "import sys; sys.exit(3)"))["state"] == "failed"
    assert isinstance((await script(c, "result = float('nan')"))["result"], str)
    assert len((await script(c, "print('a' * 99999)"))["output"]) < 40000
    r = await c.call_tool("cae_screenshot", {})
    assert not r.is_error and r.content[1].type == "image", r
    print("OK scripts, errors, sys.exit and pictures")


async def test_long_script(c):
    r = await script(c, "import time; time.sleep(7); result = 'done'", wait_s=5)
    assert r["state"] == "running" and r["request_id"], r
    assert live.sessions()[0]["state"] == "busy"
    r = await call(c, "cae_get_result", request_id=r["request_id"], wait_s=20)
    assert r["state"] == "completed" and r["result"] == "done"
    await fails(c, "cae_get_result", "Invalid request_id", request_id="../../x")
    print("OK a long script can be followed")


async def test_no_late_surprises(c, w):
    flag = TMP / "ran"
    code = "open(%r, 'w').close()" % str(flag)
    w.say("freeze")
    await asyncio.sleep(0.3)
    await fails(c, "cae_run_script", "has not run", code=code, purpose="x", wait_s=5)
    # Even if the server died and could not take it back.
    live.send("script", None, 0.5, code=code, purpose="x")
    await asyncio.sleep(1)
    w.say("thaw")
    await asyncio.sleep(1)
    assert not flag.exists(), "a request ran after its caller gave up"
    print("OK a request nobody is waiting for never runs")


async def test_two_windows_stop_and_close(c, w):
    w2 = Window()
    try:
        w2.say("start")
        await until(lambda: len(live.sessions()) == 2, "the second window")
        await fails(c, "cae_run_script", "which session", code="1", purpose="x")
        name = live.sessions()[0]["session"]
        assert (await script(c, "result = 5", session=name))["result"] == 5
        rid = live.send("script", name, 30, code="import time; time.sleep(30)", purpose="x")
        await until(lambda: live.sessions()[0]["state"] == "busy", "it to start")
        w2.kill()
        await fails(c, "cae_get_result", "closed before answering", request_id=rid, wait_s=5)
    finally:
        w2.kill()
    w.say("stop")
    await until(lambda: not live.sessions(), "the window to stop")
    await fails(c, "cae_run_script", "Allow AI control", code="1", purpose="x")
    print("OK two windows, a crash, and Stop AI control")


async def test_install():
    r = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "abaqus_mcp.server", "install-cae-plugin",
                         str(TMP / "plugins")], cwd=str(ROOT), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    got = {p.name for p in (TMP / "plugins" / "abaqus_mcp_live").iterdir()}
    assert got == set(live.PLUGIN_FILES), got
    print("OK install-cae-plugin")


async def test_window(c):
    w = Window()
    try:
        await test_needs_the_user(c, w)
        await test_scripts(c)
        await test_long_script(c)
        await test_no_late_surprises(c, w)
        await test_two_windows_stop_and_close(c, w)
    finally:
        w.kill()


async def main():
    enable_live_cae()
    async with Client(server) as c:
        await asyncio.gather(test_off_by_default(), test_never_over_http(), test_install(),
                             test_window(c))


if __name__ == "__main__":
    t = time.time()
    asyncio.run(main())
    print("\nAll live control tests passed in %.0fs." % (time.time() - t))
