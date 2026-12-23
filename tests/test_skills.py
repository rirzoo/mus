"""Offline checks for skills: reading them, their approvals and the mail preview. python3 tests/test_skills.py"""
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ.update(HOME=str(ROOT), XDG_CONFIG_HOME=str(ROOT / "config"), PATH=f"{ROOT}/bin")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mus import config, skills  # noqa: E402

OFF = []
config.load = lambda: {"skills_off": OFF}
assert skills.USER == ROOT / "config/mus/skills"
HOMER = ROOT / "bin/homer"
HOMER.parent.mkdir()
WARNED = []
logging.getLogger("mus").addHandler(type("H", (logging.Handler,), {"emit": lambda self,
r: WARNED.append(r.getMessage())})())


def install(on=True):
    HOMER.write_text("#!/bin/sh\nexit 1\n") if on else HOMER.unlink(missing_ok=True)
    HOMER.chmod(0o755) if on else None


def user(name, text):
    f = skills.USER / name / "SKILL.md"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    return f


def clear():
    import shutil
    shutil.rmtree(skills.USER, ignore_errors=True)
    OFF.clear()
    WARNED.clear()
    install()


def reasons(script):
    return [why for rx, why in skills.gates() if re.search(rx, script)]


def test_homer_only_with_its_command():
    clear()
    install(False)
    assert skills.listing() == "" and skills.load("homer") is None
    assert [(s["name"], s["enabled"], s["available"], s["source"]) for s in skills.every()] == [("homer", True, False,
            "bundled")]
    install()
    assert skills.listing().startswith("- homer: ") and "\n" not in skills.listing()
    assert skills.load("homer").startswith("`homer` is") and "needs: homer" not in skills.load("homer")
    OFF.append("homer")
    assert skills.listing() == "" and skills.load("homer") is None and not skills.every()[0]["enabled"]
    assert reasons("homer send --to a@b.c")  # switching the skill off doesn't make sending silent
    assert skills.load("../homer") is None and skills.load("nope") is None


def test_gates_catch_spellings():
    clear()
    for s in ("homer send --to a@b.c -s x -b y", "/home/me/.local/bin/homer send --to a", "~/.local/bin/homer  \t send",
              "homer \\\n  send --to a", "homer --verbose -c 'my conf' send --to a", "FOO=1 BAR=2 homer send",
              "env X=1 homer send",
              "x=$(homer send --to a)", "x=`homer send --to a`", "true && homer send", "true;homer send",
              "echo hi | homer send",
              "(homer send)", '"homer" "send" --to a', "\\homer send", "python3 -m homer send", "homer reply 5 -b hi",
              "homer reply --all 5", "homer forward 5 --to a", "bash -c 'homer send --to a'", "$HOMER send --to a",
              '"${HOMER}" send', "$(command -v homer) send", "subprocess.run(['homer', 'send', '--to', x])",
              "timeout 5 homer send", "while read a; do homer send --to $a; done"):
        assert any("email" in r for r in reasons(s)), s
    for s in ("homer $cmd --to a", 'homer "$@"', "H=homer; $H send", "H=$(which homer)\n$H send", "alias h=homer",
              "H=~/bin/homer\n$H x",
              "echo send | xargs homer", "homer `echo send`"):
        assert "runs `homer` in a way Mus can't check" in reasons(s), s
    for s in ("homer move 5 --to Work", "homer rmdir Old", "homer rules add --from a --delete",
              "homer rules -a work rm 5",
              "homer rules edit 5 --read", "homer rules --account=work \\\n add --forward a"):
        assert reasons(s), s
    for s in ("homer list -n 5", "homer list --search 'FROM \"send\"'", "homer read 5 --save ~/x", "homer rules",
              "homer rules list",
              "homer folders", "homer mark read 5 6", "homer mkdir Work", "command -v homer >/dev/null && homer list",
              "ls ~/homer; echo send", "homers send", "myhomer send", "homer sender"):
        assert not reasons(s), s


