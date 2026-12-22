"""The wrappers around file commands in a Mus script: check first, act through the real command, check again, journal.

Each refuses what it can't be sure about, touching nothing, and says how to write it instead: the model reads that.
Without this, `mv -n a.jpg pics` with no pics folder renames the photo to "pics" and exits 0."""
import os
import re
import signal
import sqlite3
import sys

from mus import journal

KEEP_DELETED = 200 << 20  # rm keeps a copy for undo up to this size; beyond it, the point of rm is to free the space
EDITOR = "write the new version to a temporary file and `mv -f` it over the old one; the user is then asked first"

# short option -> 0 no value, 1 value, 2 optional value (long form only); then long name -> short
SPECS = {
    "mv": ({**dict.fromkeys("fivnuT", 0), "t": 1},
           {"force": "f", "interactive": "i", "verbose": "v", "no-clobber": "n", "update": "u", "target-directory": "t",
            "no-target-directory": "T"}),
    "cp": ({**dict.fromkeys("arRdpLPHxvlsfinuTZ", 0), "t": 1, "preserve": 2, "no-preserve": 1, "reflink": 2, "sparse": 1,
            "attributes-only": 0},
           {"archive": "a", "recursive": "r", "dereference": "L", "no-dereference": "P", "one-file-system": "x",
            "verbose": "v", "link": "l", "symbolic-link": "s", "force": "f", "interactive": "i", "no-clobber": "n",
            "update": "u", "target-directory": "t", "no-target-directory": "T"}),
    "ln": ({**dict.fromkeys("sfinrvTLP", 0), "t": 1},
           {"symbolic": "s", "force": "f", "interactive": "i", "no-dereference": "n", "relative": "r", "verbose": "v",
            "logical": "L", "physical": "P", "target-directory": "t", "no-target-directory": "T"}),
    "rm": (dict.fromkeys("rRfdv", 0), {"recursive": "r", "force": "f", "dir": "d", "verbose": "v"}),
    "mkdir": ({**dict.fromkeys("pv", 0), "m": 1}, {"parents": "p", "verbose": "v", "mode": "m"}),
    "rmdir": ({**dict.fromkeys("pv", 0), "ignore-fail-on-non-empty": 0}, {"parents": "p", "verbose": "v"}),
    "tee": (dict.fromkeys("aip", 0), {"append": "a", "ignore-interrupts": "i"}),
    "touch": ({**dict.fromkeys("acmfh", 0), **dict.fromkeys("drt", 1)},
              {"no-create": "c", "date": "d", "reference": "r", "no-dereference": "h"}),
    "sed": ({**dict.fromkeys("nErsuz", 0), **dict.fromkeys("efl", 1), "i": 2, "posix": 0, "follow-symlinks": 0},
            {"quiet": "n", "silent": "n", "regexp-extended": "E", "separate": "s", "unbuffered": "u", "null-data": "z",
             "expression": "e", "file": "f", "line-length": "l", "in-place": "i"}),
    "trash": ({"f": 0}, {"force": "f"}),
}


class Refuse(Exception):
    pass


