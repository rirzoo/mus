"""The agent loop as a LangGraph graph, and the chats it works on. Both live in chats.db.

think -> risk -> (approve) -> run -> verify -> think or finish. Approve and run are separate because LangGraph starts a
paused node again from its top: nothing with an effect may sit before an interrupt in the same node."""
import contextvars
import json
import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TypedDict

from . import config, context, journal, memory, models, places, runner, skills

DB = Path.home() / ".local/share/mus/chats.db"
MAX_STEPS = 40  # model calls in one turn
MAX_NUDGES = 3  # replies with nothing usable in them before giving up
HISTORY = 48000  # characters of chat sent to the model, about 12k tokens
HERE = Path(__file__).parent
SYSTEM = (HERE / "system.md").read_text().replace("{about}", (HERE / "about.md").read_text())
ACTIVE = ("running", "approval")
ENDS = ("done", "ask", "stopped", "error")


# --- chats -------------------------------------------------------------------

@contextmanager
def _db():
    if not DB.exists():
        DB.parent.mkdir(parents=True, exist_ok=True)
        # private from the start; SQLite's side files copy the mode
        os.close(os.open(DB, os.O_CREAT | os.O_RDWR, 0o600))
    con = sqlite3.connect(DB, timeout=10)
    try:
        con.executescript("""PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, title TEXT, updated REAL, state TEXT, seen INT,
                                              approval TEXT);
            CREATE TABLE IF NOT EXISTS turns (id INTEGER PRIMARY KEY, chat TEXT, prompt TEXT, events TEXT, log TEXT);
            CREATE INDEX IF NOT EXISTS turns_chat ON turns (chat);""")
        with con:
            yield con
    finally:
        con.close()


def add_turn(chat, prompt):
    """Open a turn, in a new chat if chat is None. Returns (chat id, title, turn id), or None if it's busy or gone."""
    with _db() as con:
        if chat is None:
            chat = uuid.uuid4().hex[:12]
            title = " ".join(prompt.split())
            con.execute("INSERT INTO chats VALUES (?, ?, ?, 'running', 1, NULL)",
                        (chat, title if len(title) <= 60 else title[:59] + "…", time.time()))
        elif not con.execute("UPDATE chats SET state = 'running', updated = ?, seen = 1 "
                             "WHERE id = ? AND state NOT IN (?, ?)", (time.time(), chat, *ACTIVE)).rowcount:
            return None
        n = con.execute("INSERT INTO turns (chat, prompt, events, log) VALUES (?, ?, '[]', '[]')",
                        (chat, prompt)).lastrowid
        return chat, con.execute("SELECT title FROM chats WHERE id = ?", (chat,)).fetchone()[0], n


def _keep(events):
    """Events worth storing: no waits or progress, and text pieces joined."""
    out = []
    for ev in events:
        if ev["t"] == "text" and out and out[-1]["t"] == "text":
            out[-1] = {"t": "text", "v": out[-1]["v"] + ev["v"]}
        elif ev["t"] not in ("wait", "progress", "chat"):
            out.append(ev)
    return out


def save_events(turn, events):
    with _db() as con:
        con.execute("UPDATE turns SET events = ? WHERE id = ?", (json.dumps(_keep(events)), turn))


def save_log(turn, log):
    """What the model has said and heard this turn. Outside the graph, so it outlives a crash and the checkpoints."""
    with _db() as con:
        con.execute("UPDATE turns SET log = ? WHERE id = ?", (json.dumps(log), turn))


def pause(chat, turn, events, approval):
    with _db() as con:
        con.execute("UPDATE turns SET events = ? WHERE id = ?", (json.dumps(_keep(events)), turn))
        con.execute("UPDATE chats SET state = 'approval', approval = ?, updated = ? WHERE id = ?",
                    (approval, time.time(), chat))


