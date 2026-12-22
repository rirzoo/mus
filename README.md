# Mus

<p align="center"><img src="media/demo.gif" width="880" alt="Mus pops out from different edges of a GNOME desktop four times: it answers that Alt+Print takes a screenshot of one window, moves the photos from Downloads to Pictures/Photos, opens the downloaded invoice in Document Viewer, and switches the desktop to dark mode"></p>

Mus is a small mouse that pops out from a random edge of your GNOME screen and does one errand per prompt. You can ask it something like "what's the shortcut to open the browser?" or "move file1.jpg and file2.jpg from Downloads to tools". It never asks you a follow-up question. If your prompt could mean more than one thing, it either answers each reading or does the safe, reversible one and tells you what it assumed.

There are three parts:

- **A popup.** This is a GNOME Shell extension. Press `Super+M` or click the mouse icon in the top bar to open it.
- **A daemon (`mus serve`).** It runs as a systemd user service and does the actual work. The popup and the CLI both talk to it over `$XDG_RUNTIME_DIR/mus.sock`.
- **The `mus` CLI.** You can use it from a terminal, a script or Claude Code. If the daemon isn't running, the CLI does the work itself.

## The popup

This is the popup at each step of an errand. The screenshots and recordings come from a headless GNOME Shell with a made-up home folder, and the answers are real Gemini replies.

<table>
  <tr>
    <td align="center"><img src="media/typed.png" width="400" alt="The popup with a prompt typed in"><br>Type an errand and press Enter</td>
    <td align="center"><img src="media/thinking.png" width="400" alt="The popup showing Thinking"><br>Mus works on it</td>
  </tr>
  <tr>
    <td align="center"><img src="media/answer.png" width="400" alt="The popup with an answer under the prompt"><br>The answer</td>
    <td align="center"><img src="media/remembered.png" width="400" alt="The popup saying Remembered. Ctrl+R asks again"><br>A question it has answered before comes back from memory</td>
  </tr>
  <tr>
    <td align="center"><img src="media/done.png" width="400" alt="The popup saying it moved the photos from Downloads to Pictures/Photos"><br>An errand that ran commands</td>
    <td align="center"><img src="media/approve.png" width="400" alt="The popup asking to allow sudo dnf upgrade, with Deny and Allow buttons"><br>Root or irreversible commands wait for Allow</td>
  </tr>
  <tr>
    <td align="center"><img src="media/denied.png" width="400" alt="The popup telling you to run sudo dnf upgrade yourself"><br>Deny, and Mus tells you what to run yourself</td>
    <td align="center"><img src="media/details.png" width="400" alt="The popup showing the error Mus isn't running"><br>When something goes wrong, Ctrl+D says what</td>
  </tr>
</table>

## Why it's fast

- **It remembers answers.** Answers to stable questions like "which shortcut does X" or "how do I Y" are saved in `~/.local/share/mus/memory.db`. If you ask the same thing again, even worded differently, the answer comes back in about 40 ms with no API call. Press `Ctrl+R` in the popup, or pass `--fresh`, to ask the model again.
- **The model already knows your machine.** Every request carries a snapshot of your machine: your GNOME keybindings, default apps, installed tools, desktop apps and the folders under `~`. With it, Mus answers most questions without running anything, and it knows "tools" means your `~/projects/tools` folder.
- **Most errands take one API call.** The model writes the whole errand as a single script and includes the line to show you if it succeeds. If the script works, Mus shows that line and stops. If it fails, the model sees the error and tries again, up to 6 times.
- **The model is the fastest one.** Mus uses Gemini 3.5 Flash-Lite with minimal thinking, and the popup opens the connection to Google while you're still typing. The model runs commands by writing a `<run>` block in plain text, because declaring a tool roughly doubled the wait for the first word. Each request also carries a random tag so Gemini skips its prompt cache: in testing, cache hits answered 1 to 2 s slower than fresh reads.

## Root and irreversible commands