def test_gates_stay_quick():
    clear()
    t = time.time()
    assert not reasons("homer -x " * 2000)
    assert time.time() - t < 3


def test_drafts_need_no_approval_unless_something_else_sends():
    clear()
    for s in ("homer send --draft --to a -s 'x' <<'E'\nhi\nE", "homer send --to a@b.c --draft -s \"x\"",
              "homer reply --draft 5 -b x",
              "homer reply 5 \\\n --draft", "homer forward --draft 5 --to a", "homer send --draft; ls"):
        assert not reasons(s), s
    for s in ("homer send --draft --to a; homer send --to a", "homer send --to a && homer send --draft --to a",
              "homer send --to a -s '--draft'", "homer send --to a -s 'x --draft y'", "homer send --to a # --draft",
              "homer send --to a <<E\n --draft\nE", "homer send --to a\n --draft", "homer send --to a; echo --draft",
              "homer send --to a --drafty", "homer send --to a \\\n--draft\\\nx", "homer send --to a\\\n--draft",
              "homer send -b=--draft --to a", "homer reply -- --draft", "bash -c 'homer send --to a' --draft",
              'bash -c "homer send --to a" " --draft "', "homer send $x --draft"):
        assert reasons(s), s


def test_broken_skills_are_skipped():
    clear()
    good = "---\nname: x\ndescription: Does x\n---\nBody\n"
    user("ok", good)
    user("Bad Name", good)
    user("nohead", "just text")
    user("nodesc", "---\nname: x\n---\nBody")
    user("noend", "---\ndescription: x\nBody")
    user("badask", "---\ndescription: x\nask:\n  - deploy everything\n---\nBody")
    user("twice", "---\ndescription: x\nask:\n  - a b: c\nask:\n  - d e: f\n---\nBody")
    user("badneeds", "---\ndescription: x\nneeds: a; rm b\n---\nBody")
    user("huge", good + "x" * skills.MAX_SIZE)
    user("binary", "").write_bytes(b"---\ndescription: \xff\xfe\n---\nBody")
    (skills.USER / "empty").mkdir()
    (skills.USER / "folder/SKILL.md").mkdir(parents=True)
    assert [s["name"] for s in skills.every()] == ["homer", "ok"]
    assert len(WARNED) == 10, WARNED
    skills.every()
    assert len(WARNED) == 11, WARNED  # only the unreadable one warns again; the rest are remembered until they change
    read = skills._read

    def busy(folder):
        raise OSError("too many open files")
    skills._read = busy
    try:
        user("ok", good + "more")
        assert skills.load("ok") == "Body"  # a passing read error keeps the last good version
    finally:
        skills._read = read
    assert skills.load("ok") == "Body\nmore"
    user("nodesc", "---\ndescription: >\n  Two\n  lines\n---\nBody")
    assert "- nodesc: Two lines" in skills.listing()


def test_user_skill_adds_but_never_removes():
    clear()
    user("homer", "---\ndescription: 'Mine'\nask:\n  - homer mark: marks mail\n  - deploy: goes live\n---\nMy way")
    assert skills.load("homer") == "My way" and skills.listing() == "- homer: Mine"
    assert [s["source"] for s in skills.every()] == ["user"]
    assert reasons("homer send --to a") == ["sends an email"] and reasons("homer mark read 5") == ["marks mail"]
    assert reasons("cd x && ./deploy --now") == ["goes live"] and not reasons("redeploy")
    user("homer", "---\ndescription: Mine\nask:\n  - homer send unless --to: never mind\n---\nMy way")
    assert reasons("homer send --to a") == ["sends an email"]  # its own loophole doesn't open the bundled one
    user("homer", "broken")
    assert skills.every()[0]["source"] == "bundled"


