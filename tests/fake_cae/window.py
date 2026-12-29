"""A stand-in for an Abaqus/CAE window that runs the real plug-in files.

Stubs only the Abaqus modules. Reads commands from stdin: start, stop, freeze
(stop the timer, as a dialog would), thaw, quit.
"""
import sys
import threading
import time
import types
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "abaqus_mcp" / "cae_plugin"
timers, handlers, commands, buttons = [], {}, [], {}


def module(name, **names):
    m = sys.modules[name] = types.ModuleType(name)
    m.__dict__.update(names)
    return m


class App:
    def addTimeout(self, ms, target, sel):
        timers.append((time.time() + ms / 1000.0, sel))

    def getAFXMainWindow(self):
        return self

    getPluginToolset = getAFXMainWindow

    def writeToMessageArea(self, text):
        pass

    def registerGuiMenuButton(self, **kw):
        # messageId is the bare ID; Abaqus adds SEL_COMMAND itself.
        buttons[kw["buttonText"]] = ("command", kw["messageId"])


class Viewport:
    displayedObject = None


class Session:
    currentViewportName = "Viewport: 1"
    viewports = {"Viewport: 1": Viewport()}
    odbs = {}

    def printToFile(self, fileName, format, canvasObjects):
        if "." not in fileName:  # as Abaqus does: nothing, and no error
            Path(fileName + ".png").write_bytes(b"\x89PNG\r\n\x1a\nfake")


class Repo(dict):
    def __getattr__(self, name):
        return Repo()


module("abaqusGui", FXObject=type("FXObject", (), {"__init__": lambda self: None}),
       FXMAPFUNC=lambda obj, kind, i, fn: handlers.__setitem__((kind, i), fn),
       SEL_COMMAND="command", SEL_TIMEOUT="timeout",
       getAFXApp=lambda: App(), sendCommand=lambda c: exec(c, {}))
module("abaqus", mdb=types.SimpleNamespace(
    pathName="", jobs={}, models={"Model-1": Repo(parts={})}), session=Session())
module("abaqusConstants", PNG="PNG")
module("caeModules")

sys.path.insert(0, str(PLUGIN))
import abaqus_mcp_live_plugin as plugin  # noqa: E402

sys.path.remove(str(PLUGIN))  # the kernel is a separate process and has to add it itself
threading.Thread(target=lambda: commands.extend(iter(sys.stdin.readline, "")),
                 daemon=True).start()
frozen = False
while True:
    while commands:
        c = commands.pop(0).strip()
        if c == "quit":
            raise SystemExit
        if c in ("freeze", "thaw"):
            frozen = c == "freeze"
        else:
            text = {"start": "Abaqus MCP|Allow AI control", "stop": "Abaqus MCP|Stop AI control"}[c]
            handlers[buttons[text]](plugin.control, None, None, None)
    for t in [t for t in timers if t[0] <= time.time()] if not frozen else []:
        timers.remove(t)
        handlers[("timeout", t[1])](plugin.control, None, None, None)
    time.sleep(0.02)
