"""mus command line: prompts, chats and undo, the daemon the popup talks to, setup and memory."""
import argparse
import getpass
import json
import os
import re
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import agent, config, context, graph, journal, memory

MAX_REQUEST = 1 << 20
SOCK = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "mus.sock"
EXT_UUID = "mus@rirzoo"
EXT_SRC = Path(__file__).resolve().parent.parent / "extension" / EXT_UUID
UNIT = Path.home() / ".config/systemd/user/mus.service"


# --- daemon ------------------------------------------------------------------

class Handler(socketserver.StreamRequestHandler):
    timeout = 30  # a client that stops reading loses its connection; its run goes on and can be watched again

    def handle(self):
        try:
            line = self.rfile.readline(MAX_REQUEST + 1)
            if len(line) > MAX_REQUEST:
                raise ValueError
            req = json.loads(line)
        except (ValueError, RecursionError):
            req = None  # answered with an error event
        except OSError:
            return
        gone = select.poll()
        gone.register(self.connection, 0)  # reports only a hang-up, not a client that is done writing
        try:
            for ev in agent.handle(req):
                if ev is not None:
                    self.wfile.write(json.dumps(ev).encode() + b"\n")
                elif gone.poll(0):
                    return
        except OSError:  # the client went away
            pass


def cmd_serve(a):
    graph.recover()
    journal.prune()
    SOCK.unlink(missing_ok=True)
    socketserver.ThreadingUnixStreamServer.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        with socketserver.ThreadingUnixStreamServer(str(SOCK), Handler) as srv:
            os.chmod(SOCK, 0o600)
            print(f"mus: listening on {SOCK}", file=sys.stderr)
            # remembered answers work while the model libraries (about 2 s) are still loading
            threading.Thread(target=agent.preload, daemon=True).start()
            srv.serve_forever()
    finally:
        agent.shutdown()


# --- client --------------------------------------------------------------------

def request(req):
    """Send one request to the daemon and yield its events; without a daemon, do the work in this process."""
    try:
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(SOCK))
    except OSError:
        s.close()
        yield from (ev for ev in agent.handle(req) if ev is not None)
        return
    with s, s.makefile("rb") as r:
        s.sendall(json.dumps(req).encode() + b"\n")
        for line in r:
            yield json.loads(line)


