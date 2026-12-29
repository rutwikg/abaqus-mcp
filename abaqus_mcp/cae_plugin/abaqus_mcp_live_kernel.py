# -*- coding: utf-8 -*-
# Runs in the Abaqus/CAE kernel process, called by abaqus_mcp_live_plugin.
# Python 2.7, or 3.10 from Abaqus 2024, so keep to syntax both accept.
import json
import os
import sys
import time
import traceback

MAX_OUTPUT = 30000
MAX_RESULT = 50000
HEADER = ("from abaqus import *\nfrom abaqusConstants import *\n"
          "from caeModules import *\n")


def text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


class Tee(object):
    """Keep a copy of what a script prints; the user still sees it."""

    def __init__(self, stream):
        self.stream = stream
        self.parts = []

    def write(self, s):
        self.parts.append(text(s))
        try:
            self.stream.write(s)
        except Exception:
            pass

    def flush(self):
        pass

    def getvalue(self):
        out = u"".join(self.parts)
        if len(out) > MAX_OUTPUT:
            out = u"... (start cut)\n" + out[-MAX_OUTPUT:]
        return out


def plain(value):
    """``value`` if JSON can hold it, otherwise its repr."""
    try:
        s = json.dumps(value, default=repr, allow_nan=False)
        if len(s) <= MAX_RESULT:
            return json.loads(s)
    except Exception:
        pass
    return text(repr(value))[:MAX_RESULT]


def run_script(req, base):
    code = req["code"]
    if sys.version_info[0] == 2:
        # A BOM makes Python 2 read UTF-8 without shifting the line numbers.
        code = b"\xef\xbb\xbf" + code.encode("utf-8")
    ns = {"__name__": "__main__"}
    exec(HEADER, ns)
    exec(compile(code, "<mcp script>", "exec", 0, True), ns)
    return plain(ns.get("result"))


def names(repo, limit=40):
    keys = [text(k) for k in repo.keys()]
    if len(keys) > limit:
        return keys[:limit] + ["... %d in all" % len(keys)]
    return keys


def run_status(req, base):
    from abaqus import mdb, session
    models = {}
    for name in list(mdb.models.keys())[:20]:
        m = mdb.models[name]
        a = m.rootAssembly
        models[text(name)] = {
            "parts": dict((text(k), {"nodes": len(p.nodes), "elements": len(p.elements)})
                          for k, p in list(m.parts.items())[:40]),
            "instances": names(a.instances), "materials": names(m.materials),
            "sections": names(m.sections), "steps": names(m.steps),
            "loads": names(m.loads), "boundary_conditions": names(m.boundaryConditions),
            "interactions": names(m.interactions)}
    vp = session.viewports[session.currentViewportName]
    shown = vp.displayedObject
    return plain({
        "cae_file": text(mdb.pathName) or None, "work_dir": os.getcwd(),
        "models": models,
        "jobs": dict((text(k), str(j.status)) for k, j in mdb.jobs.items()),
        "open_odbs": names(session.odbs),
        "viewport_shows": text(getattr(shown, "name", None)) if shown else None})


def run_screenshot(req, base):
    from abaqus import session
    from abaqusConstants import PNG
    vp = session.viewports[session.currentViewportName]
    # printToFile writes nothing, without an error, when the name has a dot in it,
    # and the user's own folder names may. So write a bare name from inside.
    folder, name = os.path.split(base)
    old = os.getcwd()
    os.chdir(folder)
    try:
        session.printToFile(fileName=name, format=PNG, canvasObjects=(vp,))
    finally:
        os.chdir(old)
    if not os.path.isfile(base + ".png"):
        raise RuntimeError("Abaqus did not write the picture.")
    return {"png": name + ".png"}


KINDS = {"script": run_script, "status": run_status, "screenshot": run_screenshot}


def run(base):
    with open(base + ".run.json") as f:
        req = json.load(f)
    start = time.time()
    out = {"ok": False}
    old = sys.stdout
    tee = sys.stdout = Tee(old)
    try:
        if req["kind"] == "script":
            line = u"[abaqus-mcp] %s\n" % req.get("purpose", "")
            old.write(line.encode("ascii", "replace") if sys.version_info[0] == 2 else line)
        out["result"] = KINDS[req["kind"]](req, base)
        out["ok"] = True
    except BaseException:  # sys.exit() in a script must not close the window
        out["error"] = text(traceback.format_exc())
    finally:
        sys.stdout = old
    out["output"] = tee.getvalue()
    out["elapsed_s"] = round(time.time() - start, 2)
    with open(base + ".part", "w") as f:
        f.write(json.dumps(out))
    os.rename(base + ".part", base + ".out.json")
