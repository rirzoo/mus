// What one turn of a chat looks like: the answer, the plan, what changed, and an offer to remember something.
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';

const KINDS = [
    [/\.(jpe?g|png|gif|webp|heic|avif|svg|bmp|tiff?)$/i, 'images'],
    [/\.(mp4|mkv|mov|webm|avi)$/i, 'videos'],
    [/\.(mp3|flac|ogg|opus|wav|m4a)$/i, 'audio files'],
    [/\.pdf$/i, 'PDFs'],
    [/[^/]\.\w{1,5}$/, 'files'],
];
const GROUPS = {  // op: how many of them read as one line
    move: (n, dir) => `Moved ${n} to ${dir}`,
    rename: (n, dir) => `Renamed ${n} in ${dir}`,
    copy: (n, dir) => `Copied ${n} to ${dir}`,
    create: (n, dir) => `Created ${n} in ${dir}`,
    overwrite: (n, dir) => `Replaced ${n} in ${dir}`,
    edit: (n, dir) => `Edited ${n} in ${dir}`,
    link: (n, dir) => `Linked ${n} in ${dir}`,
    trash: (n, dir) => `Moved ${n} from ${dir} to the trash`,
    delete: (n, dir) => `Deleted ${n} from ${dir}`,
};
const GROUP_FROM = 4;  // up to three lines are quicker to read than a summary

// Text from the daemon, safe to show. A NUL would cut the string short and a direction mark can make a command read
// as another one, so both are spelled out. Anything that isn't text becomes ''.
export function plain(v) {
    if (typeof v !== 'string')
        return '';
    return v.toWellFormed().replace(/\r\n/g, '\n')
        // eslint-disable-next-line no-control-regex
        .replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028-\u202e\u2060-\u2069\ufeff]/g,
            c => `\\x${c.charCodeAt(0).toString(16).padStart(2, '0')}`);
}

export const list = v => (Array.isArray(v) ? v : []);

