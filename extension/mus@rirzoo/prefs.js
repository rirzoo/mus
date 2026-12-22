// Mus settings: models, API keys, skills, the shortcut and Mus's own files. Works without the daemon, apart from
// testing a key and listing skills.
import Adw from 'gi://Adw';
import Gdk from 'gi://Gdk';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Gtk from 'gi://Gtk';
import Secret from 'gi://Secret';

import {ExtensionPreferences} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

import {send} from './client.js';

Gio._promisify(Secret, 'password_lookup', 'password_lookup_finish');
Gio._promisify(Secret, 'password_search', 'password_search_finish');
Gio._promisify(Secret, 'password_store', 'password_store_finish');
Gio._promisify(Secret, 'password_clear', 'password_clear_finish');
Gio._promisify(Gtk.FileLauncher.prototype, 'launch', 'launch_finish');

const DIR = GLib.build_filenamev([GLib.get_home_dir(), '.config', 'mus']); // the daemon looks here whatever XDG says
const CONFIG = GLib.build_filenamev([DIR, 'config.json']);
// the same defaults and rules as config.py
const TIERS = {fast: 'gemini:gemini-3.5-flash-lite', strong: 'gemini:gemini-3.8-flash'};
const BUILTIN = {gemini: 'Google Gemini', anthropic: 'Anthropic', openai: 'OpenAI'};
const NAME = /^[a-z0-9][a-z0-9_-]*$/;
const DOWN = 'Mus isn’t running. Start it with: systemctl --user start mus';

// --- config.json ---------------------------------------------------------------

/** The file's fields; `broken` when it's there but can't be read. */
function readConfig() {
    let bytes;
    try {
        [, bytes] = GLib.file_get_contents(CONFIG);
    } catch (e) {
        return {raw: {}, broken: !e.matches(GLib.FileError, GLib.FileError.NOENT)};
    }
    try {
        const raw = JSON.parse(new TextDecoder().decode(bytes));
        if (raw && typeof raw === 'object' && !Array.isArray(raw))
            return {raw, broken: false};
    } catch {
        // falls through to broken
    }
    return {raw: {}, broken: true};
}

/** Read, change and replace the file in one go, keeping fields this window doesn't know. */
function changeConfig(change) {
    const {raw, broken} = readConfig();
    change(raw);
    GLib.mkdir_with_parents(DIR, 0o700);
    let path = CONFIG;
    for (let i = 0; i < 8 && GLib.file_test(path, GLib.FileTest.IS_SYMLINK); i++) { // a linked dotfile stays a link
        const to = GLib.file_read_link(path);
        path = GLib.path_is_absolute(to) ? to : GLib.build_filenamev([GLib.path_get_dirname(path), to]);
    }
    if (broken) // a typo in the file mustn't cost what else is in it
        Gio.File.new_for_path(path).move(Gio.File.new_for_path(`${path}.broken`),
            Gio.FileCopyFlags.OVERWRITE, null, null);
    GLib.file_set_contents(path, `${JSON.stringify(raw, null, 2)}\n`); // writes a new file and renames it over
}

const custom = raw => Object.keys(raw.providers ?? {}).filter(n => !(n in BUILTIN) && NAME.test(n));
const label = name => BUILTIN[name] ?? name;

/** [provider, model name] for a tier. */
function chosen(raw, tier) {
    const v = typeof raw[tier] === 'string' && raw[tier].includes(':') ? raw[tier] : TIERS[tier];
    const at = v.indexOf(':');
    return [v.slice(0, at), v.slice(at + 1)];
}

/** Why this address can't be used, or null. Keys are sent there, so it must be https or this computer. */
function urlProblem(text) {
    let u;
    try {
        u = GLib.Uri.parse(text, GLib.UriFlags.NONE);
    } catch {
        return 'That isn’t a web address.';
    }
    const host = u.get_host();
    if (!['http', 'https'].includes(u.get_scheme()) || !host || /[\s\\]/.test(text))
        return 'The address must start with https:// and name a server.';
    if (u.get_userinfo() !== null || u.get_query() !== null || u.get_fragment() !== null)
        return 'The address can’t hold a password, ? or #.';
    if (u.get_scheme() === 'http' && !(host === 'localhost' || host === '::1' || /^127\.\d+\.\d+\.\d+$/.test(host)))
        return 'The address must use https. Plain http only works for localhost.';
    return null;
}

