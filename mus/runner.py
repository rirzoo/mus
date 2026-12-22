"""Runs the model's scripts: what needs asking first, the wrappers around file commands, output, stop and timeout.

File commands in the script go through mus/shims, which refuse unsafe moves and overwrites and journal the rest. That
holds in nested bash and sh, find -exec and xargs. Other programs the script starts (make, Python, apps) are left alone."""
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import journal

OUT_LIMIT = 4000
OUT_FILE_MAX = 64 << 20  # a runaway command must not fill the disk
NAMED_MAX, NAMED_SIZE = 40, 20 << 20  # files a script names that are copied before it runs: how many, how big each
GRACE = 5  # seconds between asking a script to end and killing it: time for a half-done copy to be cleared away
HERE = Path(__file__).parent
ASKPASS = HERE / "askpass.sh"
SHIMS = Path(journal.SHIMS)

_FILE = r"(mv|cp|rm|mkdir|ln|tee|sed|touch|rmdir|gio)"
_ARGS = r"[^\n;|&]*"  # the rest of the same command
_W = r"(?<![\w.-])"  # a word of its own: not --rm or a.rm
_E = r"(?![\w.-])"
_SH = r"(ba|da|z|k)?sh"
# (pattern, reason, lasting): lasting means the journal can't undo it, and has no better entry for it. Checked against
# the script as written and with quotes and backslashes taken out, so r\m or "rm" is still seen.
RISKS = [(re.compile(p, re.M), reason, lasting) for p, reason, lasting in (
    (rf"{_W}(sudo|su){_E}", "runs a command as root", False),
    (rf"{_W}(pkexec|doas|run0){_E}", "runs a command as root", True),
    (rf"{_W}rm{_E}", "deletes files", False),
    (rf"{_W}(shred|unlink){_E}|\bfind\b{_ARGS}\s-delete\b|\brsync\b{_ARGS}\s--(delete|remove-source)"
     r"|\bshutil\.rmtree\b|\bos\.(remove|unlink|rmdir|removedirs)\b|\.unlink\(", "deletes files for good", True),
    (r"\bgio\s+trash\b" + _ARGS + r"\s--empty\b|\btrash-empty\b", "empties the Trash", False),
    (rf"{_W}(wipefs|mkfs(\.\w+)?|fdisk|parted|sfdisk|sgdisk){_E}|\bdd\b[^\n]*\bof=|>\s*/dev/(sd|nvme|vd|mmc)",
     "writes straight to a disk or file", True),
    (r"\b(chmod|chown)\s+-R\b[^\n]*\s/(\s|$)", "changes permissions on the whole system", True),
    (rf"{_W}(mv|cp|ln)\s({_ARGS}\s)?(-[a-zA-Z]*f|--force\b|--remove-destination\b)", "may replace existing files", False),
    (r">\||\bset\s+\+C\b|\+o\s+noclobber|\btruncate\b|\bunzip\b" + _ARGS + r"\s-\w*o", "may replace a file's contents", True),
    (r"\bgit\b" + _ARGS + r"\s(reset\b" + _ARGS + r"--hard|clean\s+(?!-\w*n|--dry-run)|(checkout|switch)\s+(" + _ARGS + r"\s)?(--|\.|-f|--force|--discard-changes)(\s|$)"
     r"|restore\s|stash\s+(drop|clear)|branch\s" + _ARGS + r"-D\b)", "throws away changes in a git folder", True),
    (r"\bgit\b" + _ARGS + r"\spush\b" + _ARGS + r"\s(-\w*f\b|--force|--mirror|--delete|\+\w)", "rewrites a git remote", True),
    (rf"\b(curl|wget)\b[^\n]*\|\s*(\S*/|sudo\s+|env\s+)?({_SH}|python3?|perl)\b"
     rf"|({_SH}|eval|source|\.)\s+[^\n;]*[<$]\([^\n)]*\b(curl|wget)\b|\b(curl|wget)\b[\s\S]*(chmod\s+\S*x|{_W}{_SH}\s+[^-\s])",
     "runs code from the internet", True),
    (rf"\|\s*(\S*/)?{_SH}\s*(-s\b|-\s|$|[;&|)])", "runs generated text as commands", True),
    (r"\b(kill|pkill|killall)\b" + _ARGS + r"\s-+(9|s\s*(SIG)?KILL|(SIG)?KILL|signal[=\s](SIG)?(KILL|9))\b"
     r"|\bkill\b" + _ARGS + r"\s-1(\s|$)|\bpkill\b" + _ARGS + r"\s-[uU]\b|\bkillall5\b|\bloginctl\s+(kill|terminate)",
     "force-quits programs, which may lose unsaved work", True),
    (rf"\bsystemctl\b{_ARGS}\s(poweroff|reboot|halt|kexec)\b|{_W}(poweroff|reboot|shutdown|halt){_E}"
     r"|\bgnome-session-quit\b", "shuts down, restarts or logs out", True),
    (r"\bcrontab\b" + _ARGS + r"\s-\w*r", "deletes your scheduled jobs", True),
    (r"\bdconf\s+reset\b" + _ARGS + r"\s-f|\bgsettings\s+reset-recursively\b", "resets settings", True),
    (r"\bsecret-tool\b|SUDO_ASKPASS|\baskpass\b|org\.freedesktop\.secrets|\bsecretstorage\b|\bkeyring\s+get\b|\bimport\s+keyring\b",
     "can read saved passwords", False),
    # ways around the wrappers
    (rf"(^|[\s;|&(`=])\S*/({_FILE}|sudo){_E}|\\{_FILE}{_E}|\bcommand\s+(-p\s+)?(\S*/)?{_FILE}{_E}"
     rf"|\b(env|busybox|toybox)\b{_ARGS}\s(\S*/)?{_FILE}{_E}|\benv\s+(-\s|-\w*[iu]|--ignore|--unset)|\b(busybox|toybox)\s+{_SH}{_E}"
     rf"|\bsetsid\s+(-\S+\s+)*(\S*/)?({_FILE}|{_SH}){_E}|\bMUS_\w+|\bBASH_ENV\b|\bunset\s+{_ARGS}\bPATH\b"
     r"|\bPATH=(?![\"']?(\$\{?PATH|(\$\{?HOME|~|/home/)[^\n;]*\$\{?PATH))", "skips the checks that keep files safe", True),
)]
_SAFE = re.compile(r"^\s*#!.*$|\bcommand\s+-[vV]\b", re.M)  # the first line of a script it writes; looking a command up