// `code` and **bold**. Code is split out first: if the two overlapped the markup would be invalid and show nothing.
export function markup(text) {
    return text.split(/(`[^`\n]+`)/).map((part, i) => {
        const safe = GLib.markup_escape_text(i % 2 ? part.slice(1, -1) : part, -1);
        return i % 2 ? `<tt>${safe}</tt>` : safe.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
    }).join('');
}

// a label that wraps anywhere, so a long path is never cut
export function label(style, text = '') {
    const l = new St.Label({style_class: style, text});
    l.clutter_text.set({line_wrap: true, line_wrap_mode: Pango.WrapMode.WORD_CHAR,
        ellipsize: Pango.EllipsizeMode.NONE});
    return l;
}

export function button(style, text, onClick) {
    const b = new St.Button({style_class: style, label: text, can_focus: true, x_align: Clutter.ActorAlign.START});
    b.connect('clicked', () => onClick(b));
    return b;
}

const column = style => new St.BoxLayout({style_class: style, vertical: true, x_expand: true});
const row = style => new St.BoxLayout({style_class: style, x_expand: true});

// a button that shows and hides the text under it
function toggle(what, target) {
    target.hide();
    return button('mus-link', `Show ${what}`, b => {
        target.visible = !target.visible;
        b.label = `${target.visible ? 'Hide' : 'Show'} ${what}`;
    });
}

const dirname = p => p.replace(/\/[^/]*\/?$/, '') || '/';

// does this line name this path itself, and not just a longer path that starts the same way?
function names(line, path) {
    for (let i = line.indexOf(path); path && i >= 0; i = line.indexOf(path, i + 1)) {
        if (!/^(\/|[\w-]|\.\w)/.test(line.slice(i + path.length)))
            return true;
    }
    return false;
}

// Receipt items as lines to show: [{text, all}], where `all` holds the single lines behind a summary.
export function summarize(items, problems, undoable) {
    const groups = new Map();
    for (const it of items) {
        const src = plain(it?.src), dst = plain(it?.dst), text = plain(it?.text);
        if (!text)
            continue;
        const at = src || dst;
        // a problem names this file: whatever the item says, don't call it done
        const doubt = problems.some(p => p.includes(text) || names(p, src) || names(p, dst));
        let op = Object.hasOwn(GROUPS, it.op) ? it.op : '';
        const dir = dirname(['trash', 'delete'].includes(op) ? at : dst || src);
        if (op === 'move' && src && dirname(src) === dir)
            op = 'rename';
        const fixed = undoable && it.undoable === false ? ' (can\'t be undone)' : '';  // else one line says it for all
        const line = (doubt ? `Not confirmed: ${text}` : text) + fixed;
        const key = doubt || !op || !at ? `one ${groups.size}` : `${op} ${fixed} ${dir}`;
        if (!groups.has(key))
            groups.set(key, {op, dir, paths: [], lines: [], fixed, doubt});
        groups.get(key).paths.push(at);
        groups.get(key).lines.push(line);
    }
    return [...groups.values()].flatMap(g => {
        if (g.lines.length < GROUP_FROM)
            return g.lines.map(text => ({text, doubt: g.doubt}));
        const kind = KINDS.find(([re]) => g.paths.every(p => re.test(p)))?.[1] ?? 'items';
        const text = GROUPS[g.op](`${g.lines.length} ${kind}`, g.dir) + g.fixed;
        return [{text, all: g.lines}];
    });
}

// Mus's side of one exchange. `act` is what its buttons do: undo(run, cb), save(line, cb), copy(text), choose(path).
export class Turn {
    constructor(act) {
        this._act = act;
        this._runs = new Map();  // run id: its command, until its receipt comes
        this._quiet = [];        // commands that changed no files
        this._steps = [];
        this.problems = 0;
        this.box = column('mus-turn');
        this.box.hide();
        this._plan = column('mus-plan');
        this._plan.hide();
        this._cards = column('mus-cards');
        this._cards.hide();
        this._text = label('mus-answer');
        this._text.reactive = true;
        this._text.hide();
        this._text.connect('button-press-event', () => this._act.copy(this.text));
        this._tail = column('mus-cards');
        this._tail.hide();
        for (const w of [this._plan, this._cards, this._text, this._tail])
            this.box.add_child(w);
        this.setText('');
    }

    setText(text) {
        this.text = text;
        this._text.clutter_text.set_markup(markup(text.trim()));
        this._text.visible = !!text.trim();
        if (this._text.visible)
            this.box.show();
    }

    // the events that leave something on screen; the rest only move the face and the status line
    add(ev) {
        if (ev.t === 'plan')
            this._setPlan(list(ev.steps).map(plain).filter(s => s));
        else if (ev.t === 'step')
            this._setStep(ev.n);
        else if (ev.t === 'run' && ev.run)
            this._runs.set(ev.run, plain(ev.cmd));
        else if (ev.t === 'receipt')
            this._receipt(ev);
        else if (ev.t === 'note' && plain(ev.line).trim())
            this._note(plain(ev.line));
        else if (ev.t === 'ask')
            this._ask(ev);
    }

    // the turn is over: anything still without a receipt has to say so
    end() {
        for (const cmd of this._runs.values())
            this._card([label('mus-dim', 'There\'s no record of what this command changed.')], [], cmd);
        this._runs.clear();
        for (const s of this._steps)
            s.row.remove_style_class_name('mus-step-now');
    }

    fail(text) {
        this._put(this._tail, label('mus-problem', text));
    }

    _put(where, w) {
        where.add_child(w);
        where.show();
        this.box.show();
    }

    _setPlan(steps) {
        this._plan.destroy_all_children();
        this._steps = steps.map((text, i) => {
            const r = row('mus-step');
            r.add_child(new St.Label({style_class: 'mus-step-n', text: `${i + 1}`,
                y_align: Clutter.ActorAlign.START}));
            const l = label('mus-step-text', text);
            l.x_expand = true;
            r.add_child(l);
            this._plan.add_child(r);
            return {row: r};
        });
        this._plan.visible = !!steps.length;
        if (steps.length)
            this.box.show();
        this._setStep(this._step);
    }

    _setStep(n) {
        this._step = n;
        for (const [i, s] of this._steps.entries()) {
            s.row.remove_style_class_name('mus-step-now');
            s.row.remove_style_class_name('mus-step-past');
            if (i === n)
                s.row.add_style_class_name('mus-step-now');
            else if (i < n)
                s.row.add_style_class_name('mus-step-past');
        }
    }

    _receipt(ev) {
        const cmd = this._runs.get(ev.run) ?? '';
        this._runs.delete(ev.run);
        const problems = list(ev.problems).map(plain).filter(p => p);
        const lines = summarize(list(ev.items), problems, ev.undoable === true);
        this.problems += problems.length;
        if (!lines.length && !problems.length) {
            this._addQuiet(cmd);
            return;
        }
        const rows = [];
        for (const {text, all, doubt} of lines) {
            rows.push(label(doubt ? 'mus-doubt' : '', text));
            if (all) {
                const every = label('mus-dim', all.join('\n'));
                rows.push(toggle(`all ${all.length}`, every), every);
            }
        }
        if (problems.length) {  // last, right above the buttons: that's the part in view
            const box = column('mus-problem');
            box.add_child(label('mus-strong',
                problems.length === 1 ? 'This went wrong' : `${problems.length} things went wrong`));
            problems.forEach(p => box.add_child(label('', p)));
            rows.push(box);
        }
        const buttons = [];
        if (ev.undoable === true && ev.run)
            buttons.push(this._undoButton(ev.run, rows));
        else if (plain(ev.undone)) {  // an old chat: this was undone back then
            rows.forEach(r => r.add_style_class_name('mus-undone'));
            rows.push(label('mus-strong', plain(ev.undone)));
        } else if (lines.length)
            rows.push(label('mus-dim', 'Can\'t be undone'));
        this._card(rows, buttons, cmd);
    }

    _undoButton(run, rows) {
        return button('mus-btn mus-small', 'Undo', b => {
            b.reactive = false;
            this._act.undo(run, (ok, text) => {
                b.reactive = true;
                const card = b.get_parent().get_parent();
                card.get_children().filter(c => c.undoSays).forEach(c => c.destroy());
                const says = label(ok ? 'mus-strong' : 'mus-problem', text);
                says.undoSays = true;
                card.insert_child_below(says, b.get_parent());
                if (ok) {
                    rows.forEach(r => r.add_style_class_name('mus-undone'));
                    b.hide();
                }
            });
        });
    }

    _card(rows, buttons, cmd) {
        const card = column('mus-card');
        rows.forEach(r => card.add_child(r));
        const bar = row('mus-bar');
        buttons.forEach(b => bar.add_child(b));
        const cmds = label('mus-cmd', cmd.trim());
        if (cmd.trim())
            bar.add_child(toggle('commands', cmds));
        else
            cmds.hide();
        card.add_child(bar);
        card.add_child(cmds);
        this._put(this._cards, card);
    }

    // several places fit: one button each, with the full path
    _ask(ev) {
        const says = plain(ev.v), options = list(ev.options).map(plain).filter(o => o);
        if (!options.length || !this._act.choose) {
            this.setText(this.text.includes(says) ? this.text : `${this.text.trim()}\n\n${says}`);
            return;
        }
        this.setText(says.split('\n')[0]);
        const box = column('mus-choices');
        for (const o of options) {
            const b = button('mus-btn mus-choice', '', () => {
                box.get_children().forEach(c => (c.reactive = c.can_focus = false));
                b.add_style_class_name('mus-chosen');
                this._act.choose(o);
            });
            b.child = label('', o);
            b.accessible_name = o;
            b.x_expand = true;
            b.x_align = Clutter.ActorAlign.FILL;
            box.add_child(b);
        }
        this._put(this._tail, box);
    }

    // looking things up changes nothing: one quiet link covers all of those commands
    _addQuiet(cmd) {
        if (!cmd.trim())
            return;
        this._quiet.push(cmd.trim());
        if (!this._quietCmd) {
            this._quietCmd = label('mus-cmd');
            this._put(this._tail, toggle('commands', this._quietCmd));
            this._put(this._tail, this._quietCmd);
        }
        this._quietCmd.text = this._quiet.join('\n\n');
    }

    _note(line) {
        const card = column('mus-card');
        card.add_child(label('mus-strong', 'Remember this?'));
        card.add_child(label('', line));
        const says = label('mus-dim');
        says.hide();
        card.add_child(says);
        const bar = row('mus-bar');
        bar.add_child(button('mus-btn mus-small', 'Save', b => {
            b.reactive = false;
            this._act.save(line, (ok, text) => {
                b.reactive = true;
                says.text = text;
                says.show();
                if (ok)
                    bar.destroy();
            });
        }));
        bar.add_child(button('mus-link', 'Dismiss', () => card.destroy()));
        card.add_child(bar);
        this._put(this._tail, card);
    }
}