def claim(chat, approval):
    """Use up a pending approval. One UPDATE decides, so it works once, whoever asks and however often."""
    with _db() as con:
        return bool(con.execute("UPDATE chats SET state = 'running', approval = NULL WHERE id = ? "
                                "AND state = 'approval' AND approval = ?", (chat, approval)).rowcount)


def close_turn(chat, turn, events):
    """Store a finished turn and drop its checkpoints; the next turn starts from the stored log."""
    end = events[-1]
    note = {"stopped": "(The user stopped you here.)",
            "error": f"(This turn broke off: {_defang(end.get('v', ''))})"}.get(end["t"])
    with _db() as con:
        _drop_thread(con, chat)
        if note and (row := con.execute("SELECT log FROM turns WHERE id = ?", (turn,)).fetchone()):
            con.execute("UPDATE turns SET log = ? WHERE id = ?", (json.dumps(json.loads(row[0]) + [_user(note)]), turn))
        con.execute("UPDATE turns SET events = ? WHERE id = ?", (json.dumps(_keep(events)), turn))
        con.execute("UPDATE chats SET state = ?, approval = NULL, seen = 0, updated = ? WHERE id = ?",
                    (end["t"], time.time(), chat))


def _drop_thread(con, chat):  # plain SQL, so deleting a chat doesn't need LangGraph loaded
    for table in ("checkpoints", "writes"):
        if con.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            con.execute(f"DELETE FROM {table} WHERE thread_id = ?", (chat,))


def seen(chat):
    with _db() as con:
        con.execute("UPDATE chats SET seen = 1 WHERE id = ?", (chat,))


def chats(q="", limit=50):
    with _db() as con:
        rows = con.execute(
            "SELECT id, title, updated, state FROM chats c WHERE ? = '' OR instr(lower(title), ?) OR EXISTS "
            "(SELECT 1 FROM turns t WHERE t.chat = c.id AND (instr(lower(t.prompt), ?) OR EXISTS "
            "(SELECT 1 FROM json_each(t.events) e WHERE json_extract(e.value, '$.t') "
            "IN ('text', 'done') AND instr(lower(json_extract(e.value, '$.v')), ?)))) "
            "ORDER BY updated DESC LIMIT ?", (*[q.lower()] * 4, limit)).fetchall()
    return [dict(zip(("id", "title", "updated", "state"), r)) for r in rows]


def status():
    with _db() as con:
        now = con.execute("SELECT id, title, state FROM chats WHERE state IN (?, ?) ORDER BY updated DESC LIMIT 1",
                          ACTIVE).fetchone()
        last = con.execute("SELECT id, title FROM chats WHERE seen = 0 AND state NOT IN (?, ?) "
                           "ORDER BY updated DESC LIMIT 1", ACTIVE).fetchone()
    return {"active": now and {"chat": now[0], "title": now[1], "state": now[2]},
            "last": last and {"chat": last[0], "title": last[1]}}


def chat(cid):
    """One chat as the contract's messages, or None. An unfinished turn shows only its prompt; `watch` has the rest."""
    with _db() as con:
        row = con.execute("SELECT title, state FROM chats WHERE id = ?", (cid,)).fetchone()
        turns = con.execute("SELECT prompt, events FROM turns WHERE chat = ? ORDER BY id", (cid,)).fetchall()
    if not row:
        return None
    out = []
    for prompt, events in turns:
        out.append({"role": "user", "text": prompt})
        events = json.loads(events)
        if events and events[-1]["t"] in ENDS:
            text = "".join(e["v"] for e in events if e["t"] == "text").rstrip()
            last = {"stopped": "(stopped)", "done": events[-1].get("v"), "ask": events[-1].get("v")}.get(events[-1]["t"])
            out.append({"role": "mus", "text": "\n".join(filter(None, (text, last))),
                        "events": [e for e in events if e["t"] in ("plan", "run", "receipt", "ask", "note", "error")]})
    return {"id": cid, "title": row[0], "state": row[1], "messages": out}


