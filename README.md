# Mus

<p align="center"><img src="media/demo.gif" width="880" alt="Mus pops out from different edges of a GNOME desktop four times: it answers that Alt+Print takes a screenshot of one window, moves the photos from Downloads to Pictures/Photos, opens the downloaded invoice in Document Viewer, and switches the desktop to dark mode"></p>

Mus is a small mouse that pops out from a random edge of your GNOME screen and helps with the computer. Ask it "what's the shortcut to open the browser?", tell it to "move file1.jpg and file2.jpg from Downloads to tools", or give it a job with several steps. It runs the commands, checks on disk that they did what they should, and lists every file it changed with full paths. If you don't like the result, press Undo or tell it what to do differently.

Mus asks before anything risky, such as root commands, permanent deletes, overwriting a file or sending mail. For a delete, it lists the exact files. If you name a file or folder that exists in more than one place, it shows you the full paths and you pick one. If your prompt is unclear in some other way, it takes the reading that's easy to undo and says so, or asks one short question when a wrong guess would cost you.

There are three parts:

- **A popup.** This is a GNOME Shell extension. Press `Super+M` or click the mouse icon in the top bar to open it.
- **A daemon (`mus serve`).** It runs as a systemd user service and does the actual work. The popup and the CLI both talk to it over `$XDG_RUNTIME_DIR/mus.sock`.
- **The `mus` CLI.** You can use it from a terminal, a script or Claude Code. If the daemon isn't running, the CLI does the work itself.

## The popup

This is what the popup looks like as you use it. The screenshots and recordings come from a headless GNOME Shell with a made-up home folder, and the answers are real Gemini replies.

<table>
  <tr>
    <td align="center"><img src="media/typed.png" width="400" alt="The popup with a prompt typed in"><br>Type an errand and press Enter</td>
    <td align="center"><img src="media/answer.png" width="400" alt="The popup with an answer under the prompt"><br>The answer. Keep typing to follow up</td>
  </tr>
  <tr>
    <td align="center"><img src="media/done.png" width="400" alt="The popup listing three photos moved to Pictures/Photos by full path, with an Undo button"><br>An errand that changed files shows a receipt</td>
    <td align="center"><img src="media/undone.png" width="400" alt="The same popup with the receipt struck through, saying four changes were reversed"><br>Undo puts everything back</td>
  </tr>
  <tr>
    <td align="center"><img src="media/approve.png" width="400" alt="The popup asking to allow sudo dnf upgrade, with Deny and Allow buttons"><br>Risky commands wait for Allow</td>
    <td align="center"><img src="media/denied.png" width="400" alt="The popup telling you to run sudo dnf upgrade yourself"><br>Deny, and Mus tells you what to run yourself</td>
  </tr>
  <tr>
    <td align="center"><img src="media/history.png" width="400" alt="The popup listing past chats under a search box"><br>Past chats can be searched, reopened and deleted</td>
    <td align="center"><img src="media/details.png" width="400" alt="The popup showing the error Mus isn't running"><br>When something goes wrong, Ctrl+D says what</td>
  </tr>
</table>

## Files, receipts and undo

Scripts run with wrappers around `mv`, `cp`, `rm`, `mkdir`, `ln`, `tee`, `sed -i` and `gio trash`. The wrappers refuse anything that could lose a file without telling you. For example, plain `mv -n a.jpg pics` renames the photo to `pics` when that folder doesn't exist; Mus stops and creates the folder first. Every change goes in a journal, and the receipt is built from that journal and a fresh look at the disk. If a script exits cleanly but moved nothing, Mus won't say it's done.

**Undo** reverses a whole script, newest change first. It refuses if one of the files has changed since, so it can't overwrite newer work. Replaced and deleted files up to 200 MB can be brought back for 7 days.

Mus can't undo sent mail, root commands, or changes a program makes to files the script doesn't name. The receipt marks known cases with "can't be undone", but it can't list a file it never saw change.

## What needs your OK

Mus waits for your approval before a script that uses root, deletes for good, replaces files, sends mail, force-quits programs, runs code from the internet or does something else on its list of risky commands. You see the whole script, or the whole mail with its recipients. In the popup, click **Allow** or press `Ctrl+Enter`; in a terminal, type `y`. An approval covers that one script. The sudo password comes from the GNOME keyring and the model never sees it. If you deny, or the CLI isn't attached to a terminal (Claude Code, for example), nothing runs and Mus gives you the commands to run yourself.

The approval protects you from the model's mistakes. It works by recognising commands, so a disguised one could get past it. It also doesn't protect you from other programs running as you: anything running as your user can read the keyring, including the password Mus keeps there.

## Why it's fast

- **It remembers answers.** Answers to stable questions like "which shortcut does X" or "how do I Y" are saved in `~/.local/share/mus/memory.db`. If you ask the same thing again in a new chat, the answer comes back at once with no API call, often even if you word it differently. Press `Ctrl+R` in the popup, or pass `--fresh`, to ask the model again.
- **The model already knows your machine.** Every request carries a snapshot of your machine: your GNOME keybindings, default apps, installed tools, desktop apps and the folders under `~`. With it, Mus answers most questions without running anything, and it knows "tools" means your `~/projects/tools` folder.
- **Most errands take one API call.** The model writes the whole errand as a single script and includes the line to show you if it succeeds. If the script works and the changes check out, Mus shows that line and stops.
- **It starts with a fast model.** Simple errands go to the fast model, Gemini 3.5 Flash-Lite by default. Hard tasks, and anything that failed once, go to the strong model, which can work through up to 40 steps. If the strong model is overloaded or out of quota, the fast one carries on and Mus tells you.

