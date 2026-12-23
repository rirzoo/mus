"""Offline checks over a real socket: every request in the contract, watching, stopping, and lost clients."""
import json
import time

from helpers import (ASK, HOME, RECEIPT, approval, call, context, dial, eventually, forgotten, graph, kinds, model, models, moved, notes, one,
                     serve, shown, state, undone)


def test_ask_and_chats():
    m = model("Hi there.", "<run>: move</run><done>Moved it.</done>")
    RECEIPT[": move"] = moved()
    ev = call({**ASK, "prompt": "hello mouse"})
    chat = ev[0]["id"]
    assert ev[0] == {"t": "chat", "id": chat, "title": "hello mouse"} and shown(ev) == "Hi there." and ev[-1] == {"t": "done"}
    ev = call({"prompt": "move it", "chat": chat, "interactive": True})  # no op means ask
    assert kinds(ev) == ["run", "receipt", "done"] and "hello mouse" in m.heard() and "Hi there." in m.heard()
    v = one({"op": "chat", "chat": chat})["v"]
    assert v["id"] == chat and v["title"] == "hello mouse" and v["state"] == "done"
    assert [x["text"] for x in v["messages"]] == ["hello mouse", "Hi there.", "move it", "Moved it."]
    assert [e["t"] for e in v["messages"][3]["events"]] == ["run", "receipt"] and v["messages"][1]["events"] == []
    # newest first, and search looks at titles, prompts and answers
    model("Bananas.")
    other = call({**ASK, "prompt": "50% fruit"})[0]["id"]
    got = one({"op": "chats"})["v"]
    assert [c["id"] for c in got[:2]] == [other, chat] and set(got[0]) == {"id", "title", "updated", "state"}
    for q, want in (("MOVED it", chat), ("bananas", other), ("50%", other), ("hello", chat)):
        assert [c["id"] for c in one({"op": "chats", "q": q})["v"]] == [want], q
    assert len(one({"op": "chats", "limit": 1})["v"]) == 1 and one({"op": "chats", "q": "%"})["v"][0]["id"] == other
    # deleted means gone, with its journal
    assert one({"op": "delete", "chat": other}) == {"t": "ok"} and forgotten == [other]
    assert one({"op": "chat", "chat": other})["why"] == "stale"
    assert call({**ASK, "prompt": "x", "chat": other})[-1]["why"] == "stale"


def test_undo():
    model("<run>: move</run><done>Moved it.</done>", "ok")
    ev = call({**ASK, "prompt": "move"})
    run = next(e["run"] for e in ev if e["t"] == "receipt")
    assert graph.find_run()[0] == run
    assert one({"op": "undo", "run": run}) == {"t": "undone", "run": run, "ok": True, "v": "Moved a.jpg back to /h/a.jpg"}
    assert undone == [run]
    # it can't be the "latest to undo" any more, and the model hears about it
    assert (graph.find_run() or [None])[0] != run
    m = model("ok")
    call({**ASK, "prompt": "next", "chat": ev[0]["id"]})
    assert "The user undid this script" in m.heard()
    for bad in ("nope", None, {}, True):
        assert one({"op": "undo", "run": bad})["why"] == "stale"


def test_small_ops():
    assert one({"op": "skills"})["v"][0]["name"] == "homer"
    assert one({"op": "save_note", "line": "a b"}) == {"t": "ok"} and notes == ["a b"]
    for problem in (ValueError("nothing to save"), OSError("disk full")):
        def fail(line):
            raise problem
        context.save_note, keep = fail, context.save_note
        got = one({"op": "save_note", "line": "a"})
        context.save_note = keep
        assert got["t"] == "error" and str(problem) in got["v"]
    tried = []
    models.test = lambda provider, name: tried.append((provider, name))
    assert one({"op": "test_key", "provider": "openai", "model": "m"}) == {"t": "ok"} and tried == [("openai", "m")]

    def refuse(provider, name):
        raise models.ModelError("key", "refused")
    models.test = refuse
    assert one({"op": "test_key", "provider": "openai", "model": "m"}) == {"t": "error", "why": "key", "v": "refused"}
    assert call({"warm": True}) == []