def last_turn(cid):
    """(title, state, approval, turn id, events) of a chat's newest turn, or None."""
    with _db() as con:
        row = con.execute("SELECT title, state, approval, t.id, events FROM chats c JOIN turns t ON t.chat = c.id "
                          "WHERE c.id = ? ORDER BY t.id DESC LIMIT 1", (cid,)).fetchone()
    return row and (*row[:4], json.loads(row[4]))


def earlier(cid, turn):
    """[(prompt, log)] of the turns before this one."""
    with _db() as con:
        rows = con.execute("SELECT prompt, log FROM turns WHERE chat = ? AND id < ? ORDER BY id",
                           (cid, turn)).fetchall()
    return [(p, json.loads(log)) for p, log in rows]


def find_run(run=None):
    """(run id, chat, turn id) for a run id given as text or number; without one, the newest run that can be undone."""
    want = "undoable" if run is None else "run"
    with _db() as con:
        return con.execute(
            f"SELECT json_extract(e.value, '$.run'), chat, turns.id FROM turns, json_each(events) e "
            f"WHERE json_extract(e.value, '$.t') = 'receipt' AND CAST(json_extract(e.value, '$.{want}') AS TEXT) = ? "
            "ORDER BY turns.id DESC, e.key DESC LIMIT 1",
            ("1" if run is None else str(run),)).fetchone()


def undone(run, turn, words):
    """After an undo: its receipt can't be undone again, and the model hears about it on the next turn."""
    with _db() as con:
        events, log = map(json.loads, con.execute("SELECT events, log FROM turns WHERE id = ?", (turn,)).fetchone())
        for ev in events:
            if ev["t"] == "receipt" and ev["run"] == run:
                ev.update(undoable=False, undone=words)
        log.append(_user("The user undid this script's changes.\n" + _data("undo", words)))
        con.execute("UPDATE turns SET events = ?, log = ? WHERE id = ?", (json.dumps(events), json.dumps(log), turn))


def delete(cid):
    with _db() as con:
        _drop_thread(con, cid)
        con.execute("DELETE FROM turns WHERE chat = ?", (cid,))
        con.execute("DELETE FROM chats WHERE id = ?", (cid,))


def recover():
    """At daemon start: turns that were running when the last daemon died end here, with what they changed so far.

    They are never resumed. A script that had started may have done half its work, so running it again could do harm.
    A turn waiting for approval ran nothing yet and stays answerable."""
    with _db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM chats WHERE state = 'running'")]
    for cid in ids:
        if not (row := last_turn(cid)):
            continue
        turn, events = row[3], row[4]
        if events and events[-1]["t"] in ENDS:  # it had finished; only the state was late
            events, end = events[:-1], events[-1]
        else:
            have = {e["run"] for e in events if e["t"] == "receipt"}
            cut = [e for e in events if e["t"] == "run" and e["run"] not in have]
            for ev in cut:
                got = _receipt(ev["run"])
                got["problems"].append("Mus was interrupted while this script ran, so it may be half done")
                events.append({"t": "receipt", "run": ev["run"], **got})
                heard = _user("Mus was interrupted during this script. It was not run again.\n" + _changes(got))
                save_log(turn, earlier(cid, turn + 1)[-1][1] + [heard])
            end = {"t": "error", "why": "crash", "v":
                   "Mus was interrupted during a script. It was not run again; check what changed." if cut else
                   "Mus was interrupted before this finished. No script was running."}
        close_turn(cid, turn, events + [end])


# --- what the model reads -----------------------------------------------------

TAGS = "run|done|plan|skill|ask|note|think-harder"
RUN = re.compile(r"<run>[ \t]*\n?(.*?)</run>\s*(?:<done>(.*?)(?:</done>|\Z))?", re.S)
BLOCK = re.compile(r"<(plan|skill|ask|note|done)>(.*?)(?:</\1>|(?=<run>)|\Z)", re.S)
HARDER = re.compile(r"<think-harder\s*/?>(\s*</think-harder>)?")


