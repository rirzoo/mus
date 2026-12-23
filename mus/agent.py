"""The turns this process is working on, and every request the socket (or the CLI without a daemon) can make of them."""
import sys
import threading
import time
import traceback

from . import context, graph, journal, memory, models, skills

MAX_PROMPT = 20000
PULSE = 5  # seconds between the None events that let a server notice its client has gone


class Refused(Exception):
    """A request that can't be done; why is from the contract's error list."""

    def __init__(self, why, text):
        super().__init__(text)
        self.why = why


_turns = {}  # chat id -> its unfinished Turn
_lock = threading.RLock()  # starting, answering, pausing and stopping happen one at a time


class Turn:
    """One prompt being worked on. It belongs to this process: any number of clients can watch, none can hold it up."""

    def __init__(self, chat, title, n, prompt, events=(), pending=None, first=False, interactive=True):
        self.chat, self.title, self.id, self.prompt = chat, title, n, prompt
        self.first, self.interactive = first, interactive
        self.events = [{"t": "chat", "id": chat, "title": title}, *events]
        self.pending = pending  # approval id now waiting for an answer
        self.progress = (0, None)  # only the newest line matters, so slow watchers skip the rest
        self.before = None  # earlier turns, read once by the graph
        self.stop, self.halt, self.over = threading.Event(), None, False
        self.cond = threading.Condition()

    def emit(self, ev):
        if ev["t"] not in ("text", "wait", "progress"):
            graph.save_events(self.id, [*self.events, ev])  # first to disk, then to the screen
        with self.cond:
            if self.over:  # a provider that woke up after the stop
                return
            if ev["t"] == "progress":
                self.progress = (self.progress[0] + 1, ev)
            else:
                self.progress = (self.progress[0], None)
                self.events.append(ev)
            self.cond.notify_all()

    def gap(self):
        """What to put before the next reply's text so it doesn't run into the last one."""
        said = "".join(e["v"] for e in self.events if e["t"] == "text")
        return "\n" if said and not said.endswith("\n") else ""

    def started(self, run):
        return any(e["t"] == "run" and e["run"] == run for e in self.events)

    def finish(self, ev):
        try:
            graph.close_turn(self.chat, self.id, [*self.events, ev])
        finally:  # even with a full disk, whoever is watching must hear the end
            with _lock:
                _turns.pop(self.chat, None)
            with self.cond:
                self.events.append(ev)
                self.over = True
                self.cond.notify_all()

    def watch(self):
        """Every event so far, then live ones until the end. None now and then, while nothing happens."""
        i = beat = 0
        while True:
            with self.cond:
                self.cond.wait_for(lambda: len(self.events) > i or self.over or
                                   self.progress[1] and self.progress[0] > beat, PULSE)
                new, over = self.events[i:], self.over
                i += len(new)
                if self.progress[1] and self.progress[0] > beat:
                    beat = self.progress[0]
                    new = [*new, self.progress[1]]
            for ev in new:
                if ev["t"] != "approve" or ev["approval"] == self.pending:  # an answered question isn't asked again
                    yield ev
            if over:
                return graph.seen(self.chat)  # reached only when the last event was really delivered
            if not new:
                yield None


def _work(turn, answer=None):
    """Run a turn on its own thread until it ends or waits for an approval."""
    try:
        ev = graph.advance(turn, answer)
        if ev["t"] == "approve":
            with _lock:
                if not turn.stop.is_set():
                    graph.pause(turn.chat, turn.id, [*turn.events, ev], ev["approval"])
                    turn.pending = ev["approval"]
                    with turn.cond:
                        turn.events.append(ev)
                        turn.cond.notify_all()
                    return
            raise graph.Stopped
    except graph.Stopped:
        ev = turn.halt or {"t": "stopped"}
    except models.ModelError as e:
        ev = {"t": "error", "why": e.why, "v": str(e)}
    except Exception as e:  # keep the daemon alive and tell the user why; the log gets places, never contents
        print(f"mus: {type(e).__name__}\n" + "".join(traceback.format_tb(e.__traceback__)), file=sys.stderr)
        ev = {"t": "error", "why": "crash", "v": f"{type(e).__name__}: {e}"}
    turn.finish(ev)


def _find(chat):
    """The unfinished turn of a chat, or None. One left at an approval by a restart comes back from disk."""
    if chat not in _turns and (row := graph.last_turn(chat)) and row[1] == "approval":
        title, _, approval, n, events = row
        _turns[chat] = Turn(chat, title, n, "", events, approval)
    return _turns.get(chat)


# --- requests ------------------------------------------------------------------

def _text(req, name, limit=200):
    v = req.get(name)
    if not isinstance(v, str) or not v.strip() or len(v) > limit:
        raise Refused("crash", f"bad request: {name} must be text of 1 to {limit} characters")
    return v


def _ask(req):
    prompt, chat, fresh = _text(req, "prompt", MAX_PROMPT).strip(), req.get("chat"), req.get("fresh") is True
    if chat is not None:
        _text(req, "chat")
    with _lock:
        made = graph.add_turn(chat, prompt)
        if not made:
            gone = graph.last_turn(chat) is None
            raise Refused("stale", "that chat no longer exists" if gone else
                          "that chat is still busy with your last message")
        # asking the opening question again (Ctrl+R) still counts as the opening question
        first = all(p == prompt for p, _ in graph.earlier(made[0], made[2]))
        turn = _turns[made[0]] = Turn(*made, prompt, first=first, interactive=req.get("interactive") is True)
    try:
        hit = memory.lookup(prompt) if chat is None and not fresh else None
    except Exception:  # a broken cache only costs a model call
        hit = None
    if hit:
        graph.save_log(turn.id, [graph._user(prompt), {"role": "assistant", "text": hit}])
        turn.finish({"t": "done", "v": hit, "cached": True})
    else:
        threading.Thread(target=_work, args=(turn,), daemon=True).start()
    yield from turn.watch()


