"""Skills: folders with a SKILL.md that teach Mus a tool. Bundled ones in mus/skills_bundled, the user's in ~/.config/mus/skills."""
import logging
import os
import re
import shlex
import shutil
from pathlib import Path

from . import config

BUNDLED = Path(__file__).parent / "skills_bundled"
USER = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "mus/skills"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # the folder name; it goes into prompts and paths
MAX_SIZE = 64_000
log = logging.getLogger("mus")

# --- what a script may look like when it calls a gated command ---
SEP = r"""[\s"',\\})]+"""  # between words: blanks, line continuations, quotes, a Python list, the end of $(which cmd)
OPTS = rf"(?:{SEP}-(?:[^;&|\n]|\\\n){{0,300}}?)?"  # options before the next word; capped for speed
BLANK = r"(?:\\\n)*[ \t](?:[ \t]|\\\n)*"


def _command(cmd):
    return rf"(?<![\w-])(?i:{re.escape(cmd)})(?:\.\w+)*(?![\w-])"  # any case: "$HOMER" is likely homer too


def _gate(words, unless):
    """Regex for a command with these words. Skips it if the `unless` flag is there, in a place that can't be misread:
    before any quote, variable or redirect, so a flag inside a subject or a comment never counts."""
    rest = "".join(rf"{OPTS}{SEP}{re.escape(w)}(?![\w-])" for w in words[1:])
    skip = rf"(?!(?:{BLANK}(?!--\s)[\w@%+=:,./-]+)*{BLANK}{re.escape(unless)}(?=[ \t\n;&|)]|$))" if unless else ""
    return re.compile(_command(words[0]) + rest + skip)


def _indirect(cmd):
    """The command kept in a variable or alias, fed by xargs, or given its subcommand by a variable."""
    c = _command(cmd)
    return re.compile(rf"""=["']?(?:\$\([^)\n]*|`[^`\n]*)?(?:[\w.~/${{}}-]*/)?{c}["'`)]*(?=[\s;&|]|$)"""
                      rf"|\b(?:xargs|parallel)\b[^;&|\n]*{c}[\"']?\s*(?:[;&|<>)]|$)"
                      rf"|{c}{OPTS}{SEP}[$`]")


# --- reading SKILL.md ---

def _parse(text):
    """(fields, instructions) of a SKILL.md. The frontmatter is `key: value` lines and `- item` lists, not real YAML."""
    head, end, body = text.removeprefix("\ufeff").replace("\r\n", "\n").partition("\n---\n")
    first, _, head = head.partition("\n")
    if first.strip() != "---" or not end or not body.strip():
        raise ValueError("needs frontmatter between two --- lines, then instructions")
    fields, key = {}, None
    for line in head.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        if m := re.fullmatch(r"([\w-]+):(?:\s+(.*))?", line):
            key, val = m[1], (m[2] or "").strip()
            if key in fields:  # the second would hide the first, approvals included
                raise ValueError(f"`{key}` is there twice")
            fields[key] = [] if val in ("", ">", "|", ">-", "|-") else [val]
        elif key is None:
            raise ValueError(f"can't read {item!r}")
        else:
            fields[key].append(item[2:].strip() if item.startswith("- ") else item)
    return {k: [re.sub(r"""^(["'])(.*)\1$""", r"\2", v) for v in vs] for k, vs in fields.items()}, body.strip()


def _read(folder):
    if not NAME.fullmatch(folder.name):
        raise ValueError("the folder name may only have a-z, 0-9, - and _")
    file = folder / "SKILL.md"
    if file.stat().st_size > MAX_SIZE:
        raise ValueError(f"over {MAX_SIZE} bytes")
    fields, body = _parse(file.read_text())
    description = "".join(c if c.isprintable() else " " for c in " ".join(fields.get("description", [])))[:300].strip()
    needs = " ".join(fields.get("needs", []))
    if not description:
        raise ValueError("no description")
    if needs and not re.fullmatch(r"[\w.+-]+", needs):
        raise ValueError("`needs` must be one command name")
    gates = []
    for item in fields.get("ask", []):  # one bad line drops the skill: running it with an approval missing is worse
        m = re.fullmatch(r"([\w.+-]+(?: +[\w.+-]+)*?)(?: +unless +(--?[\w-]+))?: +(.+)", item)
        if not m:
            raise ValueError(f"`ask` needs `command words: reason`, not {item!r}")
        words = m[1].split()
        gates.append((_gate(words, m[2]), m[3]))
        extra = (_indirect(words[0]), f"runs `{words[0]}` in a way Mus can't check")
        gates += [extra] if len(words) > 1 and extra not in gates else []
    return {"name": folder.name, "description": description, "needs": needs, "gates": gates, "body": body}


_seen = {}  # folder: (mtime and size of its SKILL.md, the skill or None if broken), so prompts cost stats, not parsing


def _scan(base, source):
    out = {}
    for file in sorted(base.glob("*/SKILL.md")):
        folder = file.parent
        try:
            st = file.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if _seen.get(folder, (None,))[0] != stamp:
                _seen[folder] = (stamp, _read(folder))
        except ValueError as e:
            _seen[folder] = (stamp, None)
            log.warning("skipping the skill in %s: %s", folder, e)
        except OSError as e:  # may pass, so try again next time; until then the last good version stays
            log.warning("can't read the skill in %s: %s", folder, e)
        if skill := _seen.get(folder, (None, None))[1]:
            out[skill["name"]] = skill | {"source": source}
    return out