def _found(script):
    script = _SAFE.sub("", script.replace("\\\n", " "))
    bare = re.sub(r"[\\\"']", "", script)
    return [(reason, lasting) for p, reason, lasting in RISKS if p.search(script) or p.search(bare)]


def risks(script, gates=()):
    """Plain-word reasons this script must be approved first; empty means it may run now.

    `gates` is extra (regex, reason) pairs from skills. They can only add reasons."""
    # gates see the script exactly as written; re.search takes compiled patterns and strings
    return list(dict.fromkeys([r for r, _ in _found(script)] + [r for p, r in gates if re.search(p, script)]))


def _signal(sid, sig):
    """Signal everything in the script's session. Its process group is not enough: `timeout` starts one of its own.

    Returns how many processes are left."""
    n = 0
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.getsid(int(pid)) == sid and Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2][0] != "Z":
                n += 1
                os.kill(int(pid), sig)
        except (OSError, ValueError):  # ended meanwhile, or runs as root and can't be signalled
            pass
    return n


def _end(proc):
    _signal(proc.pid, signal.SIGTERM)
    until = time.monotonic() + GRACE
    while time.monotonic() < until and _signal(proc.pid, 0):
        time.sleep(0.05)
        proc.poll()
    if proc.poll() is None or _signal(proc.pid, 0):
        _signal(proc.pid, signal.SIGKILL)
    proc.wait()


def _tail(fd, n):
    size = os.fstat(fd).st_size
    return os.pread(fd, n, max(0, size - n)).decode(errors="replace")  # pread: the script shares this file's position


_PATHS = [re.compile(p) for p in (
    r'"((?:~|\$HOME|\$\{HOME\})?/[^"\n]+)"', r"'((?:~|\$HOME|\$\{HOME\})?/[^'\n]+)'",
    r"((?:~|\$HOME|\$\{HOME\})?/(?:\\.|[^\s\"'`;|&<>()$*?\\])+)")]
_CD = re.compile(r"\bcd\s+(\"[^\"\n]+\"|'[^'\n]+'|[^\s;&|]+)")
_NAME = re.compile(r"(?<![\w./~-])[\w-][\w.-]*\.\w+(?![\w/])")


def _named(script):
    """The files a script names: full paths anywhere in it, and plain names in ~ or a folder it changes to."""
    home = str(Path.home())

    def full(p):
        return re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/|$)", lambda m: home, re.sub(r"\\(.)", r"\1", p.strip("\"'")))
    paths = [full(p) for rx in _PATHS for p in rx.findall(script)]
    folders = [f for f in [home, *map(full, _CD.findall(script))] if f.startswith("/")]
    paths += [os.path.join(f, n) for f in folders for n in _NAME.findall(script)]
    real = dict.fromkeys(os.path.realpath(p) for p in paths if len(p) < 4000 and "\0" not in p)
    mine = os.path.dirname(os.path.realpath(journal.DB))
    return [p for p in real if not journal.under(p, mine) and not p.startswith(("/dev/", "/proc/", "/sys/"))][:NAMED_MAX]


def _look(script, run_id):
    """{path: (its state, a copy or None)} for the files this script names, taken before it runs."""
    seen = {}
    for p in _named(script):
        slot, was = None, "" if not os.path.lexists(p) else None
        if was is None:
            if not os.path.isfile(p) or not os.access(p, os.R_OK | os.W_OK):
                continue
            was = journal.state(p)
            if os.path.getsize(p) <= NAMED_SIZE:
                try:
                    slot = journal.slot(run_id)
                    journal.copy(p, slot)
                except OSError:
                    slot = None
        seen[p] = (was, slot)
    return seen


