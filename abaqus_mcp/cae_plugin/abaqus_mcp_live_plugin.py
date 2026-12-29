# -*- coding: utf-8 -*-
# Runs in the Abaqus/CAE GUI process (Python 2.7, or 3.10 from Abaqus 2024).
#
# Lets an MCP client work in this window, but only after the user chooses
# Plug-ins > Abaqus MCP > Allow AI control. It is off again in every new session.
#
# A GUI timer looks for request files and passes each one to the kernel with
# sendCommand. There is no background thread, because the Abaqus kernel is not
# safe to call from one, and no network port: only files in the user's profile.
import json
import os
import sys
import time
import traceback
import uuid

from abaqusGui import (FXMAPFUNC, FXObject, SEL_COMMAND, SEL_TIMEOUT, getAFXApp,
                       sendCommand)

PROTOCOL = 1
POLL_MS = 300
HERE = os.path.dirname(os.path.abspath(__file__))


def live_root():
    override = os.environ.get("ABAQUS_AGENT_LIVE_DIR")
    if override:
        return override
    # Not expanduser: Python 2 prefers HOME on Windows and Python 3 does not.
    home = os.environ.get("USERPROFILE") if os.name == "nt" else None
    return os.path.join(home or os.path.expanduser("~"), ".abaqus-mcp", "live")


def write_json(path, data):
    with open(path + ".part", "w") as f:
        f.write(json.dumps(data))
    os.rename(path + ".part", path)


def say(text):
    try:
        getAFXApp().getAFXMainWindow().writeToMessageArea("[abaqus-mcp] " + text)
    except Exception:
        pass


class LiveControl(FXObject):
    ID_START, ID_STOP, ID_POLL = 1, 2, 3

    def __init__(self):
        FXObject.__init__(self)
        FXMAPFUNC(self, SEL_COMMAND, self.ID_START, LiveControl.on_start)
        FXMAPFUNC(self, SEL_COMMAND, self.ID_STOP, LiveControl.on_stop)
        FXMAPFUNC(self, SEL_TIMEOUT, self.ID_POLL, LiveControl.on_poll)
        self.folder = None
        self.timer_set = False

    def on_start(self, sender, sel, ptr):
        if self.folder:
            say("AI control is already on.")
            return 1
        root = live_root()
        if not os.path.isdir(root):
            os.makedirs(root, 0o700)
        name = "%d-%s" % (os.getpid(), uuid.uuid4().hex[:8])
        folder = os.path.join(root, name)
        os.mkdir(folder, 0o700)
        write_json(os.path.join(folder, "session.json"), {
            "protocol": PROTOCOL, "pid": os.getpid(), "started": time.time(),
            "python": sys.version.split()[0]})
        sendCommand("__import__('sys').path.append(%r)" % HERE)
        self.folder = folder
        self.beat()
        self.arm()
        say("AI control is ON for this window. Your MCP client can now run scripts here. "
            "Abaqus has no undo, so save first. Scripts are kept in " + folder)
        return 1

    def on_stop(self, sender, sel, ptr):
        if self.folder:
            try:
                os.remove(os.path.join(self.folder, "heartbeat"))
            except OSError:
                pass
            self.folder = None
            say("AI control is OFF.")
        else:
            say("AI control is already off.")
        return 1

    def arm(self):
        if not self.timer_set:
            self.timer_set = True
            getAFXApp().addTimeout(POLL_MS, self, self.ID_POLL)

    def beat(self):
        with open(os.path.join(self.folder, "heartbeat"), "w") as f:
            f.write(str(time.time()))

    def on_poll(self, sender, sel, ptr):
        # Set again only when this returns, so a long script cannot nest another.
        self.timer_set = False
        if self.folder:
            try:
                self.beat()
                self.serve_one()
            except Exception:
                sys.stderr.write(traceback.format_exc())
            if self.folder:
                self.arm()
        return 1

    def serve_one(self):
        waiting = [n for n in os.listdir(self.folder) if n.endswith(".req.json")]
        if not waiting:
            return
        waiting = [os.path.join(self.folder, n) for n in waiting]
        req = min(waiting, key=os.path.getmtime)
        base = req[:-len(".req.json")]
        try:
            # Claiming by rename: the server deletes requests it gave up on, and
            # only one of the two can win.
            os.rename(req, base + ".run.json")
        except OSError:
            return
        try:
            with open(base + ".run.json") as f:
                expired = time.time() > json.load(f)["expires"]
            if expired:
                raise RuntimeError("This request expired before the window was free. "
                                   "It was not run.")
            sendCommand("__import__('abaqus_mcp_live_kernel').run(%r)" % base)
        except Exception as exc:
            if not os.path.exists(base + ".out.json"):
                write_json(base + ".out.json", {
                    "ok": False, "output": "", "error": "%s: %s" % (type(exc).__name__, exc)})


control = LiveControl()
_toolset = getAFXApp().getAFXMainWindow().getPluginToolset()
for _text, _id, _help in (
        ("Allow AI control", LiveControl.ID_START, "Let an MCP client run scripts in this window"),
        ("Stop AI control", LiveControl.ID_STOP, "Stop accepting scripts from MCP clients")):
    _toolset.registerGuiMenuButton(
        buttonText="Abaqus MCP|" + _text, object=control,
        messageId=_id, author="abaqus-mcp", description=_help,
        helpUrl="https://github.com/rutwikg/abaqus-mcp")