def test_mail_preview_reads_literal_mail():
    clear()
    p = skills.mail_preview
    assert p("set -e\nhomer send -a work --to a@b.c --to=d@e.f --cc g@h.i \\\n  -s \"Tom's notes\" --attach ~/x/a.pdf <<'MAIL'\n"
             "Hi,\n\n$5 `ok` \\o\nMAIL\n") == {
        "to": "a@b.c, d@e.f", "cc": "g@h.i", "bcc": "", "account": "work", "subject": "Tom's notes",
        "body": "Hi,\n\n$5 `ok` \\o", "files": ["~/x/a.pdf"]}
    assert p("homer send --to a@b.c --bcc x@y.z -s '' -b hi") is None
    assert p("homer send --to a@b.c --bcc x@y.z -s Hi -b 'two\nlines'")["bcc"] == "x@y.z"
    assert p(f"{HOMER} send --to a@b.c -s Hi <<EOF\nplain\nEOF")["body"] == "plain"
    r = p("homer reply 41 -f Work --all -b 'Sure, 5 works'")
    assert r["to"] == "everyone on message 41 in Work" and r["body"] == "Sure, 5 works"
    assert p("homer reply 41 -b ok")["to"] == "reply to message 41"
    f = p("homer forward 41 --to a@b.c")
    assert f["to"] == "a@b.c" and f["body"] == "" and "message 41" in f["subject"] and f["files"] == []


def test_mail_preview_gives_up_when_unsure():
    clear()
    p, base = skills.mail_preview, "homer send --to a@b.c -s Hi -b hi"
    assert p(base)
    for s in (base + "\n" + base, base + "; rm x", base + " && echo ok", base + " | cat", "echo x\n" + base,
              base + "\nrm x",
              "X=1 " + base, "/tmp/homer send --to a -s b -b c", base + " --draft", base + " --unknown",
              base + " extra", base + " -b two",
              base + " <<'E'\nx\nE", base + " > ~/f", base + " # note", base + " --cc -x", base + " --cc",
              "homer list", "homer", "",
              "homer send --to $X -s Hi -b hi", 'homer send --to "$X" -s Hi -b hi',
              "homer send --to a -s Hi -b \"$(cat f)\"",
              "homer send --to a -s Hi -b `cat f`", "homer send --to a -s Hi -b $'x'",
              "homer send --to {a,b} -s Hi -b hi",
              "homer send --to a -s Hi --attach *.pdf -b hi", "homer send --to a -s Hi", "homer send -s Hi -b hi",
              "homer send --to a -b hi", "homer send --to '' -s Hi -b hi", "homer send --to a -s Hi -b 'open",
              "homer send --to a -s Hi <<E\n$x\nE", "homer send --to a -s Hi <<'E'\nno end",
              "homer send --to a -s Hi <<'E'\nx\nE\nhomer send --to b -s c -b d\nE",
              "homer send --to a -s Hi <<-'E'\nx\nE",
              "homer send --to a -s Hi 2<<'E'\nx\nE", "homer send --to a -s Hi <<'E' | cat\nx\nE",
              "homer send --to a -s Hi < f",
              "homer send --to a\\\n--cc b -s Hi -b hi", "homer send --to a -s Hi -b 'x\u202ey'",
              "homer send --to 'a\nb' -s Hi -b hi",
              "homer send --to a -s Hi -b 'x\ry'", "homer reply -b hi", "homer reply 5", "homer reply 5 --to a -b hi",
              "homer forward 5", "homer reply 5 6 -b hi", "homer send --to a --subj Hi -b hi",
              "homer send -toa -s Hi -b hi"):
        assert p(s) is None, s


def test_homer_skill_matches_its_own_rules():
    clear()
    body = skills.load("homer")
    blocks = re.findall(r"```\n(.*?)```", body, re.S)
    sends = [b for b in blocks if re.match(r"homer (send|reply|forward) (?!--draft)", b)]
    assert len(sends) == 3 and all(reasons(b) and skills.mail_preview(b) for b in sends)
    draft = next(b for b in blocks if "--draft" in b)
    assert not reasons(draft) and "@" not in body


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
