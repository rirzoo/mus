"""Which file did the user mean? Before a script changes anything, look for every place with the name they gave.

The model tends to guess the path closest to home. If "tools" exists twice, or not where the script says, a move ends up
somewhere nobody asked for. So this is checked here and not left to the prompt."""
import glob
import os
import re
import shlex
import time
from collections import deque
from pathlib import Path

VERBS = {"mv", "cp", "rm", "rmdir", "mkdir", "ln", "tee", "touch", "sed", "gio", "trash", "trash-put", "truncate", "unlink", "shred"}
CHANGES = re.compile(r"(^|[\s;|&(])(mv|cp|rm|rmdir|mkdir|ln|tee|touch|gio\s+trash|trash|trash-put|truncate|unlink|shred|sed\s[^\n]*-\w*i"
                     r"|rsync|unzip|tar|zip)\s|\s-delete\b|(?<![<=&\d-])>{1,2}\s*[~/$\"'\w]|open\([^)]*,\s*[\"'][wax]|shutil\."
                     r"|os\.(remove|unlink|rename|replace)|\.(unlink|rename|replace|write_text|write_bytes|to_csv)\(", re.M)
BROAD = re.compile(r"\bfind\b[^\n;]*(\s-delete\b|-(exec|ok)(dir)?\s+(\S*/)?rm\b)|\bxargs\b[^\n;|]*\brm\b"
                   r"|\bfd(find)?\b[^\n;|]*\s(-x|-X|--exec(-batch)?)\s+rm\b")
FULL = [re.compile(p) for p in (r'"((?:~|\$HOME|\$\{HOME\})?/[^"\n]+)"', r"'((?:~|\$HOME|\$\{HOME\})?/[^'\n]+)'",
                                r"(?<![\w.\"'/])((?:~|\$HOME|\$\{HOME\})?/(?:\\.|[^\s\"'`;|&<>()$*?{}\\])+)")]
SEARCH = re.compile(r"\bfind\s+(\S+)[^\n;|]*?\s-i?name\s+(?:\"([^\"*?]+)\"|'([^'*?]+)'|([^\s\"'*?]+))")
NEW = r"\b(make|create|new|write|called|named|save|rename|export|convert|generate|zip|compress|archive)\b[^.\n]{0,60}?"
SKIP = {"node_modules", "__pycache__", "site-packages", "venv"}
SECONDS, DEPTH, MOST = 2.0, 8, 8  # how long and deep to look, and how many places to offer


def _home():
    return os.path.realpath(Path.home())


def tilde(path):
    home = _home()
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def _full(p, cwd=None):
    home = _home()
    p = re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/|$)", lambda m: home, p)
    return os.path.normpath(os.path.join(cwd or home, p))


def _commands(script):
    """[(verb, its arguments, the folder it runs in)] for the plain commands of a script."""
    out, cwd = [], _home()
    for line in re.split(r"[\n;|&]+", script.replace("\\\n", " ")):
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            continue
        while words and (words[0] in ("sudo", "then", "do", "else", "(", "{") or re.match(r"\w+=", words[0])):
            words = words[1:]
        if len(words) > 1 and words[0] == "cd":
            cwd = _full(words[1], cwd)
        elif words:
            out.append((words[0], words[1:], cwd))
    return out


def _paths(script):
    """Every path a script names, as it would find it."""
    bare = re.sub(r"^\s*#.*$", "", script, flags=re.M)
    out = [_full(re.sub(r"\\(.)", r"\1", p)) for rx in FULL for p in rx.findall(bare)]
    for verb, args, cwd in _commands(bare):
        if verb in VERBS:
            out += [_full(a, cwd) for a in args
                    if not a.startswith("-") and not re.search(r"[*?$`<>{}]", a) and (verb, a) != ("gio", "trash")
                    and not (verb == "sed" and "/" in a and not a.startswith(("/", "~")))]
    return list(dict.fromkeys(out))


def find(match, root=None):
    """[(path, is a folder)] under home whose name passes match(name), nearest first. Hidden folders are left out."""
    # ponytail: a walk with a time limit, so a huge home may be searched only in part; an index if that ever bites
    out, end = [], time.monotonic() + SECONDS
    todo = deque([(root or _home(), 0)])
    while todo and time.monotonic() < end and len(out) < 50:
        folder, depth = todo.popleft()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            isdir = e.is_dir(follow_symlinks=False)
            if match(e.name):
                out.append((e.path, isdir))
            if isdir and depth < DEPTH and not e.name.startswith(".") and e.name not in SKIP:
                todo.append((e.path, depth + 1))
    return out


def _said(name, text):
    return bool(name) and re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", text) is not None


def _matcher(name, text):
    """How to look for a name the user gave, or None if they didn't. They may leave out the ending."""
    low, stem = name.lower(), os.path.splitext(name.lower())[0]
    if _said(low, text):
        return lambda n: n.lower() == low
    if stem != low and len(stem) > 2 and _said(stem, text):
        return lambda n: os.path.splitext(n.lower())[0] == stem
    return None


