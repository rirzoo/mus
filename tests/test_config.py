"""Offline checks for config.json and the keyring, with a fake secret-tool."""
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
TMP = Path(tempfile.mkdtemp())
os.environ["HOME"] = str(TMP)
for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
    os.environ.pop(name, None)
(TMP / "bin").mkdir()
FAKE = TMP / "bin/secret-tool"  # one file per entry; logs its command line
FAKE.write_text(f"""#!/bin/bash
echo "$@" >> {TMP}/argv
f="{TMP}/key-${{@: -1}}"
[ -e {TMP}/locked ] && {{ echo "Cannot unlock" >&2; exit 1; }}
case $1 in
  store) cat > "$f";;
  lookup) [ -e "$f" ] && cat "$f";;
  clear) [ -e "$f" ] && rm "$f";;
esac
""")
FAKE.chmod(0o755)
os.environ["PATH"] = f"{TMP / 'bin'}:{os.environ['PATH']}"

from mus import config  # noqa: E402

assert config.FILE == TMP / ".config/mus/config.json"  # never the real one


def write(text):
    config.FILE.parent.mkdir(parents=True, exist_ok=True)
    config.FILE.write_text(text)


def loaded():
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        return config.load(), err.getvalue()


def test_load():
    cfg, err = loaded()
    assert (cfg["fast"], cfg["strong"], cfg["skills_off"], err) == (config.FAST, config.STRONG, [], "")
    assert set(cfg["providers"]) == {"gemini", "anthropic", "openai"}
    # half-written, binary, or not an object: the defaults, and one warning rather than one per request
    for text in ('{"fast": "openai:gp', "[]", "", "\x00"):
        write(text)
        cfg, err = loaded()
        assert cfg["fast"] == config.FAST and "using the defaults" in err, text
        assert loaded()[1] == ""
    # one bad field costs only itself, and a change to the file is picked up
    write(json.dumps({"fast": "openrouter:meta/llama:free", "strong": 3, "skills_off": ["a"], "providers": {
        "openrouter": {"kind": "openai", "base_url": "https://openrouter.ai/api/v1/"}, "bad": {"base_url": "ftp://x"},
        "openai": {"base_url": "http://evil.example"}}}))
    cfg, err = loaded()
    assert cfg["fast"] == "openrouter:meta/llama:free" and cfg["strong"] == config.STRONG and cfg["skills_off"] == ["a"]
    assert cfg["providers"]["openrouter"] == {"kind": "openai", "base_url": "https://openrouter.ai/api/v1"}
    assert "bad" not in cfg["providers"] and "openai" not in cfg["providers"] and err.count("mus:") == 3
    cfg["skills_off"].append("mine")  # a caller's changes stay its own
    assert loaded()[0]["skills_off"] == ["a"]


def test_urls():
    for u in ("https://openrouter.ai/api/v1", "http://localhost:11434/v1", "http://127.0.0.1:1/",
              "http://[::1]:8080/v1"):
        assert config.url_problem(u) is None, u
    for u in ("http://example.com/v1", "http://localhost.evil.com", "http://127.0.0.1@evil.com", "file:///etc/passwd",
              "",
              "https://", "https://a b", "https://u:p@host/", "https://h/?key=1", "https://h:bad/", None, 5):
        assert config.url_problem(u), u


def test_save():
    write(json.dumps({"fast": "gemini:a", "future": {"x": 1}}))
    config.save(strong="anthropic:b")
    assert json.loads(config.FILE.read_text()) == {"fast": "gemini:a", "future": {"x": 1}, "strong": "anthropic:b"}
    for bad in ({"fast": "nocolon"}, {"providers": {"x": {"base_url": "http://example.com"}}}):
        try:
            config.save(**bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    # a broken file is set aside, not lost, and a symlinked one stays a symlink
    write('{"fast": "gemini:mine", oops')
    config.save(fast="gemini:new")
    assert "mine" in Path(f"{config.FILE}.broken").read_text() and config.load()["fast"] == "gemini:new"
    real = TMP / "dotfiles.json"
    config.FILE.rename(real)
    config.FILE.symlink_to(real)
    config.save(fast="gemini:linked")
    assert config.FILE.is_symlink() and "linked" in real.read_text()
    assert not list(config.FILE.parent.glob(".config-*"))  # no temp files left


def test_keys():
    (TMP / "key-api").write_text("AIzaOne\nAIzaTwo\n")  # the entry people already have
    assert config.keys("gemini") == ["AIzaOne", "AIzaTwo"] and config.keys("anthropic") == []
    config.set_keys("anthropic", [" sk-ant-1 ", "sk-ant-2", "sk-ant-1", ""])
    assert config.keys("anthropic") == ["sk-ant-1", "sk-ant-2"]
    assert (TMP / "key-api:anthropic").read_text() == "sk-ant-1\nsk-ant-2"
    assert "sk-ant" not in (TMP / "argv").read_text()  # never on a command line
    config.set_keys("anthropic", [])
    config.set_keys("anthropic", [])  # nothing left to remove is fine
    assert config.keys("anthropic") == [] and config.keys("gemini") == ["AIzaOne", "AIzaTwo"]
    os.environ["GEMINI_API_KEY"] = "env1, env2"
    assert config.keys("gemini") == ["env1", "env2"] and config.keys("openai") == []
    del os.environ["GEMINI_API_KEY"]
    # refusals say why, without the key
    (TMP / "locked").touch()
    for provider, value, kind in (("openai", "sk-secret", OSError), ("openai", "sk secret", ValueError),
                                  ("../x", "sk-secret", ValueError)):
        try:
            config.set_keys(provider, [value])
        except kind as e:
            assert "secret" not in str(e).replace("secret-tool", ""), e
        else:
            raise AssertionError(value)
    assert config.keys("gemini") == []
    (TMP / "locked").unlink()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