def _all():
    off = config.load().get("skills_off") or []
    return [s | {"enabled": s["name"] not in off, "available": not s["needs"] or bool(shutil.which(s["needs"]))}
            for _, s in sorted((_scan(BUNDLED, "bundled") | _scan(USER, "user")).items())]


def _usable():
    return [s for s in _all() if s["enabled"] and s["available"]]


def every():
    """[{"name", "description", "enabled", "available", "source"}] for all skills. A user skill replaces a bundled one."""
    return [{k: s[k] for k in ("name", "description", "enabled", "available", "source")} for s in _all()]


def listing():
    """Prompt text with one line per usable skill (enabled, and its command installed); empty string if none."""
    return "\n".join(f"- {s['name']}: {s['description']}" for s in _usable())


def load(name):
    """The full instructions of one usable skill, or None."""
    return next((s["body"] for s in _usable() if s["name"] == name), None)


def gates():
    """(regex, reason) pairs from usable skills, for runner.risks. They only ever add approvals."""
    # Bundled ones always count, even switched off or replaced: a model can know `homer send` without the skill
    found = [g for s in _scan(BUNDLED, "bundled").values() for g in s["gates"]]
    return list(dict.fromkeys(found + [g for s in _usable() for g in s["gates"]]))


# --- mail preview ---
# Only words whose value is on the page: quoted text without expansions, plain characters, a leading ~/
WORD = r"""(?:~/)?(?:'[^']*'|"(?:[^"$`\\]|\\["\\])*"|[\w@%+=:,./-])+"""
MAIL = re.compile(rf"""(?:[ \t]*(?:set[ ]-[eux]+(?:o[ ]pipefail)?[ \t]*|\#[^\n]*)?\n)*[ \t]*
                       (?P<cmd>{WORD}(?:{BLANK}{WORD})*)
                       (?:{BLANK}<<[ \t]*(?:(?P<q>['"])(?P<quoted>\w+)(?P=q)|(?P<bare>\w+)))?[ \t]*(?=\n|$)""", re.X)
VALUES = {"-a": "account", "--account": "account", "-f": "folder", "--folder": "folder", "--to": "to", "--cc": "cc",
          "--bcc": "bcc", "-s": "subject", "--subject": "subject", "-b": "body", "--body": "body", "--attach": "files"}
FLAGS = {"--all", "--sign", "--no-sign", "--html", "--attached"}


def mail_preview(script):
    """The approve event's `mail` value if the script sends mail and every part can be read reliably, else None."""
    # The user approves what this shows instead of the script, so it must hold one homer command and nothing else
    m = MAIL.match(script)
    if not m:
        return None
    words = [shlex.split(w)[0] for w in re.findall(WORD, m["cmd"])]
    if words[0] not in ("homer", shutil.which("homer")) or words[1:2] not in (["send"], ["reply"], ["forward"]):
        return None
    rest, doc = script[m.end():], None
    if delim := m["quoted"] or m["bare"]:
        lines = rest[1:].split("\n")
        if delim not in lines:
            return None
        end = lines.index(delim)
        doc, rest = "\n".join(lines[:end]), "\n".join(lines[end + 1:])
        if m["bare"] and re.search(r"[$`\\]", doc):
            return None
    if rest.strip():
        return None

    verb, args, got, ids, flags = words[1], iter(words[2:]), {}, [], set()
    for w in args:
        opt, eq, val = w.partition("=") if w.startswith("--") else (w, "", "")
        if opt in VALUES:
            val = val if eq else next(args, "-")
            if val.startswith("-") and not eq:  # homer would take it for an option
                return None
            got.setdefault(VALUES[opt], []).append(val)
        elif w in FLAGS:
            flags.add(w)
        elif w.startswith("-"):  # a draft, or an option we don't know
            return None
        else:
            ids.append(w)
    if any(len(v) > 1 for k, v in got.items() if k not in ("to", "cc", "bcc", "files")) or len(ids) != (verb != "send"):
        return None
    one = {k: got.get(k, [""])[0] for k in ("account", "folder", "subject", "body")}
    if doc is not None and "body" in got or doc is None and "body" not in got and verb != "forward":
        return None
    if verb != "send" and "subject" in got or verb == "reply" and got.keys() & {"to", "cc", "bcc"}:
        return None
    if verb != "reply" and not all(got.get("to", [""])) or verb == "send" and not one["subject"]:
        return None
    to, subject = ", ".join(got.get("to", [])), one["subject"]
    if verb != "send":  # homer takes these from the original, so say that instead of guessing
        original = f"message {ids[0]}" + (f" in {one['folder']}" if one["folder"] else "")
        to = to or (f"everyone on {original}" if "--all" in flags else f"reply to {original}")
        subject = f"reply to {original}" if verb == "reply" else f"forward of {original}, with its attachments"
    mail = {"to": to, "cc": ", ".join(got.get("cc", [])), "bcc": ", ".join(got.get("bcc", [])),
            "account": one["account"], "subject": subject,
            "body": (one["body"] if doc is None else doc).rstrip("\n"), "files": got.get("files", [])}
    # no control or right-to-left override characters, which can make text look like something else
    body = re.sub("[\n\t\u200c\u200d\u00a0]", "", mail["body"])
    if not all(v.isprintable() for v in [to, mail["cc"], mail["bcc"], mail["account"], subject, body, *mail["files"]]):
        return None
    return mail