def _score(path, text):
    """How much of the way to this path the user spelled out."""
    parts = Path(path).relative_to(_home()).parts[:-1]
    return sum(_said(p, text) or _said(p.rstrip("s"), text) for p in map(str.lower, parts)) + (
        not parts and _said("home", text))


def _which(name, options, extra=""):
    options = [tilde(p) for p in options[:MOST]]
    listed = "\n".join(f"{i}. {p}" for i, p in enumerate(options, 1))
    return {"ask": f"Which {name} do you mean?{extra}\n{listed}", "options": options}


def check(script, prompt, known="", told=""):
    """None if it's clear which files a script touches. Otherwise {"tell": words for the model}, or a question for the
    user: {"ask": text, "options": paths}. known: notes and paths this chat already settled. told: what the model heard."""
    if not CHANGES.search(script):
        return None
    text, home = prompt.lower(), _home()
    for root, *names in SEARCH.findall(script):
        name = "".join(names)
        if (match := _matcher(name, text)) and not re.search(r"\b(all|every|each|both|any)\b", text):
            hits = [p for p, _ in find(match, _full(root.strip("\"'")))]
            best = max((_score(p, text) for p in hits), default=0)
            if len(top := [p for p in hits if _score(p, text) == best]) > 1:
                return _which(name, top)
    if BROAD.search(script):
        return {"tell": "This script was not run: it deletes whatever a search finds, so nobody can see which files go. "
                        "First list them with a script that only searches. Then delete them by their exact paths."}
    paths = [p for p in _paths(script) if p.startswith(home + "/")]
    names = [os.path.basename(p) for p in paths if os.path.lexists(p)]

    def settled(p):
        return any(re.search(rf"(?<![\w/~]){re.escape(f.lower())}/?(?![\w.-]*\w)", t)
                   or re.search(rf"(?<![\w/~]){re.escape(f.lower())}/", t)
                   for f in (p, tilde(p)) for t in (text, known.lower()))

    for path in paths:
        parts = Path(path).relative_to(home).parts
        chain = [os.path.join(home, *parts[:i + 1]) for i in range(len(parts))]
        there = [p for p in chain if os.path.lexists(p)]
        if len(there) < len(chain):  # something here doesn't exist yet: new, or a wrong guess?
            new, name = chain[len(there)], parts[len(there)]
            parent = os.path.dirname(new)
            if ((match := _matcher(name, text)) and not settled(new) and name not in names and not _score(new, text)
                    and not re.search(NEW + re.escape(name.lower()), text)
                    and not (os.path.splitext(name)[1] and any(os.path.dirname(p) == parent and os.path.lexists(p) for p in paths))):
                hits = [p for p, _ in find(match)]
                if len(hits) == 1 and f"{tilde(new)} does not exist" not in told:
                    return {"tell": f"This script was not run: {tilde(new)} does not exist, but {tilde(hits[0])} does. "
                                    "That is most likely what the user means, so use that path."}
                if hits:
                    return _which(name, [*hits[:MOST - 1], new], f" {tilde(new)} would be new.")
        for p in reversed(there):
            name = os.path.basename(p)
            if not (match := _matcher(name, text)):
                continue
            if settled(p) or p in _xdg():
                break
            isdir = os.path.isdir(p)
            hits = [h for h, d in find(match) if d == isdir or h == p]
            if len([h for h in hits if h in paths]) > 1:  # it uses them all, so there's nothing to choose
                continue
            best = max((_score(h, text) for h in hits), default=0)
            top = [h for h in hits if _score(h, text) == best]
            if len(top) > 1:
                return _which(name, top)
            if top and top[0] != p:
                return _which(name, [top[0], p])
            break
    return None


def _xdg():
    """The standard folders: "Downloads" means that one, even if a project has a folder of the same name."""
    names = ["Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos"]
    out = {os.path.join(_home(), n) for n in names}
    try:
        out |= {_full(p) for p in re.findall(r'^XDG_\w+_DIR="(.+)"$', (Path.home() / ".config/user-dirs.dirs").read_text(), re.M)}
    except OSError:
        pass
    return out


def doomed(script):
    """(the full paths `rm` in this script would delete now, whether that's all of them) for the approval card."""
    out, sure = [], not BROAD.search(script)
    for verb, args, cwd in _commands(script):
        if os.path.basename(verb.lstrip("\\")) != "rm":
            sure = sure and "rm" not in args
            continue
        for a in args:
            if a.startswith("-"):
                continue
            if re.search(r"[$`{]", re.sub(r"^(\$HOME|\$\{HOME\})(?=/|$)", "", a)):
                sure = False
                continue
            out += sorted(glob.glob(_full(a, cwd)))
    return list(dict.fromkeys(tilde(p) + ("/ and everything in it" if os.path.isdir(p) and not os.path.islink(p) else "")
                              for p in out)), sure