def test_bad_input():
    for raw in (b"\n", b"not json\n", b"[1]\n", b"null\n", b"\xff\xfe\n", b"[" * 100000 + b"\n", b'{"op":"nope"}\n', b'{"op":["ask"]}\n',
                b'{"op":"ask"}\n', b'{"op":"ask","prompt":"  "}\n', b'{"op":"ask","prompt":"x","chat":7}\n', b'{"op":"watch"}\n',
                b'{"op":"answer","chat":"x","approval":null}\n', b'{"op":"chats","limit":"many"}\n', b'{"op":"chats","q":{"a":1}}\n',
                b'{"op":"save_note","line":""}\n', b'{"op":"test_key","provider":1}\n', b"x" * (2 << 20)):
        try:
            got = call(raw)
        except BrokenPipeError:  # it stopped reading the endless line
            continue
        assert got[-1]["t"] == "error", raw[:40]
    assert one({"op": "status"})["t"] == "status"


def test_answer():
    mark = HOME / "answered"
    model(f"<run>: sudo; echo x >> {mark}</run><done>ok</done>")
    chat, ok = approval("a")
    assert state(chat) == "approval" and one({"op": "status"})["active"] == {"chat": chat, "title": "a", "state": "approval"}
    # wrong chat, wrong id, not text: nothing happens
    model("Hi.")
    other = call({**ASK, "prompt": "other"})[0]["id"]
    for c, a in ((chat, "0" * 32), (other, ok), ("nope", ok), (chat, ok[:-1])):
        assert one({"op": "answer", "chat": c, "approval": a, "approve": True})["why"] == "stale"
    # a new prompt can't slip past it
    assert call({**ASK, "prompt": "b", "chat": chat})[-1]["why"] == "stale"
    # the question is still there for whoever looks, and the answer works once
    assert call({"op": "watch", "chat": chat}, until="approve")[-1]["approval"] == ok
    s = dial({"op": "watch", "chat": chat})
    assert one({"op": "answer", "chat": chat, "approval": ok, "approve": True}) == {"t": "ok"}
    assert one({"op": "answer", "chat": chat, "approval": ok, "approve": True})["why"] == "stale"
    with s, s.makefile() as r:
        assert json.loads(list(r)[-1]) == {"t": "done", "v": "ok"}
    assert mark.read_text() == "x\n" and state(chat) == "done"
    # a finished turn replays without the old question
    assert kinds(call({"op": "watch", "chat": chat})) == ["run", "receipt", "done"]


def test_double_answer_race():
    import threading
    mark = HOME / "raced"
    model(f"<run>: sudo; echo x >> {mark}</run><done>ok</done>")
    chat, ok = approval()
    got = []
    ts = [threading.Thread(target=lambda: got.append(one({"op": "answer", "chat": chat, "approval": ok, "approve": True})["t"]))
          for _ in range(8)]
    [t.start() for t in ts], [t.join() for t in ts]
    eventually(lambda: state(chat) == "done")
    assert sorted(got) == ["error"] * 7 + ["ok"] and mark.read_text() == "x\n"


def test_client_gone():
    mark = HOME / "gone"
    model(f"<run>sleep 0.5; echo x > {mark}</run><done>Finished alone.</done>")
    chat = call({**ASK, "prompt": "slow"}, until="run")[0]["id"]  # and hang up
    assert one({"op": "status"})["active"]["chat"] == chat
    eventually(lambda: state(chat) == "done")
    assert mark.exists() and one({"op": "status"}) == {"t": "status", "active": None, "last": {"chat": chat, "title": "slow"}}
    one({"op": "chat", "chat": chat})
    eventually(lambda: (one({"op": "status"})["last"] or {}).get("chat") != chat)
    # a client that never reads doesn't hold the run up either
    model(lambda msgs: ["y" * 5000] * 60)
    s = dial({**ASK, "prompt": "stalled"})
    chat = eventually(lambda: next((c["id"] for c in one({"op": "chats"})["v"] if c["title"] == "stalled"), None))
    eventually(lambda: state(chat) == "done")
    s.close()