// --- keys ------------------------------------------------------------------------

// No schema, as secret-tool does it: with a named one, storing would add a second entry beside the daemon's.
const attributes = name => ({service: 'mus', key: name === 'gemini' ? 'api' : `api:${name}`});

async function readKeys(name) {
    const v = await Secret.password_lookup(null, attributes(name), null);
    // a keyring left locked also says "nothing here"; believing it would let the next key replace the hidden ones
    if (v === null && (await Secret.password_search(null, attributes(name), Secret.SearchFlags.ALL, null)).length)
        throw new Error('it is locked');
    return (v ?? '').split(/[\s,]+/).filter(k => k);
}

async function writeKeys(name, keys) {
    if (keys.length) {
        await Secret.password_store(null, attributes(name), Secret.COLLECTION_DEFAULT,
            name === 'gemini' ? 'mus Gemini API keys' : `mus ${name} API keys`, keys.join('\n'), null);
    } else {
        await Secret.password_clear(null, attributes(name), null);
    }
}

/** At most the last 4 characters, and none of a very short key. The joiner keeps it on one line. */
const tail = key => key.length > 8 ? `…\u2060${key.slice(-4)}` : '…';

// --- daemon ------------------------------------------------------------------------

/** Send one request and resolve with its last event. Rejects with a sentence to show. */
function request(req, seconds = 60) {
    return new Promise((resolve, reject) => {
        let last = null, timer = 0;
        const end = (fn, v) => {
            if (timer)
                GLib.source_remove(timer);
            timer = 0;
            fn(v);
        };
        const run = send(req, ev => (last = ev), () => last ? end(resolve, last)
            : end(reject, new Error('Mus didn’t answer. Restart it with: systemctl --user restart mus')),
        () => end(reject, new Error(DOWN)));
        timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, seconds, () => {
            timer = 0;
            run.cancellable.cancel();
            reject(new Error(`No answer in ${seconds} seconds.`));
            return GLib.SOURCE_REMOVE;
        });
    });
}

// --- window ------------------------------------------------------------------------

function iconButton(icon, name, onClick) {
    const b = new Gtk.Button({icon_name: icon, tooltip_text: name, valign: Gtk.Align.CENTER, css_classes: ['flat']});
    b.update_property([Gtk.AccessibleProperty.LABEL], [name]);
    b.connect('clicked', onClick);
    return b;
}

function confirm(parent, heading, body, action, onYes) {
    const d = new Adw.AlertDialog({heading, body, default_response: 'cancel', close_response: 'cancel'});
    d.add_response('cancel', '_Cancel');
    d.add_response('yes', action);
    d.set_response_appearance('yes', Adw.ResponseAppearance.DESTRUCTIVE);
    d.connect('response', (_, r) => r === 'yes' && onYes());
    d.present(parent);
}

