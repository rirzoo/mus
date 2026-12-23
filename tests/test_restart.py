"""Offline checks that a crash or restart never repeats a script and never loses a question."""
import json
import subprocess
import sys
import time

from helpers import ASK, HOME, agent, approval, call, daemon, dial, eventually, kinds, memory, one


def test_restart():
    """Separate daemons on one home: killed in the middle of a script, killed at an approval, and told to end."""
    mark = HOME / "hung"
    p = daemon("<run>touch_and_hang hung</run><done>All done!</done>")
    chat = call({**ASK, "prompt": "crash"}, until="run")[0]["id"]
    eventually(mark.exists)
    p.kill(), p.wait()
    p = daemon("<run>: sudo; echo x >> after</run><done>ok</done>")
    try:
        ev = call({"op": "watch", "chat": chat})
        assert kinds(ev) == ["run", "receipt", "error"] and ev[-1]["why"] == "crash" and "All done" not in str(ev)
        got = ev[-2]
        assert got["items"] and "interrupted" in got["problems"][-1] and got["undoable"]
        assert one({"op": "status"}) == {"t": "status", "active": None, "last": None}  # watching it counts as seen
        time.sleep(0.3)
        assert mark.read_text() == "x\n"  # it never ran again
        chat, ok = approval("wait")
        p.kill(), p.wait()

        p = daemon("unused")
        assert one({"op": "status"})["active"] == {"chat": chat, "title": "wait", "state": "approval"}
        s = dial({"op": "watch", "chat": chat})
        assert one({"op": "answer", "chat": chat, "approval": "0" * 32, "approve": True})["why"] == "stale"
        assert not (HOME / "after").exists()
        assert one({"op": "answer", "chat": chat, "approval": ok, "approve": True}) == {"t": "ok"}
        with s, s.makefile() as r:
            ev = [json.loads(x) for x in r]
        assert kinds(ev) == ["approve", "run", "receipt", "done"] and (HOME / "after").read_text() == "x\n"
        assert one({"op": "answer", "chat": chat, "approval": ok, "approve": True})["why"] == "stale"
    finally:
        p.kill(), p.wait()
    # a normal restart ends the script and says so
    p = daemon("<run>touch_and_hang term</run><done>All done!</done>")
    s = dial({**ASK, "prompt": "term"})
    eventually((HOME / "term").exists)
    p.terminate()
    assert p.wait(8) == 0
    with s, s.makefile() as r:
        ev = [json.loads(x) for x in r]
    assert kinds(ev)[:3] == ["run", "receipt", "error"] and "restarted" in ev[-1]["v"], ev


def test_remembered_first():
    """A remembered answer works before LangGraph is loaded, and never loads it."""
    memory.store("window screenshot shortcut", "`Alt+Print`")
    code = ("import sys; sys.path.insert(0, 'tests'); from helpers import agent\n"
            "ev = [e for e in agent.handle({'prompt': 'window screenshot shortcut'}) if e]\n"
            "assert ev[-1] == {'t': 'done', 'v': '`Alt+Print`', 'cached': True}, ev\n"
            "assert not [m for m in sys.modules if m.startswith(('langgraph', 'langchain', 'google', 'openai', 'anthropic'))]")
    subprocess.run([sys.executable, "-W", "ignore", "-c", code], check=True, cwd=agent.__file__.rsplit("/", 2)[0])


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