def test_watch():
    go = HOME / "go"
    model(f"<plan>1. a\n2. b</plan><run>until [ -f {go} ]; do sleep 0.02; done</run><done>a</done>", "All good.")
    chat = call({**ASK, "prompt": "w"}, until="run")[0]["id"]
    assert call({**ASK, "prompt": "me too", "chat": chat})[-1]["why"] == "stale"  # one turn at a time
    a, b = dial({"op": "watch", "chat": chat}), dial({"op": "watch", "chat": chat})
    time.sleep(0.3)
    go.touch()
    for s in (a, b):
        with s, s.makefile() as r:
            ev = [json.loads(x) for x in r]
        assert ev[0]["t"] == "chat" and kinds(ev) == ["plan", "step", "run", "receipt", "step", "done"] and shown(ev) == "All good."
        assert any(e["t"] == "progress" for e in ev)
    # after the end the same events come back, and an unfinished turn never shows as a stored answer
    assert kinds(call({"op": "watch", "chat": chat})) == ["plan", "step", "run", "receipt", "step", "done"]


def test_stop():
    # in the middle of a script: its process group ends, the receipt still comes, and no success is claimed
    model("<run>touch_and_hang stopme</run><done>All done!</done>")
    s = dial({**ASK, "prompt": "s"})
    chat = eventually(lambda: (one({"op": "status"})["active"] or {}).get("chat"))
    eventually((HOME / "stopme").exists)
    t = time.time()
    assert one({"op": "stop", "chat": chat}) == {"t": "ok"}
    with s, s.makefile() as r:
        ev = [json.loads(x) for x in r]
    assert time.time() - t < 3 and kinds(ev) == ["run", "receipt", "stopped"] and "All done" not in str(ev)
    v = one({"op": "chat", "chat": chat})["v"]
    assert v["state"] == "stopped" and v["messages"][-1]["text"] == "(stopped)"
    # while the model keeps us waiting for its first word, and the chat can go on at once
    model(lambda msgs: time.sleep(3) or "late words")
    s = dial({**ASK, "prompt": "slow model", "chat": chat})
    eventually(lambda: state(chat) == "running")
    t = time.time()
    one({"op": "stop", "chat": chat})
    with s, s.makefile() as r:
        ev = [json.loads(x) for x in r]
    assert time.time() - t < 1 and ev[-1] == {"t": "stopped"}
    m = model("Here.")
    ev = call({**ASK, "prompt": "still there?", "chat": chat})
    assert shown(ev) == "Here." and "The user stopped you" in m.heard()
    # while it waits for approval: the script never runs and the approval is dead
    model("<run>: sudo; touch never</run><done>ok</done>")
    chat, ok = approval()
    one({"op": "stop", "chat": chat})
    assert one({"op": "answer", "chat": chat, "approval": ok, "approve": True})["why"] == "stale"
    assert state(chat) == "stopped" and not (HOME / "never").exists()
    # deleting a busy chat stops it first
    model("<run>touch_and_hang x</run>")
    chat = call({**ASK, "prompt": "d"}, until="run")[0]["id"]
    assert one({"op": "delete", "chat": chat}) == {"t": "ok"} and state(chat) is None


def test_two_chats():
    go = HOME / "go2"
    model(lambda msgs: f"<run>until [ -f {go} ]; do sleep 0.02; done</run><done>first</done>" if "one" in msgs[-1]["text"]
          else f"<run>touch {go}</run><done>second</done>")
    a = dial({**ASK, "prompt": "one"})
    eventually(lambda: one({"op": "status"})["active"])
    assert call({**ASK, "prompt": "two"})[-1] == {"t": "done", "v": "second"}  # the first can only end after this ran
    with a, a.makefile() as r:
        assert json.loads(list(r)[-1]) == {"t": "done", "v": "first"}


if __name__ == "__main__":
    serve()
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