def _user(text, out=False):
    return {"role": "user", "text": text, "out": out}  # out: trimmed before anything else


def _defang(text):
    """Tags in output could come back in the model's reply and be run, so they lose their bracket."""
    return re.sub(rf"<(?=/?\s*(?:{TAGS}|output|changes|undo)\b)", "‹", str(text), flags=re.I)


def _data(name, text):
    tag = f"{name}-{uuid.uuid4().hex[:8]}"  # nothing inside can guess the closing tag
    return f"<{tag}>\n{_defang(text)}\n</{tag}>"


def _changes(receipt):
    lines = [f"- {i['text']}" for i in receipt["items"]] or ["- no file changes recorded"]
    lines += [f"- PROBLEM: {p}" for p in receipt["problems"]]
    return _data("changes", "\n".join(lines))


def _messages(before, log):
    """Earlier turns plus this one, cut to HISTORY: old outputs shrink first, then the oldest turns go."""
    turns = [[dict(m) for m in t] for t in (*before, log)]
    size = lambda: sum(len(m["text"]) for t in turns for m in t)  # noqa: E731
    for m in [m for t in turns for m in t][:-1]:
        if size() <= HISTORY:
            break
        if m.get("out") and len(m["text"]) > 300:
            m["text"] = m["text"][:200] + "\n(rest dropped to save space)"
    while size() > HISTORY and len(turns) > 1:
        turns.pop(0)
    while size() > HISTORY and len(turns[0]) > 4:  # one very long turn: keep its prompt and its newest messages
        del turns[0][1:3]
    out = []
    for m in (m for t in turns for m in t):  # some providers insist on strict turns
        if out and out[-1]["role"] == m["role"]:
            out[-1]["text"] += "\n\n" + m["text"]
        else:
            out.append({"role": m["role"], "text": m["text"]})
    return out


def _system(tier):
    provider, _, model = config.load()[tier].partition(":")
    # the snapshot ends with the list of usable skills
    return SYSTEM.replace("{model}", f"{model} ({provider})") + "\nSnapshot of this machine:\n" + context.get()


def visible(raw, more=False):
    """The part of a reply people see. While more is coming, a tag that may be half here is held back."""
    text = raw.split("<run>")[0]
    text = HARDER.sub("", BLOCK.sub("", text))
    text = re.sub(rf"</?(?:{TAGS})>", "", text)
    if more:
        text = re.sub(r"<[a-z/ -]{0,15}\Z", "", text)
    # only the first § means anything, so none reach the screen
    return re.sub(r"(^|\n)([ \t]*)§[ \t]?", r"\1\2", text).lstrip()


def parse(raw):
    runs = [{"script": re.sub(r"^```\w*\n|\n?```$", "", s.strip()).strip(), "done": (d or "").strip()}
            for s, d in RUN.findall(raw)]  # models sometimes fence the script anyway
    rest = RUN.sub("", raw)
    got = {"runs": [r for r in runs if r["script"]], "unclosed": "<run>" in rest or any(not r["script"] for r in runs),
           "harder": bool(HARDER.search(rest))}
    for kind, text in BLOCK.findall(rest.split("<run>")[0]):
        if text.strip():
            got.setdefault(kind, text.strip())
    if "plan" in got:
        steps = [re.sub(r"^\s*(?:\d+[.)]|[-*])?\s*", "", line).strip() for line in got["plan"].splitlines()]
        got["plan"] = [t for t in steps if t]
    return got


# --- the graph ---------------------------------------------------------------

class Stopped(Exception):
    """The user pressed stop."""