class Shim:
    def __init__(self, cmd, argv):
        self.cmd, self.argv, self.rc = cmd, argv, 0
        self.run, self.stopped = os.environ["MUS_RUN"], False
        self.approved = journal.allowed(self.run)
        # The real command gets the signal too and fails; we stay alive to tidy up and to journal what did happen.
        signal.signal(signal.SIGTERM, self.on_term)

    def on_term(self, *_):
        self.stopped = True

    # --- arguments ---

    def parse(self):
        shorts, longs = SPECS[self.cmd]
        opts, rest, args = {}, [], list(self.argv)
        while args:
            a = args.pop(0)
            if a == "--":
                rest += args
                break
            if a == "-" or not a.startswith("-"):
                rest.append(a)
                continue
            found = []
            if a.startswith("--"):
                name, eq, val = a[2:].partition("=")
                key = longs.get(name, name if len(name) > 1 and name in shorts else None)
                # --update=all and the like change what gets replaced
                if key is None or (eq and not shorts[key]):
                    raise Refuse(f"Mus can't check the option {a}; leave it out or use a plainer command")
                if shorts[key] == 1 and not eq:
                    if not args:
                        raise Refuse(f"{a} needs a value")
                    val = args.pop(0)
                found.append((key, val))
            else:
                a = a[1:]
                while a:
                    key, a = a[0], a[1:]
                    if key not in shorts:
                        raise Refuse(f"Mus can't check the option -{key}; leave it out or use a plainer command")
                    val = ""
                    if shorts[key]:
                        val, a = a, ""
                        if shorts[key] == 1 and not val:
                            if not args:
                                raise Refuse(f"-{key} needs a value")
                            val = args.pop(0)
                    found.append((key, val))
            opts.update(found)
        for p in rest:
            if not p:
                raise Refuse("one of the paths is empty; is a variable unset?")
            if self.cmd != "sed" and re.match(r"~(/|$)", p) and not os.path.lexists(p):
                raise Refuse(f"{p} starts with a quoted ~, which stays a plain ~; write \"$HOME{p[1:]}\"")
        return opts, rest

    def full(self, path, source=False):
        """The full path, with links in the folders resolved but the last part left as it is."""
        bare = path.rstrip("/") or "/"
        if os.path.basename(bare) in ("", ".", ".."):
            out = os.path.realpath(bare)
        else:
            if path != bare and os.path.islink(bare):
                if source and self.cmd != "cp":
                    raise Refuse(f"{path} is a link; leave out the last / to act on the link itself")
                return os.path.realpath(bare)
            out = os.path.join(os.path.realpath(os.path.dirname(bare) or "."), os.path.basename(bare))
        if source and self.cmd in ("mv", "rm", "trash"):
            for keep in (os.path.realpath(os.path.expanduser("~")), os.path.dirname(os.path.realpath(journal.DB))):
                if out == keep or journal.under(keep, out):
                    raise Refuse(f"{out} is or holds the home folder or Mus's own records")
            if bare in (".", "..") or bare.endswith(("/.", "/..")):
                raise Refuse(f"name the folder itself instead of {path}")
        return out

    def pairs(self, opts, rest):
        """Resolve sources and destination to [(source as given or full, full destination)], before touching anything."""
        verb = {"mv": "moved", "cp": "copied", "ln": "linked"}[self.cmd]
        if "t" in opts:
            srcs, last = rest, opts["t"]
        elif self.cmd == "ln" and len(rest) == 1:
            srcs, last = rest, "."
        else:
            srcs, last = rest[:-1], rest[-1] if rest else ""
        if not srcs or not last:
            raise Refuse("needs a source and a destination")
        whole = "T" in opts
        if whole and ("t" in opts or len(srcs) != 1):
            raise Refuse("-T takes exactly one source and one destination")
        into = os.path.isdir(last) and not whole and not (self.cmd == "ln" and "n" in opts and os.path.islink(last))
        folder = os.path.realpath(last)
        if not into:
            there = self.full(last)
            hint = f"If it should be a folder, run `mkdir -p` for it first. Nothing was {verb}."
            if "t" in opts or len(srcs) > 1 or last.endswith("/"):
                raise Refuse(f"{there} is not an existing folder. {hint}")
            if not os.path.isdir(os.path.dirname(there)):
                raise Refuse(f"the folder {os.path.dirname(there)} doesn't exist. Run `mkdir -p` for it first. "
                             f"Nothing was {verb}.")
            if self.cmd != "ln" and not whole and os.path.isfile(srcs[0]) and not os.path.lexists(there):
                stem, ext = os.path.splitext(os.path.basename(srcs[0]))
                name = os.path.basename(there)
                if ext and os.path.splitext(name)[1].lower() != ext.lower() and not name.startswith(stem + "."):
                    raise Refuse(f"{there} doesn't exist and doesn't look like a new name for a {ext} file. {hint} "
                                 f"If it really is the new file name, use {self.cmd} -T.")
        out = []
        for s in srcs:
            if self.cmd == "ln":
                out.append((s, os.path.join(folder, os.path.basename(s.rstrip("/"))) if into else there))
                continue
            src = self.full(s, source=True)
            if not os.path.lexists(src):
                raise Refuse(f"{src} doesn't exist. Nothing was {verb}.")
            if not into:
                out.append((src, there))
            elif s.rstrip("/").split("/")[-1] in (".", ".."):  # cp -r dir/. dst: everything in dir, one by one
                out += [(os.path.join(src, n), os.path.join(folder, n)) for n in sorted(os.listdir(src))]
            else:
                out.append((src, os.path.join(folder, os.path.basename(s.rstrip("/")))))
        seen, bad = set(), []
        for src, dst in out:
            if dst in seen:
                bad.append(f"two sources would both become {dst}")
            seen.add(dst)
            if self.cmd != "ln" and (os.path.isdir(src) and not os.path.islink(src)):
                if dst == src or journal.under(dst, src):
                    bad.append(f"{src} can't go into itself")
                elif self.cmd == "cp" and not opts.keys() & set("rRa"):
                    bad.append(f"{src} is a folder; add -r")
            if why := self.taken(src, dst, opts):
                bad.append(why)
        if bad:
            raise Refuse("; ".join(bad[:10]) + (f"; and {len(bad) - 10} more" if len(bad) > 10 else "")
                         + f". Nothing was {verb}.")
        return out

    def taken(self, src, dst, opts):
        """Why this destination can't be used, or None."""
        if not os.path.lexists(dst):
            return None
        if self.cmd != "ln" and os.path.exists(src) and os.path.exists(dst) and os.path.samefile(src, dst):
            return f"{src} and {dst} are the same file"
        if opts.keys() & set("niu") - (set("n") if self.cmd == "ln" else set()):
            return f"{dst} already exists, so {os.path.basename(src)} would be skipped; pick another name"
        folders = [os.path.isdir(p) and not os.path.islink(p) for p in (src, dst)]
        if folders[1] and self.cmd != "cp":
            return f"the folder {dst} already exists; pick another name or move its contents one by one"
        if folders[0] != folders[1] and self.cmd != "ln":
            return f"{dst} already exists and only one of the two is a folder"
        if not self.approved:
            return (f"{dst} already exists; pick another name" if folders[1] else
                    f"{dst} already exists; pick another name, or use {self.cmd} -f so the user is asked about replacing it")
        return None

    # --- doing it ---

    def say(self, text):
        print(f"mus: {self.cmd}: {journal.show(text)}", file=sys.stderr, flush=True)

    def fail(self, text):
        self.rc = 1
        self.say(text)
        journal.problem(self.run, f"{self.cmd}: {text}")

    def real(self, *args):
        return journal.tool("gio" if self.cmd == "trash" else self.cmd, *args)

    def lock(self, folder):
        """Wrappers running side by side (xargs -P) must not both find the same name free."""
        import fcntl
        fd = os.open(folder, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:  # some network folders can't lock
            pass
        return fd

    def backup(self, path):
        """Copy what is about to be replaced. Returns (backup path, its fingerprint)."""
        slot, before = journal.slot(self.run), journal.state(path)
        journal.copy(path, slot, check=lambda t: journal.state(t) == before)
        return slot, before

    def place(self, opts, rest):
        """mv, cp and ln."""
        flags = []
        for k, v in opts.items():
            if k not in "fivnutT" or (k == "n" and self.cmd == "ln"):
                flags.append(f"-{k}" if len(k) == 1 else f"--{k}" + (f"={v}" if v else ""))
        for src, dst in self.pairs(opts, rest):
            if self.stopped:
                break
            lock = self.lock(os.path.dirname(dst))
            try:
                if why := self.taken(src, dst, opts):  # again, now that nobody else can take the name
                    raise OSError(why)
                self.one(src, dst, flags)
                if "v" in opts:
                    self.say(f"{src} -> {dst}")
            except OSError as e:
                self.fail(str(e))
            finally:
                os.close(lock)

    def one(self, src, dst, flags):
        slot = before = None
        over = os.path.lexists(dst)
        if over:
            if self.cmd == "cp" and os.path.islink(dst):
                if not os.path.exists(dst):
                    raise OSError(f"{dst} is a link to nothing; remove it first")
                dst = os.path.realpath(dst)  # cp writes through a link
            slot, before = self.backup(dst)
        shown = src
        if self.cmd == "ln":  # a symlink's target counts from the link, unless ln works it out (-r)
            shown = os.path.abspath(os.path.join(os.path.dirname(dst) if "-s" in flags and "-r" not in flags else ".", src))
        act = journal.add(self.run, {"mv": "move", "cp": "copy", "ln": "link"}[self.cmd], shown, dst, slot, before)
        size = os.path.getsize(src) if self.cmd == "cp" and os.path.isfile(src) and "--attributes-only" not in flags else 0
        try:
            if self.cmd == "mv":
                journal.move(src, dst, replace=over)
            elif self.cmd == "ln":
                if self.real(*flags, *(["-f"] if over else []), "-T", "--", src, dst) or not os.path.lexists(dst):
                    raise OSError(f"could not link {dst} to {src}")
                if not os.path.exists(dst):
                    self.say(f"note: {dst} points to {os.readlink(dst)}, which doesn't exist")
            elif over:
                if self.real(*flags, "-T", "--", src, dst):
                    raise OSError(f"could not copy {src} to {dst}")
            else:
                journal.copy(src, dst, flags, check=lambda t: not size or os.path.islink(t) or os.path.getsize(t) >= size)
        except journal.Partial as e:
            journal.drop(act)
            journal.other(self.run, f"{e}")
            raise
        except OSError:
            if over and journal.state(dst) != before:  # half replaced: put the old one back
                journal.erase(dst, ours=True)
                journal.copy(slot, dst)
            journal.drop(act)
            raise
        journal.finish(act, journal.state(dst))

    def rm(self, opts, rest):
        if not self.approved:
            raise Refuse("rm needs the user's approval. Use `gio trash` instead, which can be undone")
        for p in rest:
            try:
                src = self.full(p, source=True)
                if not os.path.lexists(src):
                    if "f" not in opts:
                        raise OSError(f"{src} doesn't exist")
                    continue
                folder = os.path.isdir(src) and not os.path.islink(src)
                if folder and not opts.keys() & set("rR") and not ("d" in opts and not os.listdir(src)):
                    raise OSError(f"{src} is a folder; add -r")
                size = 0
                for top, _, names in os.walk(src) if folder else [(os.path.dirname(src), [], [os.path.basename(src)])]:
                    size += sum(os.lstat(os.path.join(top, n)).st_size for n in names)
                before = journal.state(src)
                slot = journal.slot(self.run) if size <= KEEP_DELETED else None
                act = journal.add(self.run, "delete", src, None, slot, before)
                try:
                    journal.move(src, slot) if slot else journal.erase(src)
                except OSError as e:
                    journal.drop(act)
                    if isinstance(e, journal.Partial) or journal.state(src) != before:
                        journal.other(self.run, f"Deleted part of {src}")
                    raise
                journal.finish(act)
            except (OSError, Refuse) as e:
                self.fail(str(e))
            if self.stopped:
                break

    def mkdir(self, opts, rest):
        new = []
        for p in rest:
            p = os.path.abspath(p) if "p" not in opts else os.path.join(os.getcwd(), p)
            while p != "/" and not os.path.lexists(p):
                new.append(self.full(p))
                p = os.path.dirname(p.rstrip("/"))
        self.rc = self.real(*self.argv)
        for p in dict.fromkeys(reversed(new)):
            if os.path.isdir(p):
                # as it was made, empty: what is put inside it, by -p too, has rows of its own
                journal.finish(journal.add(self.run, "mkdir", dst=p), journal.state(p, bare=True))

    def rmdir(self, opts, rest):
        for p in rest:
            while True:
                src = self.full(p)
                try:
                    s = os.lstat(src)
                    os.rmdir(src)
                except OSError as e:
                    if not ("ignore-fail-on-non-empty" in opts and os.path.isdir(src) and os.listdir(src)):
                        self.rc = 1
                        self.say(f"{src}: {e.strerror}")
                    break
                journal.finish(journal.add(self.run, "rmdir", src, before=f"{s.st_mode & 0o7777} {s.st_mtime_ns}"))
                p = os.path.dirname(p.rstrip("/"))
                if "p" not in opts or p in ("", "/"):
                    break

    def edit(self, paths, args, replaces=False):
        """tee, touch and sed -i: journal the files around one call of the real command."""
        todo, paths = [], list(dict.fromkeys(paths))
        if replaces and not self.approved and (there := [p for p in paths if os.path.isfile(p)]):
            raise Refuse(f"{there[0]} already exists. Pick another name, use tee -a to add to it, or {EDITOR}")
        for p in paths:
            if not os.path.lexists(p):
                todo.append((journal.add(self.run, "create", dst=p), p, ""))
            elif self.cmd == "touch":
                s = os.stat(p)
                todo.append((journal.add(self.run, "times", dst=p, before=f"{s.st_atime_ns} {s.st_mtime_ns}"), p,
                             journal.state(p)))
            elif os.path.isfile(p):  # /dev/null and the like need no journal
                try:
                    slot, before = self.backup(p)
                except OSError:  # no copy, no change
                    for act, *_ in todo:
                        journal.drop(act)
                    raise
                todo.append((journal.add(self.run, "create" if replaces else "edit", None, p, slot, before), p, before))
        self.rc = self.real(*args)
        for act, p, before in todo:
            after = journal.state(p)
            if after == before:
                journal.drop(act)
            elif self.cmd == "sed" and self.same(p, act):
                self.say(f"nothing matched in {p}, so it is unchanged")
                journal.drop(act)
            else:
                journal.finish(act, after)
        if self.rc and self.cmd != "touch":
            self.fail("the command failed; check its files")

    def same(self, p, act):
        """sed -i writes a new file even if nothing matched; then put the old date back too."""
        old = next(a["backup"] for a in journal._acts(self.run) if a["id"] == act)
        with open(p, "rb") as f, open(old, "rb") as g:
            while True:
                a, b = f.read(1 << 20), g.read(1 << 20)
                if a != b:
                    return False
                if not a:
                    break
        s = os.stat(old)
        os.utime(p, ns=(s.st_atime_ns, s.st_mtime_ns))
        return True

    def tee(self, opts, rest):
        self.edit([os.path.realpath(p) for p in rest], self.argv, replaces="a" not in opts)

    def touch(self, opts, rest):
        paths = [self.full(p) if "h" in opts else os.path.realpath(p) for p in rest]
        if "h" in opts and any(map(os.path.islink, paths)):
            raise Refuse("Mus can't undo touch -h on a link; leave out -h")
        self.edit([p for p in paths if os.path.lexists(p) or "c" not in opts], self.argv)

    def sed(self, opts, rest):
        if "i" not in opts:  # an argument only looked like -i
            os.execvpe("sed", ["sed", *self.argv], {**os.environ, "PATH": clean_path()})
        if opts["i"]:
            raise Refuse(f"-i{opts['i']} would also write extra files; use plain -i (Mus keeps the old version for undo)")
        files = rest if "e" in opts or "f" in opts else rest[1:]
        if missing := [p for p in files if not os.path.isfile(p)]:
            raise Refuse(f"{missing[0]} is not an existing file. Nothing was edited")
        self.edit([os.path.realpath(p) if "follow-symlinks" in opts else self.full(p) for p in files], self.argv)

    def trash(self, opts, rest):
        for p in rest:
            try:
                if "://" in p:
                    raise OSError(f"use a plain path instead of {p}")
                src = self.full(p, source=True)
                if not os.path.lexists(src):
                    if "f" not in opts:
                        raise OSError(f"{src} doesn't exist")
                    continue
                places = trash_folders(src)
                before = journal.state(src)
                old = {f for top, _ in places for f in names(top)}
                act = journal.add(self.run, "trash", src, before=before)
                rc = self.real("trash", "--", src)
                if os.path.lexists(src):
                    journal.drop(act)
                    raise OSError(f"could not move {src} to the Trash")
                for info, text, there in found(places, old, src):
                    if journal.state(there) == before:
                        journal.finish(act, before, dst=there, backup=info, note=text)
                        break
                else:
                    journal.drop(act)
                    journal.other(self.run, f"Moved {src} to the Trash (restore it from there)")
                self.rc = self.rc or rc
            except (OSError, Refuse) as e:
                self.fail(str(e))
            if self.stopped:
                break

    def sudo(self):
        if not self.approved:
            raise Refuse("sudo needs the user's approval; write it plainly in the script")
        words = [a for a in self.argv if not a.startswith("-")]
        # a shell line can hold a password; the script itself is shown elsewhere
        hidden = re.search(r"(^|[\s/])(ba|da|z)?sh(\s|$)|-[cS](\s|$)|pass|secret|token|key", " ".join(self.argv), re.I)
        text = os.path.basename(words[0]) if hidden and words else " ".join(self.argv)[:200]
        act = journal.add(self.run, "other", note=f"Still running or cut off as root: {journal.show(text)}")
        self.rc = journal.tool("sudo", "-A", *self.argv)
        journal.finish(act, note=journal.show(f"Ran as root: {text}" + (f" (failed, exit {self.rc})" if self.rc else "")))

    def main(self):
        if self.cmd == "sudo":
            return self.sudo()
        if self.cmd == "secret-tool":
            if not self.approved:
                raise Refuse("reading saved passwords needs the user's approval")
            self.rc = self.real(*self.argv)
            return
        if self.cmd == "gio":
            self.cmd, self.argv = "trash", self.argv[1:]
            if self.argv and self.argv[0] in ("--empty", "--list", "--restore"):
                if self.argv[0] != "--list" and not self.approved:
                    raise Refuse(f"gio trash {self.argv[0]} needs the user's approval")
                self.rc = self.real("trash", *self.argv)
                if self.argv[0] != "--list":
                    journal.other(self.run, f"Ran gio trash {self.argv[0]}")
                return
        if {"--help", "--version"} & set(self.argv):
            self.rc = self.real(*self.argv)
            return
        opts, rest = self.parse()
        if not rest and self.cmd != "tee" and not (self.cmd == "rm" and "f" in opts):
            raise Refuse("no path given")
        (self.place if self.cmd in ("mv", "cp", "ln") else getattr(self, self.cmd))(opts, rest)


def clean_path():
    return ":".join(d for d in os.environ.get("PATH", "").split(":") if d != os.environ.get("MUS_SHIMS"))


def trash_folders(src):
    """[(trash folder, what relative paths in it start from)] where gio may put this file."""
    home = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "Trash")
    top = os.path.dirname(src)
    while not os.path.ismount(top):
        top = os.path.dirname(top)
    uid = os.getuid()
    return [(home, "/"), (os.path.join(top, ".Trash", str(uid)), top), (os.path.join(top, f".Trash-{uid}"), top)]


