"""Spread calls over several API keys: count calls locally and move to the next key before one runs out.

Limits belong to a provider's model, so every model has its own counts."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

STATE = Path.home() / ".local/share/mus/quota.json"
OLD = "gemini:gemini-3.5-flash-lite"  # the one model there was when the file had no models in it
# Google publishes no free-tier numbers for every model, so these are guesses until a key's first 429 reports the
# real ones. A key past a guessed limit is still used once every key is past it, so a low guess wastes nothing.
# Other providers get no guess: they stay on one key, whose prompt cache is warm, until it says 429.
GUESS = {"minute": 10, "day": 250}
NONE = {"minute": float("inf"), "day": float("inf")}
PACIFIC = ZoneInfo("America/Los_Angeles")  # free-tier daily quotas reset at midnight Pacific


def _id(key):
    return hashlib.sha256(key.encode()).hexdigest()[:12]  # never write the key itself to disk


def _today():
    return datetime.now(PACIFIC).strftime("%Y-%m-%d")


def _load():
    """The whole state, {"models": {"provider:model": {"limits", "keys"}}}. Damaged parts are dropped, not fatal."""
    try:
        s = json.loads(STATE.read_text())
    except (OSError, ValueError):
        s = None
    if not isinstance(s, dict):
        s = {}
    if "models" not in s:  # the old format counted one model for everyone
        s = {"models": {OLD: s} if s else {}}
    models = s["models"] if isinstance(s["models"], dict) else {}
    good = {}
    for name, m in models.items():
        if isinstance(m, dict):
            limits, ks = m.get("limits"), m.get("keys")
            good[name] = {
                "limits": {k: v for k, v in limits.items() if isinstance(v, int)} if isinstance(limits, dict) else {},
                "keys": {k: e for k, e in ks.items() if _sound(e)} if isinstance(ks, dict) else {}}
    return {"models": good}


def _sound(e):
    num = (int, float)
    return (isinstance(e, dict) and isinstance(e.get("n", 0), int) and isinstance(e.get("until", 0), num)
            and isinstance(e.get("recent", []), list) and all(isinstance(t, num) for t in e.get("recent", [])))


@contextlib.contextmanager
def _open(model, write=True):
    """This model's part of the state, locked against other threads and processes, saved on the way out."""
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        lock = open(STATE.with_name(STATE.name + ".lock"), "w")
    except OSError:  # counting calls is a nicety; a full or read-only disk mustn't stop an errand
        lock = write = None
    with lock or contextlib.nullcontext():
        if lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # freed when the file closes
        state = _load()
        yield state["models"].setdefault(model, {"limits": {}, "keys": {}})
        if write:
            tmp = STATE.with_name(STATE.name + ".new")
            with contextlib.suppress(OSError):
                tmp.write_text(json.dumps(state))
                os.replace(tmp, STATE)


def _entry(part, key):
    e = part["keys"].setdefault(_id(key), {})
    if e.get("day") != _today():
        e.update(day=_today(), n=0)
    e["recent"] = [t for t in e.get("recent", []) if time.time() - t < 60]
    return e


def take(keys, record=True, model=OLD):
    """The first key with room under both limits; else the least used key that isn't cooling down."""
    with _open(model, record) as part:
        lim = {**(GUESS if model.startswith("gemini:") else NONE), **part["limits"]}
        now = time.time()
        entries = [(k, _entry(part, k)) for k in keys]
        live = [(k, e) for k, e in entries if e.get("until", 0) <= now]
        roomy = [(k, e) for k, e in live if e.get("n", 0) < lim["day"] and len(e["recent"]) < lim["minute"]]
        key, e = (roomy[0] if roomy else min(live, key=lambda ke: ke[1].get("n", 0)) if live
                  else min(entries, key=lambda ke: ke[1]["until"]))
        if record:
            e["n"] = e.get("n", 0) + 1
            e["recent"].append(now)
        return key


def exhausted(key, details, model=OLD):
    """Bench a key after a 429 and learn the real limit from Google's QuotaFailure details."""
    text = json.dumps(details or {}, default=str)
    per_day = "PerDay" in text
    with _open(model) as part:
        if m := re.search(r'"quotaValue": "(\d+)"', text):
            part["limits"]["day" if per_day else "minute"] = int(m[1])
        if per_day:
            midnight = (datetime.now(PACIFIC) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            until = midnight.timestamp()
        else:
            m = re.search(r'"retryDelay": "(\d+)', text)
            until = time.time() + (int(m[1]) if m else 60)
        _entry(part, key)["until"] = until