def _watch(req):
    chat = _text(req, "chat")
    with _lock:
        turn = _find(chat)
        row = None if turn else graph.last_turn(chat)
    if turn:
        yield from turn.watch()
    elif row:  # it ended before we got here
        yield {"t": "chat", "id": chat, "title": row[0]}
        yield from (ev for ev in row[4] if ev["t"] != "approve")
        graph.seen(chat)
    else:
        raise Refused("stale", "that chat no longer exists")


def _answer(req):
    chat, approval = _text(req, "chat"), _text(req, "approval")
    with _lock:
        turn = _find(chat)
        if not turn or turn.pending != approval or not graph.claim(chat, approval):
            raise Refused("stale", "that request was already answered or is gone")
        turn.pending = None
    said = {"approval": approval, "approve": req.get("approve") is True}
    threading.Thread(target=_work, args=(turn, said), daemon=True).start()
    yield {"t": "ok"}


def _stop(chat, halt=None):
    with _lock:
        if not (turn := _find(chat)):
            return None
        turn.halt = halt
        turn.stop.set()
        waiting = turn.pending and graph.claim(chat, turn.pending)
        turn.pending = None
    if waiting:  # paused: no thread is on it, so end it here
        turn.finish({"t": "stopped"})
    return turn


def _wait_over(turn, seconds):
    with turn.cond:
        return turn.cond.wait_for(lambda: turn.over, seconds)


def _stop_op(req):
    _stop(_text(req, "chat"))
    yield {"t": "ok"}


def _chats(req):
    q, limit = req.get("q") or "", req.get("limit", 50)
    if not isinstance(q, str) or type(limit) is not int or not 0 < limit <= 1000:
        raise Refused("crash", "bad request: q must be text and limit a number from 1 to 1000")
    yield {"t": "chats", "v": graph.chats(q.strip(), limit)}


def _chat(req):
    chat = _text(req, "chat")
    if not (v := graph.chat(chat)):
        raise Refused("stale", "that chat no longer exists")
    yield {"t": "chat", "v": v}
    graph.seen(chat)


def _delete(req):
    chat = _text(req, "chat")
    if (turn := _stop(chat)) and not _wait_over(turn, 15):
        raise Refused("crash", "its script is still stopping; try again in a moment")
    with _lock:
        if chat in _turns:
            raise Refused("stale", "that chat is busy again")
        journal.forget(chat)
        graph.delete(chat)
    yield {"t": "ok"}


def _undo(req):
    run = req.get("run")
    row = graph.find_run(run) if type(run) in (int, str) else None
    if not row:
        raise Refused("stale", "there is no such run to undo")
    run, chat, n = row
    with _lock:  # a new turn can't start in the middle of an undo
        if _find(chat):
            ok, words = False, "This chat is still working. Stop it or let it finish, then undo."
        else:
            ok, words = journal.undo(run)
            if ok:
                graph.undone(run, n, words)
    yield {"t": "undone", "run": run, "ok": bool(ok), "v": words}


def _save_note(req):
    try:
        context.save_note(_text(req, "line", 2000))
    except (ValueError, OSError) as e:
        raise Refused("crash", f"could not save that line: {e}") from None
    yield {"t": "ok"}


def _test_key(req):
    # no model: the settings window asks this for a provider that neither tier uses yet
    models.test(_text(req, "provider"), _text(req, "model") if req.get("model") else "")
    yield {"t": "ok"}


OPS = {"ask": _ask, "watch": _watch, "answer": _answer, "stop": _stop_op, "chats": _chats, "chat": _chat,
       "delete": _delete, "undo": _undo, "save_note": _save_note, "test_key": _test_key,
       "status": lambda req: iter([{"t": "status", **graph.status()}]),
       "skills": lambda req: iter([{"t": "skills", "v": skills.every()}])}


def handle(req):
    """Answer one request with its events. Nothing in a request can raise out of here."""
    try:
        if not isinstance(req, dict):
            raise Refused("crash", "bad request: not a JSON object")
        if req.get("warm"):
            return models.warm()
        op = req.get("op", "ask")
        if not isinstance(op, str) or op not in OPS:
            raise Refused("crash", "bad request: unknown op")
        yield from OPS[op](req)
    except (Refused, models.ModelError) as e:
        yield {"t": "error", "why": e.why, "v": str(e)}
    except Exception as e:
        yield {"t": "error", "why": "crash", "v": f"{type(e).__name__}: {e}"}


def preload():
    """Pay for the heavy imports and the snapshot before the first prompt needs them. Best effort."""
    for load in (graph.app, context.get, models.warm):
        try:
            load()
        except Exception as e:
            print(f"mus: could not preload: {type(e).__name__}", file=sys.stderr)


def shutdown(seconds=8):
    """End running scripts before the daemon exits. Turns waiting for approval stay as they are, on disk."""
    halt = {"t": "error", "why": "crash",
            "v": "Mus was restarted before this finished. Nothing will be run again by itself."}
    with _lock:
        busy = [t for t in _turns.values() if not t.pending]
        for turn in busy:
            _stop(turn.chat, halt)
    end = time.time() + seconds
    for turn in busy:
        _wait_over(turn, max(0, end - time.time()))
    if busy:
        time.sleep(0.2)  # let the connections pass on the last event