class State(TypedDict, total=False):
    log: list         # this turn's messages
    first: bool       # the chat's opening prompt: only these answers are remembered
    interactive: bool
    tier: str
    n: int            # model calls so far
    nudges: int
    plan: list
    at: int           # current plan step
    todo: list        # scripts still to run from the last reply
    said: list        # <done> lines of the ones that ran
    run: str          # journal run id
    reasons: list
    mail: dict
    files: list       # what the script would delete
    sure: bool        # whether files is all of it
    approval: str
    approved: bool
    rc: int
    out: str
    receipt: dict
    last: str         # how the last script went: ok, declined, or what failed
    fails: dict       # script -> times it failed
    declined: list
    answer: str
    end: dict         # the event that ends the turn
    next: str


def _reply(turn, tier, messages):
    """Stream one reply to the screen and return it whole. The read is on its own thread so stop works at once, even
    while a provider keeps us waiting for the first word."""
    q, left = queue.SimpleQueue(), threading.Event()
    system = _system(tier)

    def read():
        try:
            with closing(models.stream(tier, system, messages, lambda ev: left.is_set() or turn.emit(ev))) as pieces:
                for piece in pieces:
                    if left.is_set():
                        return
                    q.put(piece)
            q.put(None)
        except Exception as e:
            q.put(e)

    # copy_context keeps LangSmith's "tracing off" from advance() in force on this thread
    threading.Thread(target=contextvars.copy_context().run, args=(read,), daemon=True).start()
    raw, sent, gap, script = "", 0, turn.gap(), False
    while True:
        if turn.stop.is_set():
            left.set()
            raise Stopped
        try:
            piece = q.get(timeout=0.1)
        except queue.Empty:
            continue
        if isinstance(piece, Exception):
            raise piece
        raw += piece or ""
        if "<run>" in raw and script:  # nothing after it is shown, and long scripts needn't be scanned again and again
            text = ""
        else:
            script, text = "<run>" in raw, visible(raw, more=piece is not None)
        if len(text) > sent:
            turn.emit({"t": "text", "v": gap + text[sent:]})
            sent, gap = len(text), ""
        if piece is None:
            return raw


def _think(s, runtime):
    turn, log, tier = runtime.context, s["log"], s["tier"]
    if s["n"] >= MAX_STEPS:
        return _end("gaveup", f"gave up after {MAX_STEPS} steps")
    if turn.before is None:
        turn.before = [t for _, t in earlier(turn.chat, turn.id)]
    raw = _reply(turn, tier, _messages(turn.before, log))
    got = parse(raw)
    up = {"n": s["n"] + 1, "next": "think"}
    if got["harder"] and tier == "fast":
        return {**up, "tier": "strong"}  # it starts clean, without this reply
    log = log + [{"role": "assistant", "text": raw or "(empty)"}]

    def back(text, out=False, nudge=True):
        if nudge and s["nudges"] + 1 > MAX_NUDGES:
            return {**up, **_end("gaveup", "the model kept answering without a usable step")}
        new = log + [_user(text, out)]
        save_log(turn.id, new)
        return {**up, "log": new, "nudges": s["nudges"] + nudge}

    if line := context.clean_note(got.get("note", "")):  # exactly what saving it would write
        turn.emit({"t": "note", "line": line})
    if got.get("plan") and got["plan"] != s["plan"]:
        up.update(plan=got["plan"], at=0, tier="strong")
        turn.emit({"t": "plan", "steps": got["plan"]})
        turn.emit({"t": "step", "n": 0})
    save_log(turn.id, log)
    up["log"] = log
    if got.get("ask"):  # unsure beats acting: a script in the same reply doesn't run
        if got["runs"]:
            up["log"] = log + [_user("(The script was not run, because you asked a question.)")]
            save_log(turn.id, up["log"])
        return {**up, "end": {"t": "ask", "v": got["ask"]}}
    if got["unclosed"]:
        return back("Your <run> block was empty or had no closing </run>, so nothing ran. Send the whole block again.")
    if got["runs"]:
        return {**up, "todo": got["runs"], "said": [], "next": "risk"}
    if name := got.get("skill"):
        text = skills.load(name)
        return back(f"Instructions for the skill {name}:\n{text}", out=True, nudge=False) if text else back(
            f"There is no usable skill called {_defang(name)}.")
    if got.get("done"):
        if s["last"] == "ok":
            return {**up, "end": {"t": "done", "v": got["done"].replace("{out}", s["out"].strip()[:500])}}
        return back("Your <done> line was not shown: no script has succeeded for it. Run one, or say what is not done.")
    if "plan" in got:
        return back("Go on with the first step.", nudge=s["plan"] == got["plan"])
    if not visible(raw).strip():
        return back("You are the strong model. Do the task yourself." if got["harder"] else
                    "Your reply was empty. Answer or act.")
    return {**up, "answer": raw}