export default class MusPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        this._window = window;
        window.set_default_size(640, 720);

        const models = new Adw.PreferencesPage({title: 'Models', icon_name: 'network-server-symbolic'});
        if (readConfig().broken) {
            const g = new Adw.PreferencesGroup();
            g.add(new Adw.ActionRow({
                title: 'The settings file can’t be read',
                subtitle: 'These are the defaults. If you change one, the old file is kept as config.json.broken.',
                icon_name: 'dialog-warning-symbolic',
            }));
            models.add(g);
        }
        this._tiers = new Adw.PreferencesGroup({
            title: 'Models',
            description: 'Use the exact model name from the provider’s website.',
        });
        this._providers = new Adw.PreferencesGroup({
            title: 'Providers and keys',
            description: 'Keys are kept in your keyring. With several, Mus moves to the next when one runs out.',
            header_suffix: iconButton('list-add-symbolic', 'Add a provider', () => this._addProvider()),
        });
        models.add(this._tiers);
        models.add(this._providers);
        window.add(models);

        const general = new Adw.PreferencesPage({title: 'General', icon_name: 'preferences-system-symbolic'});
        this._skills = new Adw.PreferencesGroup({title: 'Skills', description: 'Tools Mus knows how to use.'});
        general.add(this._shortcutGroup());
        general.add(this._skills);
        general.add(this._filesGroup());
        window.add(general);

        this._rows = {tiers: [], providers: [], skills: []};
        this._fillTiers();
        this._fillProviders();
        this._fillSkills().catch(logError);
    }

    _say(title) {
        this._window.add_toast(new Adw.Toast({title, use_markup: false, timeout: 5}));
    }

    /** Change the settings file; false, with the reason shown, if that fails. */
    _save(change) {
        try {
            changeConfig(change);
            return true;
        } catch (e) {
            this._say(`Couldn’t save the settings: ${e.message}`);
            return false;
        }
    }

    _reset(group, name) {
        this._rows[name].forEach(r => group.remove(r));
        this._rows[name] = [];
    }

    _add(group, name, row) {
        group.add(row);
        this._rows[name].push(row);
        return row;
    }

    // which model each kind of work uses
    _fillTiers() {
        this._reset(this._tiers, 'tiers');
        const {raw} = readConfig();
        for (const [tier, title, subtitle] of [
            ['fast', 'Fast model', 'For simple errands'],
            ['strong', 'Strong model', 'For tasks with several steps'],
        ]) {
            let [provider, model] = chosen(raw, tier);
            const names = [...Object.keys(BUILTIN), ...custom(raw)];
            if (!names.includes(provider)) // named in the file but never set up
                names.push(provider);
            const pick = new Adw.ComboRow({
                title, subtitle, model: Gtk.StringList.new(names.map(label)), selected: names.indexOf(provider),
            });
            const entry = new Adw.EntryRow({title: `${title} name`, text: model, show_apply_button: true});
            // a model name only means something at its own provider, so nothing is saved until there's a new one
            pick.connect('notify::selected', () => {
                const same = names[pick.selected] === provider;
                entry.text = same ? model : '';
                pick.subtitle = same ? subtitle
                    : `Not saved yet. Type the name of a model from ${label(names[pick.selected])} below.`;
                if (!same)
                    entry.grab_focus();
            });
            entry.connect('apply', () => {
                const name = entry.text.trim(), at = names[pick.selected];
                if (!name || /\s/.test(name)) {
                    this._say('A model name can’t be empty or hold spaces.');
                    return;
                }
                if (!this._save(c => (c[tier] = `${at}:${name}`)))
                    return;
                [provider, model] = [at, name];
                pick.subtitle = subtitle;
                this._say(`${title} saved.`);
            });
            this._add(this._tiers, 'tiers', pick);
            this._add(this._tiers, 'tiers', entry);
        }
    }

    _fillProviders() {
        this._reset(this._providers, 'providers');
        const {raw} = readConfig();
        for (const name of [...Object.keys(BUILTIN), ...custom(raw)])
            this._add(this._providers, 'providers', this._providerRow(name, raw.providers?.[name]?.base_url));
    }

    _providerRow(name, url) {
        const row = new Adw.ExpanderRow({title: label(name), use_markup: false, subtitle: 'Reading the keyring…'});
        let keyRows = [], failed = false;

        const add = new Adw.PasswordEntryRow({title: 'Add a key', show_apply_button: true});
        const test = new Adw.ActionRow({title: 'Check the keys', use_markup: false});
        const button = new Gtk.Button({label: 'Test', valign: Gtk.Align.CENTER});
        button.update_property([Gtk.AccessibleProperty.LABEL], [`Test ${label(name)}`]);
        const spinner = new Adw.Spinner({visible: false});
        test.add_suffix(spinner);
        test.add_suffix(button);
        test.activatable_widget = button;

        const show = async () => {
            let keys;
            keyRows.forEach(r => row.remove(r));
            keyRows = [];
            try {
                keys = await readKeys(name);
            } catch (e) {
                console.warn(`mus: keyring: ${e.message}`);
                row.subtitle = 'The keyring is locked or missing, so keys can’t be read or added. '
                    + 'Open this row to try again.';
                add.sensitive = false;
                failed = true;
                return;
            }
            add.sensitive = true;
            failed = false;
            test.subtitle = 'Sends one tiny request with each';
            const local = url && !urlProblem(url) && url.startsWith('http:');
            const count = keys.length === 0 ? local ? 'No key; a local server may not need one' : 'No key'
                : keys.length === 1 ? `1 key, ending in ${tail(keys[0])}`
                    : `${keys.length} keys, ending in ${keys.map(tail).join(', ')}`;
            row.subtitle = url ? `${url}\n${count}` : count;
            [add, test].forEach(r => r.get_parent() && row.remove(r)); // so the keys stay above them
            for (const key of keys) {
                const r = new Adw.ActionRow({title: `Key ending in ${tail(key)}`, use_markup: false});
                r.add_suffix(iconButton('user-trash-symbolic', `Remove the key ending in ${tail(key)}`, () =>
                    confirm(this._window, 'Remove this key?',
                        `Mus will forget the ${label(name)} key ending in ${tail(key)}.`, '_Remove', () => change(old => old.filter(k => k !== key)).catch(logError))));
                keyRows.push(r);
                row.add_row(r);
            }
            row.add_row(add);
            row.add_row(test);
        };
        // always starts from what the keyring holds now; if that can't be read, nothing is written over it
        const change = async fn => {
            try {
                await writeKeys(name, fn(await readKeys(name)));
                return true;
            } catch (e) {
                this._say(`The keyring refused: ${e.message}`);
                return false;
            } finally {
                await show();
            }
        };
        add.connect('apply', async () => {
            const fresh = add.text.split(/[\s,]+/).filter(k => k);
            if (!fresh.length)
                return;
            if (fresh.some(k => !/^[!-~]+$/.test(k))) {
                this._say('That doesn’t look like a key: it has special characters.');
                return;
            }
            add.sensitive = false;
            if (await change(old => [...new Set([...old, ...fresh])])) {
                add.text = '';
                this._say(fresh.length > 1 ? 'Keys saved.' : 'Key saved.');
            }
        });
        button.connect('clicked', async () => {
            const {raw} = readConfig();
            const used = Object.keys(TIERS).map(t => chosen(raw, t)).find(([p]) => p === name);
            button.sensitive = false;
            spinner.visible = true;
            test.subtitle = 'Testing…';
            try {
                const ev = await request({op: 'test_key', provider: name, model: used?.[1] ?? ''});
                if (ev.t === 'ok') {
                    test.subtitle = used ? `Works with ${used[1]}`
                        : `${label(name)} answered. Pick one of its models above, then test again to be sure.`;
                } else {
                    test.subtitle = ev.v ?? 'The test failed.';
                }
            } catch (e) {
                test.subtitle = e.message;
            }
            button.sensitive = true;
            spinner.visible = false;
        });
        if (!(name in BUILTIN))
            row.add_suffix(iconButton('user-trash-symbolic', `Remove ${name}`, () => this._removeProvider(name)));
        row.connect('notify::expanded', () => row.expanded && failed && show().catch(logError));
        show().catch(logError);
        return row;
    }

    _addProvider() {
        const name = new Adw.EntryRow({title: 'Name, such as openrouter or ollama'});
        const url = new Adw.EntryRow({title: 'Address', text: 'https://', input_purpose: Gtk.InputPurpose.URL});
        const list = new Gtk.ListBox({selection_mode: Gtk.SelectionMode.NONE, css_classes: ['boxed-list']});
        list.append(name);
        list.append(url);
        const hint = new Gtk.Label({
            wrap: true, xalign: 0, css_classes: ['caption'], accessible_role: Gtk.AccessibleRole.STATUS,
        });
        const box = new Gtk.Box({orientation: Gtk.Orientation.VERTICAL, spacing: 12});
        box.append(list);
        box.append(hint);
        const d = new Adw.AlertDialog({
            heading: 'Add a provider',
            body: 'Any server with an OpenAI-compatible API. The address usually ends in /v1.',
            extra_child: box, default_response: 'add', close_response: 'cancel',
        });
        d.add_response('cancel', '_Cancel');
        d.add_response('add', '_Add');
        d.set_response_appearance('add', Adw.ResponseAppearance.SUGGESTED);
        const check = () => {
            const n = name.text.trim(), u = url.text.trim();
            const {raw} = readConfig();
            const why = !n ? ' ' : !NAME.test(n) ? 'Use only a-z, 0-9, - and _ in the name.'
                : n in BUILTIN || n in (raw.providers ?? {}) ? `There is already a provider called ${n}.`
                    : u === 'https://' || !u ? ' ' : urlProblem(u);
            hint.label = why ?? ' ';
            d.set_response_enabled('add', !why);
        };
        name.connect('changed', check);
        url.connect('changed', check);
        [name, url].forEach(e => (e.activates_default = true));
        check();
        d.connect('response', (_, r) => {
            const n = name.text.trim(), base_url = url.text.trim().replace(/\/+$/, '');
            if (r !== 'add' || !this._save(c => (c.providers = {...c.providers, [n]: {kind: 'openai', base_url}})))
                return;
            this._fillProviders();
            this._fillTiers();
            this._say(`${n} added. Open it to add a key.`);
        });
        d.present(this._window);
        name.grab_focus();
    }

    _removeProvider(name) {
        const {raw} = readConfig();
        if (Object.keys(TIERS).some(t => chosen(raw, t)[0] === name)) {
            this._say(`${name} is in use. Pick another provider for that model first.`);
            return;
        }
        confirm(this._window, `Remove ${name}?`, 'Its address and its keys are deleted.', '_Remove', async () => {
            try {
                await writeKeys(name, []);
            } catch (e) {
                this._say(`The keyring refused, so ${name} is still here: ${e.message}`);
                return;
            }
            if (this._save(c => delete c.providers?.[name])) {
                this._fillProviders();
                this._fillTiers();
            }
        });
    }

    async _fillSkills() {
        this._reset(this._skills, 'skills');
        const plain = (title, subtitle = '') => {
            const row = this._add(this._skills, 'skills', new Adw.ActionRow({title, subtitle, use_markup: false}));
            row.add_suffix(iconButton('view-refresh-symbolic', 'Try again', () => this._fillSkills().catch(logError)));
        };
        let ev;
        try {
            ev = await request({op: 'skills'}, 10);
        } catch (e) {
            plain('Skills can’t be shown right now', e.message);
            return;
        }
        if (ev.t !== 'skills' || !Array.isArray(ev.v)) {
            plain('Skills can’t be shown right now', ev.v ?? '');
            return;
        }
        if (!ev.v.length)
            plain('No skills yet');
        for (const s of ev.v) {
            const row = new Adw.SwitchRow({
                title: s.name, active: s.enabled, use_markup: false, subtitle_lines: 3,
                subtitle: s.available ? s.description
                    : `${s.description}\nNot in use: the program it needs isn’t installed.`,
            });
            row.connect('notify::active', () => {
                const saved = this._save(c => {
                    const off = new Set(Array.isArray(c.skills_off) ? c.skills_off : []);
                    off[row.active ? 'delete' : 'add'](s.name);
                    c.skills_off = [...off];
                });
                if (!saved)
                    this._fillSkills().catch(logError);
            });
            this._add(this._skills, 'skills', row);
        }
    }

    _shortcutGroup() {
        const settings = this.getSettings(), KEY = 'mus-toggle';
        const group = new Adw.PreferencesGroup({title: 'Shortcut'});
        const row = new Adw.ActionRow({title: 'Open Mus', use_markup: false, activatable: true});
        const reset = iconButton('edit-undo-symbolic', 'Back to the usual shortcut', () => settings.reset(KEY));
        const value = new Gtk.Label({css_classes: ['dim-label']});
        row.add_suffix(reset);
        row.add_suffix(value);
        const show = () => {
            const accels = settings.get_strv(KEY).filter(a => a);
            value.label = accels.map(a => {
                const [ok, key, mods] = Gtk.accelerator_parse(a);
                return ok ? Gtk.accelerator_get_label(key, mods) : a;
            }).join(' or ') || 'Off';
            reset.visible = settings.get_user_value(KEY) !== null;
        };
        const changed = settings.connect(`changed::${KEY}`, show);
        this._window.connect('close-request', () => {
            settings.disconnect(changed);
            return false;
        });
        show();
        row.connect('activated', () => {
            const status = new Adw.StatusPage({
                icon_name: 'preferences-desktop-keyboard-shortcuts-symbolic',
                title: 'Press the new shortcut', css_classes: ['compact'],
                description: 'Hold Super, Ctrl or Alt and press a key. '
                    + 'Esc cancels, Backspace turns the shortcut off.\n\nIf nothing happens, GNOME already uses that combination.',
            });
            const view = new Adw.ToolbarView({content: status});
            view.add_top_bar(new Adw.HeaderBar({show_title: false}));
            const d = new Adw.Dialog({title: 'Change shortcut', content_width: 420, content_height: 400, child: view});
            const keys = new Gtk.EventControllerKey({propagation_phase: Gtk.PropagationPhase.CAPTURE});
            keys.connect('key-pressed', (_, keyval, code, state) => {
                const mods = state & Gtk.accelerator_get_default_mod_mask();
                if (!mods && keyval === Gdk.KEY_Escape) {
                    d.close();
                } else if (!mods && keyval === Gdk.KEY_BackSpace) {
                    settings.set_strv(KEY, []);
                    d.close();
                } else if (mods & ~Gdk.ModifierType.SHIFT_MASK && Gtk.accelerator_valid(keyval, mods)) {
                    settings.set_strv(KEY, [Gtk.accelerator_name(Gdk.keyval_to_lower(keyval), mods)]);
                    d.close();
                } else if (!mods && [Gdk.KEY_Tab, Gdk.KEY_Return, Gdk.KEY_space].includes(keyval)) {
                    return Gdk.EVENT_PROPAGATE; // the close button stays reachable
                }
                return Gdk.EVENT_STOP;
            });
            d.add_controller(keys);
            d.present(this._window);
        });
        group.add(row);
        return group;
    }

    _filesGroup() {
        const group = new Adw.PreferencesGroup({title: 'Files'});
        // the old name is opened while the daemon hasn't renamed it yet: an empty new file would hide its contents
        for (const [title, subtitle, file, before] of [
            ['What Mus knows', 'mus.md: facts and corrections', 'mus.md', 'notes.md'],
            ['How Mus answers', 'personality.md: length, tone, language', 'personality.md', 'prefs.md'],
            ['Settings folder', DIR.replace(GLib.get_home_dir(), '~'), null, null],
        ]) {
            const row = new Adw.ActionRow({title, subtitle, activatable: true, use_markup: false});
            row.add_suffix(new Gtk.Image({
                icon_name: 'adw-external-link-symbolic', accessible_role: Gtk.AccessibleRole.PRESENTATION,
            }));
            row.connect('activated', async () => {
                try {
                    GLib.mkdir_with_parents(DIR, 0o700);
                    const at = n => Gio.File.new_for_path(GLib.build_filenamev([DIR, n]));
                    let target = Gio.File.new_for_path(DIR);
                    if (file) {
                        target = at(file);
                        if (!target.query_exists(null) && at(before).query_exists(null))
                            target = at(before);
                        else if (!target.query_exists(null))
                            target.create(Gio.FileCreateFlags.PRIVATE, null).close(null);
                    }
                    await new Gtk.FileLauncher({file: target}).launch(this._window, null);
                } catch (e) {
                    this._say(`Couldn’t open it: ${e.message}`);
                }
            });
            group.add(row);
        }
        return group;
    }
}