## Install

```sh
git clone https://github.com/rirzoo/mus && cd mus
pip install --user -e .
mus setup        # Gemini API keys, sudo password, answer preferences, systemd service, extension, frees Super+M
```

On Ubuntu, `pip install --user` stops with an "externally-managed-environment" error, so install pipx (`sudo apt install pipx`) and run `pipx install -e .` instead. The popup loads on GNOME Shell 48, 49 and 50, which on Ubuntu means 25.04 or later. On older releases the CLI and the daemon still work.

Then log out and back in once. On Wayland, GNOME only loads a new extension at login. `mus setup` moves `<Super>m` off the notification list, which `Super+V` still opens.

If you don't have a Gemini API key yet, skip that step and Mus still answers from memory. You can get one at https://aistudio.google.com/apikey. `mus setup` asks how many keys you have and stores them all, or you can put them in `GEMINI_API_KEY`, separated by commas. With several keys, Mus counts calls per key and model in `~/.local/share/mus/quota.json` and moves to the next key before one reaches its limit. On the free tier, Flash-Lite allows 15 requests per minute per Google project.

## Settings and models

Open the settings from the popup, the Extensions app or `mus settings`. There you can add, test and remove API keys, choose the fast and the strong model, change the shortcut, turn skills on or off, and open the files below.

Mus works with Gemini, Anthropic, OpenAI and any server that speaks the OpenAI API, such as OpenRouter or Ollama. Keys are kept in the GNOME keyring and are only sent over https; plain http works for a server on your own computer. Your prompts, the machine snapshot and the output of scripts go to the provider you choose.

These files are in `~/.config/mus/`:

| File | What it holds |
|---|---|
| `mus.md` | Facts about you and your machine, one per line, such as `"tools" means ~/code/tools`. When you correct Mus, it offers a line to save here |
| `personality.md` | How you want answers: length, tone, language. `mus setup` asks for these |
| `config.json` | Models, providers and skills that are off. Never keys |
| `skills/` | Your own skills |

If you used an earlier version, `notes.md` becomes `mus.md` and `prefs.md` becomes `personality.md` the first time Mus runs.

## Skills

A skill teaches Mus to use a tool. It's a folder in `~/.config/mus/skills/` with a `SKILL.md`:

```
---
name: backup
description: Back up a folder with restic, or list and restore backups
needs: restic
ask:
  - restic forget unless --dry-run: deletes old backups
---
How to use restic, in plain words and examples...
```

Only the name and description go into each request, and Mus loads the rest when a task needs it. `needs` hides the skill when that command isn't installed. `ask` lists that need your approval, each with the reason you'll see. A skill can only add to what Mus already asks about. Mus comes with one skill, for reading and sending mail with the `homer` CLI, which is active only if `homer` is installed.

## Usage

In a terminal it looks like this:

```
$ mus "what shortcut opens the terminal"
⚡ Press `Super+T` (your custom Terminal shortcut).
$ mus "move a.jpg from Downloads to tools"
$ Move a.jpg to tools  (3 lines)
  Moved a.jpg to /home/you/projects/tools/a.jpg
  undo: mus undo 6f1c2a9b03de
Moved a.jpg to ~/projects/tools.
$ mus -c "rename it to cover.jpg"
```

| Command | What it does |
|---|---|
| `mus "<prompt>"` | Starts a new chat and streams the answer |
| `mus -c "<prompt>"` | Continues the latest chat |
| `mus --fresh "<prompt>"` | Skips memory and asks again |
| `mus --json "<prompt>"` | Prints raw events, one JSON object per line |
| `mus chats` | Lists past chats, newest first |
| `mus undo [RUN]` | Undoes a script's file changes, the latest one by default |
| `mus settings` | Opens the settings window |
| `mus memory [--forget ID \| --clear]` | Lists or removes remembered answers |
| `mus refresh` | Rebuilds the machine snapshot (it also refreshes itself daily) |
| `mus serve` | Runs the daemon (systemd normally does this) |

These are the popup keys:

| Key | What it does |
|---|---|
| `Enter` | Send the prompt |
| `Ctrl+Enter` | Allow a pending approval, when the entry is empty |
| `Esc` | Deny a pending approval, leave the history, or close the popup |
| `Ctrl+N` | New chat |
| `Ctrl+H` | Past chats |
| `Ctrl+R` | Ask the model again instead of using memory |
| `Ctrl+D` | Show the details of an error |
| `Page Up`, `Page Down` | Scroll |
| Click the answer | Copy the first `code` part, or the whole answer if there isn't one |

The popup stays open until you close it with `Esc`, `Super+M` or the × button. Click anywhere else and your keyboard and mouse go back to the desktop while Mus stays on screen; click Mus to type in it again. Closing it doesn't stop a task: you get a notification when it finishes or needs your OK. If you open Mus again while the task is still going, you're back in that chat. Otherwise you get a new one, with a link to the task that finished while you were away.

Chats are kept in `~/.local/share/mus/` until you delete them. Deleting a chat also deletes the saved copies its undo needs.

## Development

```sh
python3 tests/run.py                                    # offline, every file in tests/ side by side
journalctl --user -u mus -f                            # daemon log
journalctl --user -f /usr/bin/gnome-shell | grep -i mus  # extension errors
```

The agent loop is in `mus/graph.py`, built on LangGraph. The system prompt is in `mus/system.md`. What Mus tells people about itself, such as who made it and which model it runs on, is in `mus/about.md`.