def _settled(turn):
    """Paths that are already clear in this chat: the user's notes, and files Mus changed or offered before."""
    with _db() as con:
        rows = con.execute("SELECT events FROM turns WHERE chat = ?", (turn.chat,)).fetchall()
    items = [i for (events,) in rows for e in json.loads(events) if e["t"] == "receipt" for i in e["items"]]
    try:
        notes = context.NOTES.read_text(errors="replace")
    except OSError:
        notes = ""
    return "\n".join([notes, *(i[k] for i in items for k in ("src", "dst") if i[k])])


def _risk(s, runtime):
    turn, script = runtime.context, s["todo"][0]["script"]
    told = "\n".join(m["text"] for m in s["log"] if m["role"] == "user")
    if found := places.check(script, turn.prompt, _settled(turn), told):
        log = s["log"] + ([_user(found["tell"])] if "tell" in found else
                          [_user("(The script was not run: more than one place fits, so the user was asked.)"),
                           {"role": "assistant", "text": found["ask"]}])
        save_log(turn.id, log)
        up = {"log": log, "todo": [], "next": "think"}
        if "ask" in found:
            return {**up, "end": {"t": "ask", "v": found["ask"], "options": found["options"]}}
        return {**up, "nudges": s["nudges"] + 1} if s["nudges"] < MAX_NUDGES else {
            **up, **_end("gaveup", "the model kept answering without a usable step")}
    reasons = list(runner.risks(script, skills.gates()))
    if reasons and (not s["interactive"] or script in s["declined"]):
        return _declined(s, runtime.context)
    up = {"reasons": reasons, "approved": False, "run": journal.begin(runtime.context.chat),
          "next": "approve" if reasons else "run"}
    if reasons:
        files, sure = places.doomed(script)
        up.update(approval=uuid.uuid4().hex, mail=skills.mail_preview(script), files=files,
                  sure=bool(sure and files) or "deletes files" not in " ".join(reasons))
    return up


def _approve(s, runtime):
    from langgraph.types import interrupt
    script = s["todo"][0]["script"]
    # nothing before this line may have an effect: the node starts over when the answer comes
    answer = interrupt({"t": "approve", "approval": s["approval"], "cmd": script, "reasons": s["reasons"],
                        "mail": s["mail"], "files": s.get("files", []), "sure": s.get("sure", True)})
    if answer == {"approval": s["approval"], "approve": True}:
        return {"approved": True, "next": "run"}
    return _declined(s, runtime.context)


def _declined(s, turn):
    script = s["todo"][0]["script"]
    log = s["log"] + [_user("The user declined this script, so it did not run. Do not try it again. Reply with the "
                            "commands for them to run themselves, and do not say anything was done.")]
    save_log(turn.id, log)
    return {"log": log, "last": "declined", "declined": s["declined"] + [script], "todo": [], "approved": False,
            "nudges": s["nudges"] + 1, "next": "think",
            **(_end("gaveup", "the model kept asking for a script you declined")
               if script in s["declined"] and s["interactive"] or s["nudges"] >= MAX_NUDGES else {})}


def _receipt(run):
    try:
        got = journal.receipt(run)
        return {"items": list(got["items"]), "undoable": bool(got["undoable"]), "problems": list(got["problems"])}
    except Exception as e:  # can't tell is a problem, never a success
        return {"items": [], "undoable": False, "problems": [f"could not check what changed ({type(e).__name__})"]}


