// The popup: where it sits, the prompt, the answer, approvals and keys.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {send, write} from './client.js';
import {EAR, FAIL, Mouse, TAIL} from './mouse.js';

const W_TALL = 262;   // vertical edges: narrow and tall
const W_WIDE = 388;   // horizontal edges: wide and short
const W_SQUARE = 316; // corners: compact
const PAD = 10;       // gap to the screen edge
const SHOW_MS = 1200;  // a reason face stays at least this long, so a quick retry is still seen
const DOWN = 'Mus isn\'t running. Start it with: systemctl --user start mus';
const OFFLINE = 'You\'re offline. Remembered answers still work.';

function markup(text) {
    return GLib.markup_escape_text(text, -1)
        .replace(/`([^`\n]+)`/g, '<tt>$1</tt>')
        .replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
}

export class Popup extends Mouse {
    constructor() {
        super();
        this._details = '';          // what went wrong, in words; Ctrl+D shows it
        this._gotFirst = false;
        this._ttftMs = 0;
        this._run = null;
        this._answer = '';

        this._entry = new St.Entry({style_class: 'mus-entry', hint_text: 'What\'s the errand?', can_focus: true, x_expand: true});
        this._entry.clutter_text.connect('activate', () => (this._pending ? this._reply(true) : this._submit(false)));
        this._status = new St.Label({style_class: 'mus-status', visible: false});
        this._status.clutter_text.line_wrap = true;

        this._approve = new St.BoxLayout({style_class: 'mus-approve', vertical: true, visible: false});
        this._approveCmd = new St.Label({style_class: 'mus-approve-cmd'});
        this._approveCmd.clutter_text.line_wrap = true;
        const row = new St.BoxLayout({style_class: 'mus-approve-row', x_align: Clutter.ActorAlign.END});
        const allow = new St.Button({style_class: 'mus-btn mus-allow', label: 'Allow', can_focus: true});
        const deny = new St.Button({style_class: 'mus-btn mus-deny', label: 'Deny', can_focus: true});
        allow.connect('clicked', () => this._reply(true));
        deny.connect('clicked', () => this._reply(false));
        row.add_child(deny);
        row.add_child(allow);
        const title = new St.Label({style_class: 'mus-approve-title', text: 'Needs root or can\'t be undone. Allow for this errand?'});
        title.clutter_text.line_wrap = true;
        this._approve.add_child(title);
        this._approve.add_child(this._approveCmd);
        this._approve.add_child(row);

        this._scroll = new St.ScrollView({style_class: 'mus-answer-box', visible: false,
            hscrollbar_policy: St.PolicyType.NEVER, vscrollbar_policy: St.PolicyType.AUTOMATIC});
        const box = new St.BoxLayout({vertical: true});
        this._label = new St.Label({style_class: 'mus-answer', reactive: true});
        this._label.clutter_text.line_wrap = true;
        this._label.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
        this._label.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        this._label.connect('button-press-event', () => this._copy());
        box.add_child(this._label);
        this._scroll.set_child(box);

        for (const w of [this._mug, this._entry, this._status, this._approve, this._scroll])
            this._face.add_child(w);
        this._close = new St.Button({style_class: 'mus-close', label: '×', accessible_name: 'Close Mus', y: 30});
        this._close.connect('clicked', () => this.hide());
        for (const w of [this._tail, ...this._ears, this._face, this._close])
            this.actor.add_child(w);

        this.actor.connect('key-press-event', (a, ev) => this._onKey(ev));
        this.actor.connect('captured-event', (a, ev) => this._onPress(ev));
        this._face.connect('notify::height', () => this._layoutTail());
        this.actor.connect('notify::height', () => this._clamp());
        this._net = Gio.NetworkMonitor.get_default();
        this._netId = this._net.connect('network-changed', () => this._checkNet());
    }

    toggle() {
        if (this.actor.visible && !this._leaving)
            this.hide();
        else
            this.show();
    }

    show() {
        if (this.actor.visible && !this._leaving)
            return;
        this.actor.remove_all_transitions();  // reopened mid-exit: stop the exit (its onStopped hides) and come back
        if (!this._run && !this._pending) {
            this._entry.text = '';
            this._setAnswer('');
            this._setStatus('');
            this._details = '';
            this._greet();
        }
        this._place();
        this.actor.show();
        this._checkNet();
        this._scheduleBlink();
        this._takeKeys();
        this.actor.ease({translation_x: 0, translation_y: 0, duration: 220, mode: Clutter.AnimationMode.EASE_OUT_BACK});
        this._send({warm: true}, () => {}, () => {});
    }

    hide() {
        this._clearTimer('blink');
        this._clearTimer('blinkoff');
        this._clearTimer('relax');
        this._blinking = false;
        this._releaseKeys();
        this._leaving = true;
        this.actor.ease({...this._offscreen(), duration: 150, mode: Clutter.AnimationMode.EASE_IN_QUAD,
            onStopped: () => {
                this._leaving = false;
                this.actor.hide();
            }});
    }

    // Only Esc, Super+M and × close Mus. A click elsewhere just hands the keyboard and mouse back to the desktop.
    _takeKeys() {
        this._grab ??= Main.pushModal(this.actor, {actionMode: Shell.ActionMode.POPUP});
        this._entry.grab_key_focus();
    }

    _releaseKeys() {
        if (this._grab)
            Main.popModal(this._grab);
        this._grab = null;
    }

    // pick a random edge, and let the aspect follow it: tall on the sides, wide on top/bottom, compact in corners
    _place() {
        const mon = Main.layoutManager.currentMonitor;
        const wa = Main.layoutManager.getWorkAreaForMonitor(mon.index);
        const edge = ['left', 'right', 'top', 'bottom'][Math.floor(Math.random() * 4)];
        const vert = edge === 'left' || edge === 'right';
        const corner = Math.random() < 0.3;   // sometimes hug a corner instead of sliding along the edge
        const [w, cls] = corner ? [W_SQUARE, 'mus-square']
            : vert ? [W_TALL, 'mus-tall'] : [W_WIDE, 'mus-wide'];
        this._w = w;
        this._face.width = w - TAIL + 14;
        this._setAspect(cls);
        const tailLeft = edge === 'left' || (edge !== 'right' && Math.random() < 0.5);
        this._layout(tailLeft);
        const [, h] = this.actor.get_preferred_height(w);
        const far = Math.random() < 0.5;       // which corner, when hugging one
        const slide = () => 0.15 + Math.random() * 0.7;  // keep off the extreme ends
        let x, y;
        if (vert) {
            x = edge === 'left' ? wa.x + PAD : wa.x + wa.width - w - PAD;
            y = corner ? (far ? wa.y + PAD : wa.y + wa.height - h - PAD)
                : wa.y + slide() * (wa.height - h);
        } else {
            y = edge === 'top' ? wa.y + PAD : wa.y + wa.height - h - PAD;
            x = corner ? (far ? wa.x + PAD : wa.x + wa.width - w - PAD)
                : wa.x + slide() * (wa.width - w);
        }
        this._edge = {edge, mon, wa};
        this.actor.set_position(Math.round(x), Math.round(y));
        const off = this._offscreen();
        this.actor.translation_x = off.translation_x;
        this.actor.translation_y = off.translation_y;
    }

    _setAspect(cls) {
        for (const c of ['mus-tall', 'mus-wide', 'mus-square'])
            this._face.remove_style_class_name(c);
        this._face.add_style_class_name(cls);
    }

    _offscreen() {
        const {edge, mon} = this._edge;
        const [x, y] = this.actor.get_position();
        const [w, h] = this.actor.get_size();
        return {
            translation_x: edge === 'left' ? mon.x - x - w : edge === 'right' ? mon.x + mon.width - x : 0,
            translation_y: edge === 'top' ? mon.y - y - h : edge === 'bottom' ? mon.y + mon.height - y : 0,
        };
    }

    // the face grows as the answer streams in: keep it on screen, and glued to the bottom edge if it came from there
    _clamp() {
        if (!this._edge || !this.actor.visible)
            return;
        const {edge, wa} = this._edge;
        const h = this.actor.height;
        let [x, y] = this.actor.get_position();
        if (edge === 'bottom' || y + h > wa.y + wa.height - PAD)
            y = Math.max(wa.y + PAD, wa.y + wa.height - h - PAD);
        this.actor.set_position(x, y);
    }

    _layout(tailLeft) {
        this._tailLeft = tailLeft;
        const faceX = tailLeft ? TAIL - 14 : 0;
        this._face.x = faceX;
        this._ears[0].set_position(faceX + 8, 0);
        this._ears[1].set_position(faceX + this._face.width - EAR - 8, 0);
        this._close.x = faceX + this._face.width - 40;
        this._tail.x = tailLeft ? 0 : faceX + this._face.width - 14;
        this._tail.queue_repaint();
        this._layoutTail();
    }

    // a different face each time it scurries in
    _greet() {
        const moods = ['idle', 'happy', 'wide', 'sleepy', 'curious'];
        const g = moods[Math.floor(Math.random() * moods.length)];
        this._lookX = g === 'curious' ? (Math.random() < 0.5 ? -1 : 1) : 0;
        this._setMood(g);
        this._setTrait('none');
        // wear the greeting for a moment, then settle to idle (where it blinks)
        this._timer('relax', 1800, () => {
            if (!this._run && !this._pending && this.actor.visible)
                this._setMood('idle');
            return GLib.SOURCE_REMOVE;
        });
    }

    _setStatus(text, style = '') {  // style: '', 'error' or 'hint'
        this._status.text = text;
        this._status.visible = !!text;
        for (const s of ['error', 'hint']) {
            if (s === style)
                this._status.add_style_class_name(`mus-status-${s}`);
            else
                this._status.remove_style_class_name(`mus-status-${s}`);
        }
    }

    _setAnswer(text) {
        this._answer = text;
        this._label.clutter_text.set_markup(markup(text.trim()));
        this._scroll.visible = !!text.trim();
    }

    _copy() {
        const code = this._answer.match(/`([^`\n]+)`/);
        const text = code ? code[1] : this._answer.trim();
        if (!text)
            return Clutter.EVENT_PROPAGATE;
        St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, text);
        this._setStatus(code ? `Copied ${text}` : 'Copied the answer');
        return Clutter.EVENT_STOP;
    }

    _onKey(ev) {
        const sym = ev.get_key_symbol();
        if (sym === Clutter.KEY_Escape) {
            if (this._pending)
                this._reply(false);
            else
                this.hide();
            return Clutter.EVENT_STOP;
        }
        const ctrl = ev.get_state() & Clutter.ModifierType.CONTROL_MASK;
        if (ctrl && (sym === Clutter.KEY_r || sym === Clutter.KEY_R)) {
            this._submit(true);
            return Clutter.EVENT_STOP;
        }
        if (ctrl && (sym === Clutter.KEY_d || sym === Clutter.KEY_D) && this._details) {  // the face said something's wrong; say what
            if (this._status.text === this._details)
                this._setStatus('Ctrl+D for details', 'hint');
            else
                this._setStatus(this._details, 'error');
            return Clutter.EVENT_STOP;
        }
        return Clutter.EVENT_PROPAGATE;
    }

    _onPress(ev) {
        if (ev.type() !== Clutter.EventType.BUTTON_PRESS || this._leaving)
            return Clutter.EVENT_PROPAGATE;
        const [ex, ey] = ev.get_coords();
        const [x, y] = this.actor.get_transformed_position();
        const [w, h] = this.actor.get_transformed_size();
        if (ex >= x && ey >= y && ex <= x + w && ey <= y + h) {
            if (!this._grab)
                this._takeKeys();
            return Clutter.EVENT_PROPAGATE;
        }
        this._releaseKeys();
        return Clutter.EVENT_STOP;
    }

    _submit(fresh) {
        const prompt = this._entry.text.trim() || (fresh ? this._lastPrompt : '');
        if (!prompt)
            return;
        this._lastPrompt = prompt;
        this._cancel();
        this._ran = false;
        this._details = '';
        this._setAnswer('');
        this._setStatus('Thinking');
        this._clearTimer('relax');       // stay thinking; don't settle to idle mid-errand
        this._t0 = GLib.get_monotonic_time();
        this._gotFirst = false;
        this._why = '';
        this._waitKey = '';
        this._wait();
        const run = this._send({prompt, fresh, interactive: true}, ev => this._onEvent(ev, run), () => {
            if (this._run === run && !run.finished)
                this._fail('Mus stopped before finishing. Check it with: journalctl --user -u mus');
        });
        this._run = run;
        this._timer('mood', 500, () => {   // the face moves along as the wait gets longer
            if (this._run === run && !this._pending)
                this._wait();
            return GLib.SOURCE_CONTINUE;
        });
    }

    _onEvent(ev, run) {
        if (this._run !== run)
            return;
        if (!this._gotFirst && (['text', 'run', 'approve', 'done'].includes(ev.t) || ev.why === 'work')) {
            this._gotFirst = true;
            this._ttftMs = (GLib.get_monotonic_time() - this._t0) / 1000;  // time to first token
        }
        if (ev.t === 'wait') {
            // 'work' means the model started: a slow start, the network or a key swap is behind it now.
            // A retry keeps its face until the next script runs.
            const why = ev.why === 'work' ? (this._why === 'retry' ? 'retry' : '') : ev.why;
            if (why && why !== this._why)
                this._whyAt = GLib.get_monotonic_time();
            if (ev.v)
                this._setStatus(ev.v);
            else if (this._why && !why)
                this._setStatus('Thinking');
            this._why = why;
            this._wait();
        } else if (ev.t === 'text') {
            this._setAnswer(this._answer + ev.v);
        } else if (ev.t === 'run') {
            this._ran = true;
            this._why = '';
            const line = ev.cmd.trim().split('\n').find(l => !/^set -e/.test(l.trim())) || '';
            this._setStatus(`Running ${line.length > 60 ? `${line.slice(0, 60)}…` : line}`);
        } else if (ev.t === 'approve') {
            this._pending = true;
            this._approveCmd.text = ev.cmd.trim().split('\n').slice(0, 6).join('\n');
            this._approve.show();
            this._setMood('wide');
            this._setStatus('');
            this.show();
            this._entry.grab_key_focus();
        } else if (ev.t === 'done') {
            run.finished = true;
            this._run = null;
            if (ev.v)
                this._setAnswer(ev.v);
            const trait = ev.cached ? 'bolt'
                : this._ttftMs < 600 ? 'blush' : this._ttftMs > 1800 ? 'sweat' : 'none';
            const happy = () => {
                this._setMood('happy');
                this._setTrait(trait);
                return GLib.SOURCE_REMOVE;
            };
            // a reason face that only just showed (a quick retry) stays up long enough to be seen
            const shown = this._why ? (GLib.get_monotonic_time() - this._whyAt) / 1000 : SHOW_MS;
            if (shown < SHOW_MS) {
                this._timer('mood', SHOW_MS - shown, happy);
            } else {
                this._clearTimer('mood');
                happy();
            }
            this._setStatus(ev.cached ? 'Remembered. Ctrl+R asks again' : this._ran ? 'Done' : '');
            if (!this.actor.visible)
                Main.notify('Mus', this._answer.trim() || 'Done');
        } else if (ev.t === 'error') {
            run.finished = true;
            this._run = null;
            this._fail(ev.v, ev.why);
        }
    }

    _fail(msg, why = '') {
        this._run = null;
        this._clearTimer('mood');
        this._trouble(why, msg);
        if (!this.actor.visible)
            Main.notify('Mus', msg);
    }

    // something's wrong: the face says what kind of wrong, and Ctrl+D gives the words
    _trouble(why, details) {
        this._clearTimer('relax');
        const [mood, trait] = FAIL[why] ?? ['sad', 'scar'];
        this._setMood(mood);
        this._setTrait(trait);
        this._details = details;
        this._setStatus('Ctrl+D for details', 'hint');
    }

    // while idle, the face shows whether there's a network: offline, only remembered answers work
    _checkNet() {
        if (!this.actor.visible || this._run || this._pending)
            return;
        if (!this._net.network_available) {
            this._trouble('network', OFFLINE);
        } else if (this._details === OFFLINE) {
            this._details = '';
            this._setStatus('');
            this._setMood('idle');
            this._setTrait('none');
        }
    }

    _reply(ok) {
        if (!this._pending || !this._run?.conn)
            return;
        this._pending = false;
        this._approve.hide();
        this._t0 = GLib.get_monotonic_time();  // time spent deciding isn't Mus being slow
        this._waitKey = '';
        this._wait();
        this._setStatus(ok ? 'Allowed for this errand' : 'Denied');
        write(this._run, {approve: ok});
    }

    _cancel() {
        if (this._run) {
            this._run.cancellable.cancel();
            this._run.conn?.close(null);
            this._run = null;
        }
        this._clearTimer('mood');
        this._pending = false;
        this._approve.hide();
    }

    destroy() {
        this._net.disconnect(this._netId);
        this._cancel();
        for (const id of this._timers)
            GLib.source_remove(id);
        this._timers.clear();
        this._releaseKeys();
        this.actor.destroy();
    }

    _send(req, onEvent, onEnd) {
        return send(req, onEvent, onEnd, (why, msg) => {
            if (why === 'lost')
                this._fail(`Lost Mus mid-errand: ${msg}`);
            else if (!req.warm)
                this._fail(DOWN, 'down');
            else if (!this._run && !this._pending)  // found out on opening: show it before the prompt is typed
                this._trouble('down', DOWN);
        });
    }
}