def _compare(seen, run_id):
    """Journal what other programs in the script did to the files it names: Python, an editor, > and >>."""
    # ponytail: a file both edited by a program and moved by a wrapper has only the move here
    acts = journal._acts(run_id)
    known = {p for a in acts for p in (a["src"], a["dst"]) if p}
    trees = {p for a in acts if a["kind"] != "mkdir" for p in (a["src"], a["dst"]) if p}  # went along with a folder
    for p, (was, slot) in seen.items():
        now = journal.state(p)
        used = False
        if now != was and p not in known and not trees.intersection(journal._above(p)) and not os.path.isdir(p):
            if was and not slot:
                journal.other(run_id, f"{'Changed' if now else 'Deleted'} {p}, which was too big to keep a copy of")
            elif now:
                journal.finish(journal.add(run_id, "edit" if was else "create", None, p, slot, was), now)
                used = True
            else:
                journal.finish(journal.add(run_id, "delete", p, None, slot, was))
                used = True
        if slot and not used and os.path.lexists(slot):
            os.unlink(slot)


def _env(run_id, approved):
    broken = [n for n in ("mv", "cp", "rm", "sudo") if not os.access(SHIMS / n, os.X_OK)]
    if broken:  # bash would silently use the real command
        raise RuntimeError(f"Mus is not installed properly: {SHIMS / broken[0]} can't be run")
    env = {k: v for k, v in os.environ.items() if not k.startswith("MUS_") and k != "SUDO_ASKPASS"}
    # MUS_SID stays unset: the script's own bash fills it in from bash_env
    env.update(PATH=f"{SHIMS}:{env.get('PATH') or '/usr/local/bin:/usr/bin:/bin'}", BASH_ENV=str(SHIMS / "bash_env"),
               MUS_SHIMS=str(SHIMS), MUS_RUN=run_id, MUS_JOURNAL=str(journal.DB), MUS_PYTHON=sys.executable)
    if approved:
        env["SUDO_ASKPASS"] = str(ASKPASS)
    return env


def run(script, run_id, approved=False, on_line=None, stop=None, timeout=600):
    """Run one script in bash from ~. Returns (exit code, output kept for the model).

    File commands go through the journal under run_id. Overwrites and sudo work only if approved.
    on_line(text) gets the latest output line, at most twice a second. stop is a threading.Event: once set, the
    script's whole process group ends and the exit code is 130. A timeout gives 124. Apps it launched stay open.

    An app stays open after stop or timeout if it was started with setsid, gtk-launch, gio open or xdg-open. A command
    already running as root can't be ended from here."""
    if stop and stop.is_set():
        return 130, "(stopped before it started)"
    env = _env(run_id, approved)
    journal.allow(run_id, approved)
    if approved:
        for reason in dict.fromkeys(r for r, lasting in _found(script) if lasting):
            journal.other(run_id, f"You allowed a script that {reason}; Mus can't undo that part")
    seen = _look(script, run_id)
    # a file, not a pipe: a GUI app that inherits stdout must not keep us waiting. Append mode, so it can be emptied.
    with tempfile.TemporaryFile("a+b") as f:
        proc = subprocess.Popen(["bash", "-c", script], cwd=Path.home(), env=env, stdin=subprocess.DEVNULL, stdout=f,
                                stderr=subprocess.STDOUT, start_new_session=True)
        end, rc, note, shown, told = time.monotonic() + timeout, None, "", "", 0.0
        try:
            while rc is None:
                try:
                    rc = proc.wait(0.05)
                    break
                except subprocess.TimeoutExpired:
                    pass
                now = time.monotonic()
                if stop and stop.is_set():
                    rc, note = 130, "(stopped)"
                elif now > end:
                    rc, note = 124, f"(timed out after {timeout:g}s)"
                elif os.fstat(f.fileno()).st_size > OUT_FILE_MAX:
                    os.ftruncate(f.fileno(), 0)
                if on_line and now - told >= 0.5:
                    lines = [x.strip() for x in re.split(r"[\r\n]+", _tail(f.fileno(), 2000)) if x.strip()]
                    if lines and lines[-1] != shown:
                        shown, told = lines[-1], now
                        on_line(shown)
        finally:
            if note or rc is None:  # rc is None: on_line raised, so nobody is left to watch the script
                _end(proc)
            _compare(seen, run_id)
        size = os.fstat(f.fileno()).st_size
        out = _tail(f.fileno(), OUT_LIMIT * 4)
    if size > OUT_LIMIT * 4 or len(out) > OUT_LIMIT:
        out = "...(truncated)\n" + out[-OUT_LIMIT:]
    if note:
        out += ("\n" if out and not out.endswith("\n") else "") + note
    return rc, out