def _run(s, runtime):
    turn, run, script = runtime.context, s["run"], s["todo"][0]["script"]
    if turn.started(run):  # LangGraph repeats a node that died; the script must not be
        rc, out = 1, "Mus was interrupted during this script. It was not run again."
    elif turn.stop.is_set():
        raise Stopped
    else:
        comment = re.search(r"^#\s*([^!\s].*)", script, re.M)
        why = s["plan"][s["at"]] if s["at"] < len(s["plan"]) else comment[1] if comment else ""
        turn.emit({"t": "run", "run": run, "cmd": script, "why": why})  # on disk before the script starts
        for reason in dict.fromkeys(r for rx, r in skills.gates() if s["approved"] and re.search(rx, script)):
            journal.other(run, f"You allowed a script that {reason}; Mus can't undo that part")
        try:
            rc, out = runner.run(script, run, approved=s["approved"], stop=turn.stop,
                                 on_line=lambda line: turn.emit({"t": "progress", "v": line}))
        except Exception as e:
            rc, out = 1, f"could not run the script: {type(e).__name__}: {e}"
    got = _receipt(run)
    show = got["problems"] + ([f"the script failed (exit {rc})"] if rc and got["items"] else [])
    turn.emit({"t": "receipt", "run": run, **got, "problems": show})  # an empty one says: this changed nothing
    return {"rc": rc, "out": out, "receipt": got}


# (what a script says it does, the word for it, the receipt entries that would show it)
CLAIMS = [(re.compile(rf"(^|[\s;|&(]){cmd}", re.M), word, ops) for cmd, word, ops in (
    (r"mv\s", "moved", {"move"}), (r"cp\s", "copied", {"copy"}), (r"gio\s+trash\s", "trashed", {"trash"}),
    (r"rm\s", "deleted", {"delete"}), (r"sed\s[^\n]*(-\w*i|--in-place)\b", "edited", {"edit"}))]


def _idle(script, got):
    """What the script was meant to do to files and didn't, although it exited 0: `find -exec mv` with no match."""
    ops = {i["op"] for i in got["items"]}
    return [word for rx, word, need in CLAIMS if rx.search(script) and not ops & (need | {"overwrite", "other"})]


def _verify(s, runtime):
    turn, (job, *todo), got = runtime.context, s["todo"], s["receipt"]
    ok = s["rc"] == 0 and not got["problems"]
    heard = f"Exit code {s['rc']}.\n{_data('output', s['out'] or '(no output)')}\n{_changes(got)}"
    up = {"todo": todo, "next": "think",
          "last": "ok" if ok else f"failed (exit {s['rc']})" if s["rc"] else "had problems"}
    if not ok:
        fails = {**s["fails"], job["script"]: s["fails"].get(job["script"], 0) + 1}
        up.update(fails=fails, tier="strong", todo=[])
        heard += "\nIt did not work, so your <done> line was not shown. Fix it and go on from what is on disk now."
        if todo:
            heard += f" The {len(todo)} script(s) after it did not run."
        if fails[job["script"]] > 1:
            up.update(_end("gaveup", "the same script failed twice, so I stopped"))
    else:
        plan, at = s["plan"], s["at"]
        if idle := _idle(job["script"], got):
            job = {**job, "done": ""}
            heard += (f"\nBut nothing was {' or '.join(idle)}, so your <done> line was not shown. If that is wrong, "
                      "look at what is really there and fix it. If it is right, tell the user plainly.")
        up["said"] = said = s["said"] + [job["done"].replace("{out}", s["out"].strip()[:500])]
        if job["done"] and at < len(plan):
            up["at"] = at = at + 1
            if at < len(plan):
                turn.emit({"t": "step", "n": at})
                heard += (f"\nStep {at} of {len(plan)} is done. Next is step {at + 1}: {plan[at]}\n"
                          "If a script above already did that, do not do it again: check it, then answer with <done>.")
        if todo:
            up["next"] = "risk"
        elif all(said) and at >= len(plan):  # no second model call just to say "done"
            up["end"] = {"t": "done", "v": said[-1] if plan else "\n".join(said)}
    up["log"] = s["log"] + [_user(heard, out=True)]
    save_log(turn.id, up["log"])
    if turn.stop.is_set():
        raise Stopped
    if not ok and "end" not in up:
        turn.emit({"t": "wait", "why": "retry",
                   "v": f"That didn't work; trying another way (step {s['n'] + 1} of {MAX_STEPS})"})
    return up