def plain(text):
    """Safe to print: file names, scripts and mail can carry escape codes that would hide or fake what is on screen."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", lambda m: f"\\x{ord(m[0]):02x}",
                  str(text))


def err(text, color=""):
    text = plain(text)
    print(f"\033[{color}m{text}\033[0m" if color else text, file=sys.stderr, flush=True)


def tty_approve(ev):
    err("\nMus wants to run this script:", "33")
    for reason in ev["reasons"]:
        err(f"  - {reason}", "33")
    if mail := ev.get("mail"):
        for k in ("account", "to", "cc", "bcc", "subject", "files"):
            if v := mail.get(k):
                err(f"  {k}: {', '.join(map(str, v)) if isinstance(v, list) else v}")
        err(f"\n{mail.get('body', '')}\n")
    for path in ev.get("files") or []:
        err(f"  deletes {plain(path)}", "33")
    if ev.get("sure") is False:
        err("  Mus can't tell exactly which files this deletes", "33")
    err(ev["cmd"])
    try:
        return input("run it? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def show(ev):
    kind = ev["t"]
    if kind == "text":
        print(plain(ev["v"]), end="", flush=True)
    elif kind == "plan":
        err("".join(f"\n  {i}. {step}" for i, step in enumerate(ev["steps"], 1)), "2")
    elif kind == "run":
        lines = ev["cmd"].strip().splitlines() or [""]
        err(f"$ {ev.get('why') or lines[0]}" + (f"  ({len(lines)} lines)" if len(lines) > 1 else ""), "2")
    elif kind == "receipt":
        for item in ev["items"]:
            err(f"  {item['text']}" + ("" if item.get("undoable") else "  (can't be undone)"))
        for problem in ev["problems"]:
            err(f"  ! {problem}", "31")
        if ev["undoable"]:
            err(f"  undo: mus undo {ev['run']}", "2")
    elif kind == "wait" and ev.get("v"):  # why it's slow: network, model, quota or a retry
        err(f"… {ev['v']}", "2")
    elif kind == "note":
        err(f"  worth remembering? add to {context.NOTES}: {ev['line']}", "2")
    elif kind == "done":
        print(("⚡ " if ev.get("cached") else "") + plain(ev["v"]) if ev.get("v") else "")
    elif kind == "ask":
        print(f"\n{plain(ev['v'])}")
        err('  answer with: mus -c "..."', "2")
    elif kind == "stopped":
        err("\nmus: stopped")
    elif kind == "error":
        err(f"\nmus: {ev['v']}")


def cmd_ask(a):
    tty = sys.stdin.isatty()
    chat, failed, receipts = None, False, set()
    if a.cont:
        latest = next(request({"op": "chats", "limit": 1}))
        if not latest.get("v"):
            sys.exit("mus: no chat to continue")
        chat = latest["v"][0]["id"]
    events = request({"op": "ask", "prompt": " ".join(a.prompt), "chat": chat, "fresh": a.fresh, "interactive": tty})
    while True:
        try:
            for ev in events:
                if ev["t"] == "chat":
                    chat = ev["id"]
                if ev["t"] == "receipt":
                    if ev["run"] in receipts:  # watching after Ctrl+C replays the ones already printed
                        continue
                    receipts.add(ev["run"])
                failed |= ev["t"] in ("error", "stopped")
                print(json.dumps(ev), flush=True) if a.json else show(ev)
                if ev["t"] == "approve":
                    yes = tty_approve(ev)
                    for got in request({"op": "answer", "chat": chat, "approval": ev["approval"], "approve": yes}):
                        if got["t"] == "error":
                            show(got)
            return int(failed)
        except KeyboardInterrupt:  # stop the run, then stay for its receipt; the broken stream is picked up with watch
            if chat is None or failed:
                raise
            failed = True
            list(request({"op": "stop", "chat": chat}))
            events = (ev for ev in request({"op": "watch", "chat": chat})
                      if ev["t"] in ("receipt", "stopped", "error", "done"))


def cmd_chats(a):
    for c in next(request({"op": "chats"}))["v"]:
        print(f"{time.strftime('%d %b %H:%M', time.localtime(c['updated']))}  {c['state']:8}  {plain(c['title'])}")


def cmd_undo(a):
    run = a.run
    if run is None:
        if not (row := graph.find_run()):
            sys.exit("mus: nothing to undo")
        run = row[0]
    ev = next(request({"op": "undo", "run": run}))
    print(plain(ev["v"]))
    return int(not ev.get("ok"))


def cmd_settings(a):
    return subprocess.run(["gnome-extensions", "prefs", EXT_UUID]).returncode


# --- housekeeping --------------------------------------------------------------

def cmd_refresh(a):
    text = context.refresh()
    print(f"snapshot rebuilt: {len(text)} chars (~{len(text) // 4} tokens) in {context.CACHE}")


def cmd_memory(a):
    if a.clear:
        memory.forget()
        return print("memory cleared")
    if a.forget is not None:
        memory.forget(a.forget)
        return print(f"forgot {a.forget}")
    for rowid, hits, prompt, answer in memory.rows():
        print(f"{rowid:4} {hits:3}x  {prompt[:50]:50}  {answer.splitlines()[0][:60]}")


def has_sudo_password():
    return subprocess.run(["secret-tool", "lookup", "service", "mus", "key", "sudo"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def run(*cmd):
    print("  $", " ".join(cmd))
    subprocess.run(cmd, check=False)


def cmd_setup(a):
    context.migrate()  # notes.md and prefs.md got new names
    if not shutil.which("secret-tool"):
        sys.exit("mus: secret-tool not found; install libsecret (Fedora) or libsecret-tools (Ubuntu)")
    print("1. Gemini API keys (https://aistudio.google.com/apikey); with several, Mus moves on before one runs out")
    if config.locked("gemini"):
        sys.exit("mus: your keyring is locked, so the stored keys can't be read; unlock it and run setup again")
    have = config.keys("gemini")
    n = input(f"  {len(have)} stored. How many keys will you enter? (Enter keeps them) " if have
              else "  How many keys do you have? (Enter to skip) ").strip()
    if n.isdigit() and int(n) > 0:
        keys = [k for i in range(int(n)) if (k := getpass.getpass(f"  key {i + 1} of {n}: ").strip())]
        if keys:  # replaces the stored set, so include keys you already had
            config.set_keys("gemini", keys)
            print(f"  stored {len(keys)} key(s)")
    print("  For Anthropic, OpenAI, OpenRouter or a local model, run `mus settings` once the popup is installed.")

    print("2. sudo password for one-tap approvals")
    if has_sudo_password():
        print("  already set")
    elif pw := getpass.getpass("  sudo password (Enter to skip): "):
        ok = subprocess.run(["sudo", "-k", "-S", "-p", "", "true"], input=pw + "\n", text=True,
                            capture_output=True).returncode == 0
        if ok:
            subprocess.run(["secret-tool", "store", "--label", "mus sudo password", "service", "mus", "key", "sudo"],
                           input=pw, text=True, check=True)
        else:
            print("  sudo rejected that password; skipped")

    print("3. how Mus answers (Enter skips a question; edit ~/.config/mus/personality.md any time)")
    old = context.PREFS.read_text().strip() if context.PREFS.exists() else ""
    if not old or input("  " + old.replace("\n", "\n  ") + "\n  change these? [y/N] ").strip().lower() == "y":
        qs = (("Length", "short = 1-2 lines, normal, detailed = up to 6"), ("Tone", "plain, friendly, playful"),
              ("Language", "e.g. English, Hindi"), ("Anything else", "e.g. call me R, I use fish, prefer flatpak"))
        prefs = [f"- {q}: {v}" for q, hint in qs if (v := input(f"  {q} ({hint}): ").strip())]
        context.PREFS.parent.mkdir(parents=True, exist_ok=True)
        if prefs:
            context.PREFS.write_text("\n".join(prefs) + "\n")
        else:
            context.PREFS.unlink(missing_ok=True)

    print("4. daemon (systemd user service)")
    UNIT.parent.mkdir(parents=True, exist_ok=True)
    UNIT.write_text(f"[Unit]\nDescription=Mus errand daemon\n\n[Service]\nExecStart={sys.executable} -m mus serve\n"
                    f"Environment=PYTHONPATH={Path(__file__).resolve().parent.parent}\nRestart=on-failure\nKillMode=process\n\n"
                    "[Install]\nWantedBy=default.target\n")
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "--now", "mus")
    run("systemctl", "--user", "restart", "mus")

    print("5. popup (GNOME Shell extension)")
    run("glib-compile-schemas", str(EXT_SRC / "schemas"))
    dest = Path.home() / ".local/share/gnome-shell/extensions" / EXT_UUID
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        dest.symlink_to(EXT_SRC)
    enabled = subprocess.run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"], capture_output=True,
                             text=True).stdout.strip()
    if EXT_UUID not in enabled:
        items = [] if enabled.startswith("@as") else json.loads(enabled.replace("'", '"'))
        run("gsettings", "set", "org.gnome.shell", "enabled-extensions", json.dumps(items + [EXT_UUID]))
    # Super+M is a duplicate of Super+V for the notification list; hand it to the mouse
    run("gsettings", "set", "org.gnome.shell.keybindings", "toggle-message-tray", "['<Super>v']")
    print("\ndone. Log out and back in once so GNOME loads the extension, then press Super+M.")


def main():
    argv = sys.argv[1:]
    p = argparse.ArgumentParser(prog="mus",
                                description="desktop assistant: mus \"move a.jpg from Downloads to tools\"",
                                epilog="also: mus chats, undo, settings, memory, refresh, setup, serve")
    if argv and argv[0] in ("serve", "setup", "refresh", "memory", "chats", "undo", "settings"):
        sub = p.add_subparsers(dest="cmd", required=True)
        sub.add_parser("serve", help="run the daemon the popup talks to").set_defaults(fn=cmd_serve)
        sub.add_parser("setup", help="store keys, install the daemon and the popup").set_defaults(fn=cmd_setup)
        sub.add_parser("refresh", help="rebuild the machine snapshot").set_defaults(fn=cmd_refresh)
        sub.add_parser("chats", help="list past chats, newest first").set_defaults(fn=cmd_chats)
        sub.add_parser("settings", help="open the settings window").set_defaults(fn=cmd_settings)
        u = sub.add_parser("undo", help="undo a run's file changes; the latest one by default")
        u.add_argument("run", nargs="?", metavar="RUN")
        u.set_defaults(fn=cmd_undo)
        m = sub.add_parser("memory", help="list remembered answers")
        m.add_argument("--forget", type=int, metavar="ID")
        m.add_argument("--clear", action="store_true")
        m.set_defaults(fn=cmd_memory)
    else:
        p.add_argument("prompt", nargs="+")
        p.add_argument("-c", dest="cont", action="store_true", help="continue the latest chat")
        p.add_argument("--fresh", action="store_true", help="skip memory and ask again")
        p.add_argument("--json", action="store_true", help="print raw events, one JSON object per line")
        p.set_defaults(fn=cmd_ask)
    a = p.parse_args(argv)
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        return 130
