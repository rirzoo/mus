"""Scripted stand-ins for the model, the runner, the journal and the skills, in a scratch home. Nothing here is real.

Run as a program it is a whole daemon with those stand-ins, for tests that kill and restart one."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

if "MUS_TEST_HOME" not in os.environ:
    os.environ["MUS_TEST_HOME"] = tempfile.mkdtemp(prefix="mus-test-")
HOME = Path(os.environ["MUS_TEST_HOME"])
os.environ.update(HOME=str(HOME), XDG_RUNTIME_DIR=str(HOME), XDG_CONFIG_HOME=str(HOME / ".config"),
                  XDG_DATA_HOME=str(HOME / ".local/share"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mus import agent, cli, config, context, graph, journal, memory, models, quota, runner, skills  # noqa: E402

assert str(graph.DB).startswith(str(HOME)) and str(memory.DB).startswith(str(HOME)) and str(cli.SOCK).startswith(str(HOME))
agent.PULSE = 0.2
RUNS = HOME / "runs"  # one file per journal run id: the script, or a scripted receipt
RUNS.mkdir(exist_ok=True)


# --- journal, runner, skills, settings ---

RECEIPT = {}  # script -> receipt, for scripts whose changes a test cares about
NOTHING = {"items": [], "undoable": False, "problems": []}


def moved(src="/h/a.jpg", dst="/h/pics/a.jpg", problems=()):
    return {"items": [{"op": "move", "text": f"Moved a.jpg to {dst}", "src": src, "dst": dst, "undoable": True}],
            "undoable": True, "problems": list(problems)}


def _begin(chat):
    run = f"r{time.time_ns()}"
    (RUNS / run).write_text("")
    return run


def _receipt(run):
    script = (RUNS / run).read_text()
    if "touch_and_hang" in script:  # what a journal would know about a script that was cut short
        return moved()
    return RECEIPT.get(script, NOTHING)


def _run(script, run_id, approved=False, on_line=None, stop=None, timeout=600):
    (RUNS / run_id).write_text(script)
    with tempfile.TemporaryFile("w+") as f:
        p = subprocess.Popen(["bash", "-c", "touch_and_hang() { echo x >> \"$1\"; sleep 30; }\n" + script], cwd=HOME, stdout=f,
                             stderr=subprocess.STDOUT, start_new_session=True)
        on_line("working")
        while p.poll() is None:
            if stop.is_set():
                os.killpg(p.pid, 9)
                p.wait()
                return 130, "stopped"
            time.sleep(0.01)
        f.seek(0)
        return p.returncode, f.read()


undone, forgotten, notes = [], [], []
journal.begin, journal.receipt = _begin, _receipt
journal.undo = lambda run: undone.append(run) or (True, "Moved a.jpg back to /h/a.jpg")
journal.forget = forgotten.append
runner.risks = lambda script, gates=(): (["needs root"] if "sudo" in script else []) + [
    why for rx, why in gates if re.search(rx, script)]
runner.run = _run
skills.every = lambda: [{"name": "homer", "description": "mail", "enabled": True, "available": True, "source": "bundled"}]
skills.listing = lambda: "- homer: mail"
skills.load = lambda name: "Use `homer send`." if name == "homer" else None
skills.gates = lambda: [(r"homer send", "sends mail")]
skills.mail_preview = lambda script: {"to": "a@b.c"} if "homer send" in script else None
config.load = lambda: {"fast": "gemini:quick", "strong": "anthropic:clever", "providers": {}, "skills_off": []}
context.get = lambda: "(snapshot)"
context.clean_note = lambda line: " ".join(line.split())[:300]
context.save_note = notes.append
context.migrate = lambda: None


# --- the model ---

class Model:
    """Each reply is a list of text pieces, one string, an exception, or a function of the messages that returns one."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def stream(self, tier, system, messages, emit):
        self.calls.append((tier, system, [dict(m) for m in messages]))
        reply = self.replies.pop(0) if len(self.replies) != 1 or not callable(self.replies[0]) else self.replies[0]
        reply = reply(messages) if callable(reply) else reply
        if isinstance(reply, Exception):
            raise reply
        emit({"t": "wait", "why": "work"})
        yield from [reply] if isinstance(reply, str) else reply

    @property
    def tiers(self):
        return [c[0] for c in self.calls]

    def heard(self, n=-1):
        """Everything the model was sent in one call, as one text."""
        return "\n".join(m["text"] for m in self.calls[n][2])


def model(*replies):
    m = Model(*replies)
    models.stream = m.stream
    models.warm = lambda: None
    return m


def ask(prompt="q", chat=None, answers=(), fresh=True, interactive=True):
    """Run one prompt in this process to its end. answers: yes or no for each approval, in order."""
    answers, events = list(answers), []
    for ev in agent.handle({"prompt": prompt, "chat": chat, "fresh": fresh, "interactive": interactive}):
        if ev is None:
            continue
        events.append(ev)
        if ev["t"] == "approve":
            assert list(agent.handle({"op": "answer", "chat": events[0]["id"], "approval": ev["approval"],
                                      "approve": answers.pop(0)})) == [{"t": "ok"}]
    return events


def kinds(events, skip=("chat", "wait", "progress", "text")):
    return [e["t"] for e in events if e["t"] not in skip]


def shown(events):
    return "".join(e["v"] for e in events if e["t"] == "text")


def waits(events):
    return [e["why"] for e in events if e["t"] == "wait" and e["why"] != "work"]


# --- the socket ---

def dial(raw):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(10)
    s.connect(str(cli.SOCK))
    s.sendall(raw if isinstance(raw, bytes) else json.dumps(raw).encode() + b"\n")
    return s


def call(raw, until=None):
    """Send one request; its events up to the first of kind `until`, or to the end."""
    out = []
    with dial(raw) as s, s.makefile("rb") as r:
        for line in r:
            out.append(json.loads(line))
            if out[-1]["t"] == until:
                break
    return out


ASK = {"op": "ask", "chat": None, "fresh": True, "interactive": True}


def one(req):
    got = call(req)
    assert len(got) == 1, got
    return got[0]


def approval(prompt="q", **kw):
    """Ask and leave at the approval, like a popup that was closed."""
    ev = call({**ASK, "prompt": prompt, **kw}, until="approve")
    return ev[0]["id"], ev[-1]["approval"]


def state(chat):
    return next((c["state"] for c in one({"op": "chats"})["v"] if c["id"] == chat), None)


def eventually(check, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if got := check():
            return got
        time.sleep(0.02)
    raise AssertionError("it never happened")


def _up():
    try:
        return call({"op": "status"})
    except OSError:
        return None


def daemon(*replies):
    """Start this file as a daemon in its own process, with these replies (strings only), and wait until it listens."""
    cli.SOCK.unlink(missing_ok=True)
    p = subprocess.Popen([sys.executable, "-W", "ignore", __file__, json.dumps(replies)], stderr=subprocess.PIPE, text=True)
    eventually(_up)
    return p


def serve():
    """The same daemon on a thread of this process."""
    import signal
    signal.signal, keep = lambda *a: None, signal.signal  # only the main thread may set one
    threading.Thread(target=cli.cmd_serve, args=(None,), daemon=True).start()
    eventually(_up)
    signal.signal = keep


if __name__ == "__main__":
    model(*json.loads(sys.argv[1]))
    cli.cmd_serve(None)