def names(folder):
    try:
        return [os.path.join(folder, "info", n) for n in os.listdir(os.path.join(folder, "info"))]
    except OSError:
        return []


def found(places, old, src):
    """New trash entries that say they came from src: (info file, its text, the trashed file)."""
    for folder, base in places:
        for info in names(folder):
            if info in old or not info.endswith(".trashinfo"):
                continue
            with open(info, encoding="utf-8", errors="surrogateescape") as f:
                text = f.read()
            line = re.search(r"^Path=(.*)$", text, re.M)
            raw = re.sub(rb"%([0-9A-Fa-f]{2})", lambda m: bytes([int(m[1], 16)]), os.fsencode(line[1])) if line else b""
            came = os.path.join(base, os.fsdecode(raw))
            if os.path.join(os.path.realpath(os.path.dirname(came)), os.path.basename(came)) == src:
                yield info, text, os.path.join(folder, "files", os.path.basename(info)[:-len(".trashinfo")])


def main(cmd, argv):
    journal.DB = os.environ["MUS_JOURNAL"]
    shim = None
    try:
        shim = Shim(cmd, argv)
        shim.main()
    except Refuse as e:
        shim.fail(str(e))
    except (OSError, sqlite3.Error) as e:  # no journal, no action
        print(f"mus: {cmd}: {journal.show(str(e))}", file=sys.stderr)
        return 1
    return 143 if shim.stopped else shim.rc if shim.rc >= 0 else 128 - shim.rc