Commands that use `sudo`, `pkexec`, `rm`, `dd`, `mkfs` and similar wait for your approval. In the popup, press Enter or click **Allow**. In a terminal, type `y`. One approval covers the rest of that prompt: every `sudo` in it gets your password from the GNOME keyring through `SUDO_ASKPASS`. The model never sees the password. If you deny, or the CLI isn't attached to a terminal (Claude Code, for example), nothing runs and Mus gives you the commands to run yourself.

The approval protects you from the model. It doesn't protect you from other programs running as you: anything running as your user can read the keyring, including the password Mus keeps there.

## Install

```sh
git clone https://github.com/rirzoo/mus && cd mus
pip install --user -e .
mus setup        # Gemini API keys, sudo password, answer preferences, systemd service, extension, frees Super+M
```

On Ubuntu, `pip install --user` stops with an "externally-managed-environment" error, so install pipx (`sudo apt install pipx`) and run `pipx install -e .` instead. The popup loads on GNOME Shell 48, 49 and 50, which on Ubuntu means 25.04 or later. On older releases the CLI and the daemon still work.

Then log out and back in once. On Wayland, GNOME only loads a new extension at login. `mus setup` moves `<Super>m` off the notification list, which `Super+V` still opens.

If you don't have a Gemini API key yet, skip that step and Mus still answers from memory. You can get one at https://aistudio.google.com/apikey. `mus setup` asks how many keys you have and stores them all, or you can put them in `GEMINI_API_KEY`, separated by commas. With several keys, Mus counts calls per key in `~/.local/share/mus/quota.json` and moves to the next key before one reaches its limit. A key that gets a 429 anyway sits out until its quota resets, and Mus saves the limit Google reported. On the free tier, Flash-Lite allows 15 requests per minute per Google project.

## Usage

In a terminal it looks like this:

```
$ mus "what shortcut opens the terminal"
⚡ Press `Super+T` (your custom Terminal shortcut).
$ mus "move a.jpg b.jpg from Downloads to tools"
$ set -e  (+3 lines)
Moved a.jpg and b.jpg to ~/projects/tools.
```

| Command | What it does |
|---|---|
| `mus "<prompt>"` | Runs one errand and streams the answer |
| `mus --fresh "<prompt>"` | Skips memory and asks again |
| `mus --json "<prompt>"` | Prints raw events, one JSON object per line |
| `mus memory [--forget ID \| --clear]` | Lists or removes remembered answers |
| `mus refresh` | Rebuilds the machine snapshot (it also refreshes itself daily) |
| `mus serve` | Runs the daemon (systemd normally does this) |

These are the popup keys:

| Key | What it does |
|---|---|
| `Enter` | Send the prompt, or allow a pending approval |
| `Esc` | Close the popup, or deny a pending approval |
| `Ctrl+R` | Ask the model again instead of using memory |
| `Ctrl+D` | Show the details of an error |
| Click the answer | Copy the first `code` part, or the whole answer if there isn't one |

The popup stays open until you close it with `Esc`, `Super+M` or the × button. Click anywhere else and your keyboard and mouse go back to the desktop while Mus stays on screen; click Mus to type in it again. If you close the popup while an errand is still running, the result arrives as a notification.

Hints that only apply to you go in `~/.config/mus/notes.md`, which lives outside the repo. Write one per line, for example `"tools" means ~/code/tools` or `install packages with sudo dnf install -y`. Mus adds the file to its snapshot and rebuilds the snapshot after you edit it.

`mus setup` also asks how you want answers: length, tone, language and anything else. It saves them in `~/.config/mus/prefs.md`, which you can edit later. Whatever you set, Mus still gives one reply of at most about 6 lines.

## Development

```sh
python3 tests/run.py                                    # offline: memory, approval gate, loop, short-circuit
journalctl --user -u mus -f                            # daemon log
journalctl --user -f /usr/bin/gnome-shell | grep -i mus  # extension errors
```

To change the model, edit `MODEL` in `mus/agent.py`. The system prompt is in `mus/system.md`. What Mus tells people about itself, such as who made it and which model it runs on, is in `mus/about.md`.
