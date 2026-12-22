"""Settings from ~/.config/mus/config.json and API keys from the keyring."""
import copy
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

FAST = "gemini:gemini-3.5-flash-lite"
STRONG = "gemini:gemini-3.8-flash"
FILE = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "mus/config.json"
# the providers that need no entry in the file; prefs.js has the same list
BUILTIN = {"gemini": {"kind": "gemini", "base_url": "https://generativelanguage.googleapis.com"},
           "anthropic": {"kind": "anthropic", "base_url": "https://api.anthropic.com"},
           "openai": {"kind": "openai", "base_url": "https://api.openai.com/v1"}}
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
MODEL = re.compile(r"[a-z0-9][a-z0-9_-]*:[^\s:][^\s]*")
_lock = threading.RLock()
_cache = (None, None)  # (what the file looked like, settings read from it)


def is_local(url):
    """Whether this address is on this computer, where plain http and no key are fine."""
    host = urlsplit(url).hostname or ""
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def url_problem(url):
    """Why this base_url can't be used, or None. Keys are sent there, so it must be https or this computer."""
    try:
        u = urlsplit(url)
        u.port  # noqa: B018  raises on a bad port
    except (ValueError, TypeError, AttributeError):
        return "isn't a web address"
    if u.scheme not in ("http", "https") or not u.hostname or re.search(r"[\s\x00-\x1f\\]", url):
        return "must start with https:// and name a server"
    if "@" in u.netloc or u.query or u.fragment:
        return "can't hold a password, ? or #"
    if u.scheme == "http" and not is_local(url):
        return "must use https; plain http only works for localhost"
    return None


def _clean(raw):
    """(usable settings, [what was wrong]). A bad field gets its default; the good ones still count."""
    out, bad = {"fast": FAST, "strong": STRONG, "providers": copy.deepcopy(BUILTIN), "skills_off": []}, []
    for tier in ("fast", "strong"):
        if (v := raw.get(tier)) is not None:
            if isinstance(v, str) and MODEL.fullmatch(v):
                out[tier] = v
            else:
                bad.append(f'"{tier}" must look like provider:model')
    providers = raw.get("providers") or {}
    if not isinstance(providers, dict):
        providers = bad.append('"providers" must be an object') or {}
    for name, p in providers.items():
        if not NAME.fullmatch(name) or not isinstance(p, dict):
            bad.append(f"provider {name!r} needs a name of a-z, 0-9, - and _, and an object")
            continue
        base = BUILTIN.get(name, {})
        kind, url = base.get("kind") or p.get("kind", "openai"), p.get("base_url") or base.get("base_url")
        if kind not in ("gemini", "anthropic", "openai"):
            bad.append(f"provider {name!r}: kind must be gemini, anthropic or openai")
        elif why := url_problem(url):
            bad.append(f"provider {name!r}: base_url {why}")
        else:
            out["providers"][name] = {**p, "kind": kind, "base_url": url.rstrip("/")}
            continue
        out["providers"].pop(name, None)  # never fall back to another server than the one asked for
    off = raw.get("skills_off") or []
    if isinstance(off, list) and all(isinstance(s, str) for s in off):
        out["skills_off"] = off
    else:
        bad.append('"skills_off" must be a list of names')
    return out, bad


def _read():
    """(the file's fields, None), or ({}, why it can't be read)."""
    try:
        raw = json.loads(FILE.read_text())
    except FileNotFoundError:
        return {}, None
    except OSError as e:
        return {}, e.strerror
    except ValueError:
        return {}, "it isn't valid JSON"
    return (raw, None) if isinstance(raw, dict) else ({}, "it isn't a JSON object")


def load():
    """The settings with defaults filled in: fast, strong, providers, skills_off. Reloaded when the file changes."""
    global _cache
    with _lock:
        try:
            st = FILE.stat()
            seen = (str(FILE), st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            seen = (str(FILE),)
        if _cache[0] != seen:
            raw, broken = _read()
            cfg, bad = _clean(raw)
            for b in [f"{broken}; using the defaults"] if broken else bad:  # once per change, not per request
                print(f"mus: {FILE}: {b}", file=sys.stderr)
            _cache = (seen, cfg)
        return copy.deepcopy(_cache[1])


def save(**changes):
    """Merge these fields into config.json, atomically, keeping fields we don't know."""
    if bad := _clean(changes)[1]:
        raise ValueError(bad[0])
    with _lock:  # ponytail: the settings window writes too; two saves in the same instant keep the later one
        raw, broken = _read()
        target = FILE.resolve()  # a symlinked dotfile stays a symlink
        target.parent.mkdir(parents=True, exist_ok=True)
        if broken:  # someone's typo mustn't cost them their settings
            os.replace(target, f"{target}.broken")
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".config-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps({**raw, **changes}, indent=2, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            os.unlink(tmp)
            raise


def secret(kind):
    """One keyring entry (service mus, key <kind>), or None."""
    try:
        r = subprocess.run(["secret-tool", "lookup", "service", "mus", "key", kind], capture_output=True, text=True,
                           timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):  # no libsecret, or no keyring service answering
        return None
    return r.stdout.strip() or None


def locked(provider):
    """Whether the keyring holds keys for this provider but won't show them, so nobody replaces them unseen."""
    if keys(provider):
        return False
    try:
        r = subprocess.run(["secret-tool", "search", "--all", "service", "mus", "key", _entry(provider)],
                           capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return bool(r.stdout.strip())


def _entry(provider):
    return "api" if provider == "gemini" else f"api:{provider}"


def keys(provider):
    """Every key for a provider. Gemini also reads GEMINI_API_KEY / GOOGLE_API_KEY, as before."""
    raw = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")) if provider == "gemini" else None
    return re.findall(r"[^\s,]+", raw or secret(_entry(provider)) or "")


def set_keys(provider, values):
    """Replace a provider's keys in the keyring; an empty list removes them."""
    values = list(dict.fromkeys(v.strip() for v in values if v.strip()))
    if not NAME.fullmatch(provider):
        raise ValueError("a provider name is a-z, 0-9, - and _")
    if any(not re.fullmatch(r"[!-+\--~]+", v) for v in values):
        raise ValueError("a key can't hold spaces, commas or special characters")
    attrs = ["service", "mus", "key", _entry(provider)]
    label = "mus Gemini API keys" if provider == "gemini" else f"mus {provider} API keys"
    cmd = ["secret-tool", "store", "--label", label, *attrs] if values else ["secret-tool", "clear", *attrs]
    try:  # the keys go in on stdin: a command line is readable by every process
        r = subprocess.run(cmd, input="\n".join(values), capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        raise OSError("secret-tool not found; install libsecret (Fedora) or libsecret-tools (Ubuntu)") from None
    except subprocess.TimeoutExpired:
        raise OSError("the keyring didn't answer") from None
    if r.returncode and (values or r.stderr.strip()):  # clearing an entry that isn't there also exits 1
        raise OSError(f"the keyring refused: {r.stderr.strip()[:200] or 'no reason given'}")