def _finish(s, runtime):
    if s.get("end"):
        return {}
    raw = s["answer"]
    if s["first"] and not s["last"] and raw.lstrip().startswith("§"):
        memory.store(runtime.context.prompt, visible(raw))
    # the model wrote its answer in its own words; after a script that didn't work, say so in ours
    fact = {"": None, "ok": None, "declined": "That script did not run."}.get(
        s["last"], f"Note: the last script {s['last']}.")
    return {"end": {"t": "done", "v": fact} if fact else {"t": "done"}}


def _end(why, text):
    return {"end": {"t": "error", "why": why, "v": text}}


_app, _app_lock = None, threading.Lock()


def app():
    """The compiled graph; the first call pays about 1.5 s of imports."""
    global _app
    with _app_lock:
        if _app is None:
            from langgraph.checkpoint.sqlite import SqliteSaver
            from langgraph.graph import END, START, StateGraph
            with _db():  # make the file, private, before LangGraph opens it
                pass
            con = sqlite3.connect(DB, check_same_thread=False, timeout=10)  # SqliteSaver locks around it
            # survives a crash of ours; _db() commits flush the shared WAL to disk
            con.execute("PRAGMA synchronous=NORMAL")
            g = StateGraph(State)
            for name, fn in (("think", _think), ("risk", _risk), ("approve", _approve), ("run", _run),
                             ("verify", _verify), ("finish", _finish)):
                g.add_node(name, fn)
            pick = lambda s: "finish" if s.get("end") or s.get("answer") else s["next"]  # noqa: E731
            g.add_edge(START, "think")
            g.add_conditional_edges("think", pick, ["think", "risk", "finish"])
            g.add_conditional_edges("risk", pick, ["approve", "run", "think", "finish"])
            g.add_conditional_edges("approve", pick, ["run", "think", "finish"])
            g.add_edge("run", "verify")
            g.add_conditional_edges("verify", pick, ["think", "risk", "finish"])
            g.add_edge("finish", END)
            _app = g.compile(checkpointer=SqliteSaver(con))
        return _app


def advance(turn, answer=None):
    """Work on a turn until it ends or needs an approval. Returns that event. answer resumes a paused turn."""
    from langgraph.types import Command
    from langsmith import tracing_context
    start = {"log": [_user(f"{turn.prompt}\n\n(now: {time.strftime('%a %d %b %Y %H:%M')})")], "first": turn.first,
             "interactive": turn.interactive, "tier": "fast", "n": 0, "nudges": 0, "plan": [], "at": 0, "last": "",
             "fails": {}, "declined": [], "answer": ""}
    if answer is None:
        save_log(turn.id, start["log"])
    with tracing_context(enabled=False):  # a LANGSMITH_* variable in the environment must not send chats anywhere
        out = app().invoke(start if answer is None else Command(resume=answer),
                           {"configurable": {"thread_id": turn.chat}, "recursion_limit": MAX_STEPS * 12},
                           context=turn, durability="sync")  # each step is saved before the next one starts
    if waiting := out.get("__interrupt__"):
        return waiting[0].value
    if not out.get("end"):
        raise RuntimeError("this chat lost its place; nothing was run")
    return out["end"]
