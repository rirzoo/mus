// The popup: where it sits, the chat, approvals, history and keys.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';

import {drop, send} from './client.js';
import {EAR, FAIL, Mouse, TAIL} from './mouse.js';
import {button, label, list, plain, Turn} from './transcript.js';

// width by shape: [an empty chat, one with something in it]
const WIDTHS = {
    'mus-tall': [262, 336],    // vertical edges: narrow and tall
    'mus-wide': [388, 440],    // horizontal edges: wide and short
    'mus-square': [316, 356],  // corners: compact
};
const PAD = 10;       // gap to the screen edge
const SHARE = 0.72;   // how much of the work area's height a long chat may fill before it scrolls
const SHOW_MS = 1200;  // a reason face stays at least this long, so a quick retry is still seen
const SETTLE_MS = 500;  // a click meant for something else can't allow a card that just appeared under the pointer
const DOWN = 'Mus isn\'t running. Start it with: systemctl --user start mus';
const LOST = 'Mus stopped before finishing. Check it with: journalctl --user -u mus';
const STALE = 'This chat is busy or was deleted. Ctrl+N starts a new one.';
const UNSAID = 'Something went wrong, and Mus didn\'t say what';
const OFFLINE = 'You\'re offline. Remembered answers still work.';
const ENDS = ['done', 'error', 'stopped', 'ask'];

// a task that ended with the popup closed; kept here so it outlives the screen lock, which disables the extension
let lastTask = null;

const goodId = v => (typeof v === 'string' && v !== '') || typeof v === 'number';
const chatOf = v => (goodId(v?.chat) ? {chat: v.chat, title: plain(v.title)} : null);

// addresses and files come as one string or a list of them; anything else means the preview can't be trusted
function lines(v) {
    const all = v === null || v === undefined ? [] : Array.isArray(v) ? v : [v];
    return all.every(x => typeof x === 'string') ? all.map(plain).filter(x => x) : null;
}

function mailRows(mail) {
    if (!mail || typeof mail !== 'object')
        return null;
    const rows = [['From', 'account'], ['To', 'to'], ['Cc', 'cc'], ['Bcc', 'bcc'], ['Subject', 'subject'],
        ['Files', 'files'], ['', 'body']].map(([name, field]) => [name, lines(mail[field])]);
    if (rows[0][1]?.length === 0)
        rows[0][1].push('default account');
    return rows.some(([, v]) => !v) || !rows[1][1].length ? null : rows;
}

function ago(updated) {
    const ms = typeof updated === 'number' ? updated * 1000 : Date.parse(updated);
    if (!Number.isFinite(ms))
        return '';
    const min = Math.floor((Date.now() - ms) / 60000);
    return min < 1 ? 'now' : min < 60 ? `${min} min` : min < 1440 ? `${Math.floor(min / 60)} h`
        : min < 10080 ? `${Math.floor(min / 1440)} d` : new Date(ms).toLocaleDateString();
}

export class Popup extends Mouse {
    constructor(openSettings) {
        super();
        this._openSettings = openSettings;
        this._details = '';          // what went wrong, in words; Ctrl+D shows it
        this._gotFirst = false;
        this._ttftMs = 0;
        this._run = null;            // the stream of the task in this chat
        this._runs = new Set();      // every open stream, this chat's or not
        this._reqs = new Set();      // short requests waiting for their one reply
        this._notes = new Map();     // chat id: its notification
        this._chat = null;
        this._pending = null;        // the approval on screen
        this._loading = false;
        this._saved = new Set();     // notes already dealt with, so reopening a chat doesn't offer them again
        this._seq = 0;               // goes up whenever the view moves on, so a late reply can't undo it

        this._entry = new St.Entry({style_class: 'mus-entry', hint_text: 'What\'s the errand?', can_focus: true,
            x_expand: true});
        this._entry.clutter_text.connect('activate', () => this._submit(false));
        this._status = label('mus-status');
        this._status.set({x_expand: true, y_align: Clutter.ActorAlign.CENTER});
        this._stop = button('mus-btn mus-stop', 'Stop', () => this._stopRun());
        this._stop.y_align = Clutter.ActorAlign.CENTER;
        this._foot = new St.BoxLayout({style_class: 'mus-foot', visible: false});
        this._foot.add_child(this._status);
        this._foot.add_child(this._stop);
        this._link = button('mus-last', '', () => this._openChat(this._linkChat));
        this._link.child.x_align = Clutter.ActorAlign.START;
        this._link.hide();

        this._feed = new St.BoxLayout({style_class: 'mus-feed', vertical: true});
        this._scroll = this._scroller(this._feed);
        this._stick = true;          // follow new text, until the user scrolls up
        const adj = this._scroll.vadjustment;
        adj.connect('notify::value', () => (this._stick = adj.value + adj.page_size >= adj.upper - 8));
        adj.connect('changed', () => {
            if (this._stick)
                adj.value = adj.upper - adj.page_size;
        });

        this._buildApproval();
        this._buildHistory();
        for (const w of [this._mug, this._history, this._scroll, this._approve, this._entry, this._foot, this._link])
            this._face.add_child(w);
        const icon = (name, says, fn) => {
            const b = new St.Button({style_class: 'mus-icon', child: new St.Icon({icon_name: name}),
                accessible_name: says, can_focus: true, y: 30});
            b.connect('clicked', fn);
            return b;
        };
        this._historyBtn = icon('document-open-recent-symbolic', 'Past chats', () => this._toggleHistory());
        this._newBtn = icon('list-add-symbolic', 'New chat', () => this._newChat());
        this._settingsBtn = icon('preferences-system-symbolic', 'Settings', () => {
            this._releaseKeys();
            this._openSettings();
        });
        this._close = icon('window-close-symbolic', 'Close Mus', () => this.hide());
        this._icons = [this._historyBtn, this._newBtn, this._settingsBtn, this._close];
        for (const w of [this._tail, ...this._ears, this._face, ...this._icons])
            this.actor.add_child(w);
        global.focus_manager.add_group(this.actor);  // Tab and arrows move between the buttons

        this.actor.connect('key-press-event', (a, ev) => this._onKey(ev));
        this.actor.connect('captured-event', (a, ev) => this._onPress(ev));
        this._face.connect('notify::height', () => this._layoutTail());
        this.actor.connect('notify::height', () => this._clamp());
        this._net = Gio.NetworkMonitor.get_default();
        this._netId = this._net.connect('network-changed', () => this._checkNet());
        this._monId = Main.layoutManager.connect('monitors-changed', () => this._onMonitors());
        this._newChat();
        // back from the screen lock or a restart: a task that is still going should still be able to notify
        this._request({op: 'status'}, ev => {
            const active = chatOf(ev.active);
            if (active && !this._runs.size)
                this._follow({op: 'watch', chat: active.chat}, active);
        });
    }

    _scroller(child) {
        return new St.ScrollView({visible: false, child, x_expand: true,
            overlay_scrollbars: true, hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC});
    }

    _buildApproval() {
        this._approve = new St.BoxLayout({style_class: 'mus-approve', vertical: true, visible: false});
        this._approveTitle = label('mus-approve-title');
        this._approveBox = new St.BoxLayout({vertical: true, style_class: 'mus-approve-body'});
        this._approveScroll = this._scroller(this._approveBox);
        this._approveScroll.show();
        this._approveMore = label('mus-approve-hint', 'Scroll down to read all of it');
        this._approveMore.hide();
        this._allow = button('mus-btn mus-allow', 'Allow', () => this._reply(true));
        this._deny = button('mus-btn mus-deny', 'Deny', () => this._reply(false));
        const hint = label('mus-approve-hint', 'Esc denies, Ctrl+Enter allows');
        hint.set({x_expand: true, y_align: Clutter.ActorAlign.CENTER});
        const row = new St.BoxLayout({style_class: 'mus-approve-row'});
        for (const w of [hint, this._deny, this._allow])
            row.add_child(w);
        for (const w of [this._approveTitle, this._approveScroll, this._approveMore, row])
            this._approve.add_child(w);
    }

    _buildHistory() {
        this._history = new St.BoxLayout({style_class: 'mus-history', vertical: true, visible: false});
        this._search = new St.Entry({style_class: 'mus-search', hint_text: 'Search past chats', can_focus: true,
            x_expand: true});
        this._search.clutter_text.connect('text-changed', () => this._timer('search', 120, () => {
            this._loadHistory();
            return GLib.SOURCE_REMOVE;
        }));
        this._search.clutter_text.connect('activate', () => {
            if (this._firstHit !== null)
                this._openChat(this._firstHit);
        });
        this._chats = new St.BoxLayout({vertical: true});
        this._chatsScroll = this._scroller(this._chats);
        this._chatsScroll.show();
        this._history.add_child(this._search);
        this._history.add_child(this._chatsScroll);
        this._firstHit = null;
    }

    toggle() {
        if (this.actor.visible && !this._leaving)
            this.hide();
        else
            this.show();
    }

    get _shown() {
        return this.actor.visible && !this._leaving;
    }

    // Draws at once, then asks the daemon where to go: back to a task that's still going, or a new chat.
    show(chat = null) {
        if (this._shown) {
            this._takeKeys();
            if (chat !== null)
                this._openChat(chat);
            return;
        }
        this.actor.remove_all_transitions();  // reopened mid-exit: stop the exit (its onStopped hides) and come back
        this._toggleHistory(false);
        if (!this._run) {
            this._entry.text = '';
            this._newChat();
            this._greet();
        }
        this._place();
        this.actor.show();
        this._fit();
        this._checkNet();
        this._scheduleBlink();
        this._takeKeys();
        this.actor.ease({translation_x: 0, translation_y: 0, duration: 220, mode: Clutter.AnimationMode.EASE_OUT_BACK});
        if (chat !== null)
            this._openChat(chat);
        else if (this._run)
            this._forget(this._run.chat);
        else
            this._sync();
        send({warm: true}, () => {}, () => {}, () => {});
    }

    _sync() {
        const seq = this._seq;
        this._request({op: 'status'}, ev => {
            if (seq !== this._seq || !this._shown)
                return;
            if (ev.why === 'down') {  // found out on opening: show it before the prompt is typed
                this._trouble('down', DOWN);
                return;
            }
            const active = chatOf(ev.active);
            if (active) {
                this._openChat(active.chat);
                return;
            }
            const last = chatOf(ev.last) ?? lastTask;
            if (last) {
                this._linkChat = last.chat;
                this._link.label = `Last task finished: ${last.title || 'untitled'}`;
                this._link.show();
                this._fit();
            }
        });
    }

    hide() {
        this._clearTimer('blink');
        this._clearTimer('blinkoff');
        this._clearTimer('relax');
        this._clearTimer('search');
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
        const cls = corner ? 'mus-square' : vert ? 'mus-tall' : 'mus-wide';
        this._edge = {edge, mon, wa, cls};
        this._w = this._width();
        const w = this._w;
        this._face.width = w - TAIL + 14;
        this._setAspect(cls);
        const tailLeft = edge === 'left' || (edge !== 'right' && Math.random() < 0.5);
        this._layout(tailLeft);
        this._fit();
        // a card that came while hidden can still measure at its full length here; it's cut to fit once it's drawn
        const h = Math.min(this.actor.get_preferred_height(w)[1], wa.height - 2 * PAD);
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

    _width() {
        const full = this._scroll.visible || this._approve.visible || this._history.visible;
        return Math.min(WIDTHS[this._edge.cls][full ? 1 : 0], this._edge.wa.width - 2 * PAD);
    }

    // After anything appears or goes: set the width, and share the height left on screen between the parts that scroll.
    _fit() {
        const browsing = this._history.visible;
        this._scroll.visible = !browsing && this._feed.get_children().some(c => c.visible);
        this._approve.visible = !browsing && !!this._pending;
        this._newBtn.visible = browsing || this._scroll.visible;
        this._stop.visible = !!this._run;
        this._foot.visible = !!this._run || !!this._status.text;
        if (!this._edge)
            return;
        const {edge, wa} = this._edge;
        if (this._pending && wa.height < 600)  // a small screen has room for the approval or the chat, not both
            this._scroll.hide();
        const w = this._width();
        if (w !== this._w) {
            // vertical edges stay glued to theirs; along the top and bottom the middle stays put
            const x = this.actor.x - (edge === 'left' ? 0 : edge === 'right' ? w - this._w : (w - this._w) / 2);
            this._w = w;
            this._face.width = w - TAIL + 14;
            this._layout(this._tailLeft);
            this.actor.x = Math.round(Math.max(wa.x + PAD, Math.min(x, wa.x + wa.width - w - PAD)));
        }
        const node = this._face.get_theme_node();
        const inner = this._face.width - node.get_horizontal_padding();
        const tall = a => a.get_preferred_height(inner)[1];
        const scrolls = [[this._history, this._chatsScroll], [this._approve, this._approveScroll],
            [this._scroll, this._scroll]].filter(([box]) => box.visible);
        for (const [, s] of scrolls)
            s.style = null;
        const shown = this._face.get_children().filter(c => c.visible);
        // something to approve gets all the height there is, so as much of it as possible shows at once
        const most = this._approve.visible ? wa.height : Math.max(460, wa.height * SHARE);
        let room = Math.min(wa.height - 2 * PAD, most) - this._face.y - 10  // the tail hangs 10 below the face
            - node.get_vertical_padding() - node.get_length('spacing') * (shown.length - 1);
        this._approveMore.hide();
        for (const c of shown)
            room -= tall(c);
        if (room < 0 && this._approve.visible) {
            this._approveMore.show();
            room -= tall(this._approveMore) + this._approve.get_theme_node().get_length('spacing');
        }
        // too tall: the chat gives way first, down to a few lines, then the approval or the list
        for (const [box, s] of [...scrolls].reverse()) {
            if (room >= 0)
                break;
            const h = tall(s);
            const keep = Math.max(box === this._scroll && scrolls.length > 1 ? Math.min(h, 72) : 80, h + room);
            s.style = `max-height: ${Math.floor(keep / St.ThemeContext.get_for_stage(global.stage).scale_factor)}px;`;
            room += h - keep;
        }
        this._approveMore.visible &&= !!this._approveScroll.style;
        this._layoutTail();
        this._clamp();
    }

    _onMonitors() {
        if (!this._shown)
            return;
        this._place();
        this.actor.set({translation_x: 0, translation_y: 0});
    }

    // the face grows as the answer streams in: keep it on screen, and glued to the bottom edge if it came from there
    _clamp() {
        if (!this._edge || !this.actor.visible)
            return;
        const {edge, wa} = this._edge;
        const h = this.actor.height;
        let [x, y] = this.actor.get_position();
        const low = wa.y + wa.height - h - PAD;
        y = Math.max(wa.y + PAD, edge === 'bottom' ? low : Math.min(y, low));
        this.actor.set_position(x, y);
    }

    _layout(tailLeft) {
        this._tailLeft = tailLeft;
        const faceX = tailLeft ? TAIL - 14 : 0;
        this._face.x = faceX;
        this._ears[0].set_position(faceX + 8, 0);
        this._ears[1].set_position(faceX + this._face.width - EAR - 8, 0);
        this._historyBtn.x = faceX + 14;
        this._newBtn.x = faceX + 40;
        this._settingsBtn.x = faceX + this._face.width - 64;
        this._close.x = faceX + this._face.width - 38;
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
            if (!this._run && this.actor.visible)
                this._setMood('idle');
            return GLib.SOURCE_REMOVE;
        });
    }

    _setStatus(text, style = '') {  // style: '', 'error', 'hint', or 'line' for one line that never wraps
        this._status.text = text;
        this._status.clutter_text.line_wrap = style !== 'line';
        this._status.clutter_text.ellipsize = style === 'line' ? Pango.EllipsizeMode.END : Pango.EllipsizeMode.NONE;
        for (const s of ['error', 'hint']) {
            if (s === style)
                this._status.add_style_class_name(`mus-status-${s}`);
            else
                this._status.remove_style_class_name(`mus-status-${s}`);
        }
        this._fit();
    }

    get _answer() {
        return this._turn?.text ?? '';
    }

    _addTurn(prompt) {
        const said = label('mus-said', prompt);
        said.x_align = Clutter.ActorAlign.END;
        this._turn = new Turn({
            copy: text => this._copy(text),
            choose: path => {
                if (this._run)
                    return;
                this._entry.text = path;
                this._submit(false);
            },
            undo: (run, cb) => this._request({op: 'undo', run}, ev => {
                const ok = ev.t === 'undone' && ev.ok === true;
                cb(ok, plain(ev.v) || (ok ? 'Undone' : 'That could not be undone'));
            }, true),
            save: (line, cb) => this._request({op: 'save_note', line}, ev => {
                if (ev.t === 'ok')
                    this._saved.add(line);
                cb(ev.t === 'ok', ev.t === 'ok' ? 'Saved to mus.md' : plain(ev.v) || 'That could not be saved');
            }, true),
        });
        if (prompt)
            this._feed.add_child(said);
        this._feed.add_child(this._turn.box);
        return said;
    }

    _copy(answer) {
        const code = answer.match(/`([^`\n]+)`/);
        const text = code ? code[1] : answer.trim();
        if (!text)
            return Clutter.EVENT_PROPAGATE;
        St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, text);
        this._setStatus(code ? `Copied ${plain(text)}` : 'Copied the answer');
        return Clutter.EVENT_STOP;
    }

    _onKey(ev) {
        const sym = ev.get_key_symbol();
        if (sym === Clutter.KEY_Escape) {
            if (this._history.visible)
                this._toggleHistory(false);
            else if (this._pending)
                this._reply(false);
            else
                this.hide();
            return Clutter.EVENT_STOP;
        }
        if (sym === Clutter.KEY_Page_Up || sym === Clutter.KEY_Page_Down) {
            const adj = (this._history.visible ? this._chatsScroll
                : this._approve.visible ? this._approveScroll : this._scroll).vadjustment;
            adj.value += (sym === Clutter.KEY_Page_Up ? -0.8 : 0.8) * adj.page_size;
            return Clutter.EVENT_STOP;
        }
        if (!(ev.get_state() & Clutter.ModifierType.CONTROL_MASK))
            return Clutter.EVENT_PROPAGATE;
        switch (sym) {
        case Clutter.KEY_r:
        case Clutter.KEY_R:
            this._submit(true);
            break;
        case Clutter.KEY_n:
        case Clutter.KEY_N:
            this._newChat();
            break;
        case Clutter.KEY_h:
        case Clutter.KEY_H:
            this._toggleHistory();
            break;
        case Clutter.KEY_d:
        case Clutter.KEY_D:
            if (!this._details)  // the face said something's wrong; say what
                return Clutter.EVENT_PROPAGATE;
            if (this._status.text === this._details)
                this._setStatus('Ctrl+D for details', 'hint');
            else
                this._setStatus(this._details, 'error');
            break;
        case Clutter.KEY_Return:
        case Clutter.KEY_KP_Enter:
            if (!this._approve.visible || this._entry.text)
                return Clutter.EVENT_PROPAGATE;
            this._reply(true);
            break;
        default:
            return Clutter.EVENT_PROPAGATE;
        }
        return Clutter.EVENT_STOP;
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
        if (this._loading) {  // the chat is still opening: send it as soon as it's there
            this._loading = 'submit';
            return;
        }
        if (this._run) {  // what you typed stays in the entry
            this._setStatus(this._pending ? 'Allow or deny first'
                : 'Still working. Stop it first, or press Ctrl+N for a new chat');
            return;
        }
        this._toggleHistory(false);
        this._seq++;
        this._lastPrompt = prompt;
        this._entry.text = '';
        this._link.hide();
        const said = this._addTurn(prompt);
        this._stick = true;
        const req = {op: 'ask', prompt, chat: this._chat, fresh, interactive: true};
        this._begin(this._follow(req, {chat: this._chat, title: ''}));
        this._run.sent = {prompt, said};
    }

    // make this stream the one on screen
    _begin(run) {
        this._run = run;
        this._ran = false;
        this._details = '';
        this._clearTimer('relax');       // stay thinking; don't settle to idle mid-errand
        this._t0 = GLib.get_monotonic_time();
        this._gotFirst = false;
        this._why = '';
        this._waitKey = '';
        this._wait();
        this._setStatus('Thinking');
        this._timer('mood', 500, () => {   // the face moves along as the wait gets longer
            if (this._run === run && !this._pending)
                this._wait();
            return GLib.SOURCE_CONTINUE;
        });
    }

    // Reads a task's events. The daemon owns the task: letting go of this stream never stops it.
    _follow(req, {chat, title}) {
        const missed = () => req.op === 'watch' && !run.seen && !run.finished && this._run === run;
        const reload = () => {  // it ended just before we looked
            this._runs.delete(run);
            this._run = null;
            this._openChat(chat, false);
        };
        const run = send(req, ev => (ev.why === 'stale' && missed() ? reload() : this._onEvent(ev, run)), () => {
            if (run.finished || !this._runs.has(run))
                return;
            if (missed())
                reload();
            else
                this._onEvent({t: 'error', v: LOST}, run);
        }, (why, msg) => {
            if (!run.finished)
                this._onEvent({t: 'error', why, v: why === 'down' ? DOWN : `Lost Mus mid-errand: ${msg}`}, run);
        });
        Object.assign(run, {chat, title, watch: req.op === 'watch', seen: false, text: '', problems: 0});
        this._runs.add(run);
        return run;
    }

    _onEvent(ev, run) {
        if (run.finished || !this._runs.has(run))
            return;
        if (ev.t === 'chat') {
            if (goodId(ev.id)) {
                run.chat = ev.id;
                run.title = plain(ev.title);
                if (run === this._run)
                    this._chat = ev.id;
                if (run.stop)
                    this._stopRun(run);
            }
            return;
        }
        run.seen = true;
        if (ev.t === 'text')
            run.text += plain(ev.v);
        else if (ev.t === 'receipt')
            run.problems += list(ev.problems).length;
        if (ENDS.includes(ev.t)) {
            run.finished = true;
            this._runs.delete(run);
        }
        if (run !== this._run || !this._shown)
            this._tell(ev, run);
        if (run === this._run)
            this._show(ev, run);
    }

    // The popup is closed or on another chat: say what matters in a notification.
    _tell(ev, run) {
        const say = {
            approve: () => 'Needs your OK before it can go on',
            ask: () => plain(ev.v),
            done: () => (run.problems ? 'Finished, but some of it went wrong. ' : '')
                + (plain(ev.v) || run.text).trim() || 'Done',
            error: () => `Didn't finish: ${plain(ev.v) || LOST}`,
        }[ev.t];
        const later = `tell:${run.chat}`;
        if (!['wait', 'progress', 'approve'].includes(ev.t)) {  // it moved on, so an approval was answered elsewhere
            this._clearTimer(later);
            if (this._notes.get(run.chat)?.urgent)
                this._notes.get(run.chat).destroy();
        }
        if (ENDS.includes(ev.t) && ev.t !== 'stopped' && run.chat !== null)
            lastTask = {chat: run.chat, title: run.title};
        if (!say)
            return;
        // watching replays the turn so far, with approvals answered long ago: wait and see if this one is still open
        if (ev.t !== 'approve') {
            this._notify(run, say(), false);
            return;
        }
        this._timer(later, run.watch ? 400 : 0, () => {
            this._notify(run, say(), true);
            return GLib.SOURCE_REMOVE;
        });
    }

    _notify(run, body, urgent) {
        this._notes.get(run.chat)?.destroy();
        const source = MessageTray.getSystemSource();
        const n = new MessageTray.Notification({source, title: run.title || 'Mus', body,
            urgency: urgent ? MessageTray.Urgency.CRITICAL : MessageTray.Urgency.NORMAL});
        n.urgent = urgent;
        n.connect('activated', () => (run.chat === null ? this.show() : this.show(run.chat)));
        n.connect('destroy', () => {
            if (this._notes.get(run.chat) === n)
                this._notes.delete(run.chat);
        });
        this._notes.set(run.chat, n);
        source.addNotification(n);
    }

    // this chat is on screen now: its notification and its "last task" link have done their job
    _forget(chat) {
        this._clearTimer(`tell:${chat}`);
        this._notes.get(chat)?.destroy();
        if (lastTask?.chat === chat)
            lastTask = null;
    }

    _show(ev, run) {
        if (!this._gotFirst && (['text', 'run', 'approve', 'done'].includes(ev.t) || ev.why === 'work')) {
            this._gotFirst = true;
            // time to first token; a watched task started before we looked, so its time says nothing
            this._ttftMs = run.watch ? 1000 : (GLib.get_monotonic_time() - this._t0) / 1000;
        }
        // the task moved on, so the approval was answered (here or from a terminal)
        if (this._pending && !['wait', 'progress', 'approve'].includes(ev.t))
            this._closeApproval();
        if (ev.t !== 'note' || !this._saved.has(plain(ev.line)))
            this._turn.add(ev);
        if (ev.t === 'wait') {
            // 'work' means the model started: a slow start, the network or a key swap is behind it now.
            // A retry keeps its face until the next script runs.
            const why = ev.why === 'work' ? (this._why === 'retry' ? 'retry' : '') : ev.why;
            if (why && why !== this._why)
                this._whyAt = GLib.get_monotonic_time();
            if (ev.v)
                this._setStatus(plain(ev.v));
            else if (this._why && !why)
                this._setStatus('Thinking');
            this._why = why;
            if (!this._pending)
                this._wait();
        } else if (ev.t === 'text') {
            this._turn.setText(this._answer + (this._gap && this._answer ? '\n' : '') + plain(ev.v));
            this._gap = false;
        } else if (ev.t === 'run') {
            this._ran = this._gap = true;
            this._why = '';
            const line = plain(ev.cmd).trim().split('\n').find(l => !/^set -e/.test(l.trim())) || '';
            this._setStatus(plain(ev.why) || `Running ${line}`, 'line');
        } else if (ev.t === 'progress') {
            const line = plain(ev.v).trim().split('\n').at(-1);
            if (line && !this._pending)
                this._setStatus(line, 'line');
        } else if (ev.t === 'approve') {
            this._openApproval(ev);
        } else if (ev.t === 'done') {
            this._run = null;
            if (ev.v)
                this._turn.setText([this._answer.trimEnd(), plain(ev.v)].filter(s => s).join('\n'));
            this._turn.end();
            const trait = ev.cached ? 'bolt'
                : this._ttftMs < 600 ? 'blush' : this._ttftMs > 1800 ? 'sweat' : 'none';
            const wrong = this._turn.problems > 0;  // nothing to smile about if part of it failed
            const happy = () => {
                this._setMood(wrong ? 'worried' : 'happy');
                this._setTrait(wrong ? 'none' : trait);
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
            this._setStatus(wrong ? 'Finished, but some of it went wrong'
                : ev.cached ? 'Remembered. Ctrl+R asks again' : this._ran ? 'Done' : '');
        } else if (ev.t === 'ask' || ev.t === 'stopped') {
            this._run = null;
            this._turn.end();
            this._clearTimer('mood');
            this._setMood(ev.t === 'ask' ? 'curious' : 'idle');
            this._setTrait('none');
            this._setStatus(ev.t === 'ask' ? '' : 'Stopped');
        } else if (ev.t === 'error') {
            this._turn.end();
            this._fail(plain(ev.v) || (ev.why === 'stale' ? STALE : UNSAID), ev.why);
            if (['down', 'stale'].includes(ev.why) && run.sent) {  // it never started: give the prompt back
                run.sent.said.destroy();
                this._entry.text ||= run.sent.prompt;
            }
        }
        this._fit();
    }

    _fail(msg, why = '') {
        this._run = null;
        this._clearTimer('mood');
        this._trouble(why, msg);
    }

    // something's wrong: the face says what kind of wrong, and Ctrl+D gives the words
    _trouble(why, details) {
        this._clearTimer('relax');
        const [mood, trait] = (Object.hasOwn(FAIL, why) ? FAIL[why] : null) ?? ['sad', 'scar'];
        this._setMood(mood);
        this._setTrait(trait);
        this._details = details;
        this._setStatus('Ctrl+D for details', 'hint');
    }

    // while idle, the face shows whether there's a network: offline, only remembered answers work
    _checkNet() {
        if (!this.actor.visible || this._run)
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

    _openApproval(ev) {
        this._approveBox.destroy_all_children();
        const cmd = plain(ev.cmd), rows = mailRows(ev.mail);
        if (!goodId(ev.approval) || !cmd.trim() && !rows) {
            this._setStatus('Mus asked for approval but sent nothing to approve. Stop it and try again.', 'error');
            return;
        }
        this._toggleHistory(false);
        this._pending = ev;
        this._pendingAt = GLib.get_monotonic_time();
        this._answering = false;
        this._approveTitle.text = rows ? 'Send this mail?' : 'Run this command?';
        for (const why of list(ev.reasons).map(plain).filter(r => r))
            this._approveBox.add_child(label('mus-approve-why', why));
        const files = list(ev.files).map(plain).filter(f => f);
        if (files.length)
            this._approveBox.add_child(label('mus-approve-files', `Deletes:\n${files.join('\n')}`));
        if (ev.sure === false)
            this._approveBox.add_child(label('mus-approve-why', 'Mus can\'t tell exactly which files this deletes'));
        for (const [name, values] of rows ?? []) {
            if (name && values.length) {
                const row = new St.BoxLayout({style_class: 'mus-mail-row'});
                row.add_child(new St.Label({style_class: 'mus-mail-name', text: name}));
                const v = label('mus-mail-value', values.join('\n'));
                v.x_expand = true;
                row.add_child(v);
                this._approveBox.add_child(row);
            } else if (!name) {
                this._approveBox.add_child(label('mus-mail-text', values.join('\n').trim() || '(no text)'));
            }
        }
        if (!rows)
            this._approveBox.add_child(label('mus-approve-cmd', cmd.trim()));
        this._approveScroll.vadjustment.value = 0;
        this._setMood('wide');
        this._setTrait('none');
        this._setStatus('');  // draws the card. The keyboard stays wherever it is, even in another app
    }

    _closeApproval() {
        this._pending = null;
        this._t0 = GLib.get_monotonic_time();  // time spent deciding isn't Mus being slow
        this._waitKey = '';
        const focus = global.stage.key_focus;
        if (focus && this._approve.contains(focus))
            this._entry.grab_key_focus();
        this._fit();
    }

    _reply(ok) {
        const ev = this._pending, run = this._run;
        if (!ev || !run || this._answering || run.chat === null)
            return;
        if (ok && GLib.get_monotonic_time() - this._pendingAt < SETTLE_MS * 1000)
            return;
        this._answering = true;
        // the card stays until the daemon has the answer, so a lost one can be given again
        this._request({op: 'answer', chat: run.chat, approval: ev.approval, approve: ok}, re => {
            if (this._pending !== ev)
                return;
            this._answering = false;
            if (re.t !== 'ok' && re.why !== 'stale') {
                this._setStatus(plain(re.v) || 'Mus didn\'t get that. Try again.', 'error');
                return;
            }
            this._closeApproval();
            this._wait();
            this._ran &&= ok;  // a no isn't a "Done", unless something else runs after it
            this._setStatus(re.t !== 'ok' ? 'That was already answered' : ok ? 'Allowed' : 'Denied');
        }, true);
    }

    _stopRun(run = this._run) {
        if (!run)
            return;
        if (run === this._run)
            this._setStatus('Stopping');
        run.stop = run.chat === null;  // too early to know the chat: stop as soon as its id comes
        if (run.stop)
            return;
        this._request({op: 'stop', chat: run.chat}, ev => {
            if (ev.t !== 'ok' && run === this._run)
                this._setStatus(plain(ev.v) || 'Mus didn\'t get that. Try again.', 'error');
        });
    }

    // Leaves whatever is on screen. A task still running there goes on, and notifies when it needs something.
    _newChat() {
        this._seq++;
        for (const r of this._reqs)  // an Allow or an Undo still gets delivered, but its button is gone
            r.gone = r.view;
        this._history.hide();
        this._run = this._pending = this._chat = this._turn = null;
        this._loading = this._gap = false;
        this._details = '';
        this._link.hide();
        this._feed.destroy_all_children();
        this._stick = true;
        this._clearTimer('mood');
        this._clearTimer('relax');
        this._setMood('idle');
        this._setTrait('none');
        this._setStatus('');
        if (this._grab)
            this._entry.grab_key_focus();
        this._checkNet();
    }

    _openChat(id, watch = true) {
        this._forget(id);
        this._toggleHistory(false);
        if (this._run?.chat === id)
            return;
        this._newChat();
        this._chat = id;
        this._loading = true;
        const seq = this._seq;
        this._request({op: 'chat', chat: id}, ev => {
            if (seq !== this._seq)
                return;
            const queued = this._loading === 'submit';
            this._loading = false;
            if (ev.t !== 'chat' || !ev.v || typeof ev.v !== 'object') {
                this._chat = null;
                this._trouble(ev.why === 'down' ? 'down' : '', plain(ev.v) || 'That chat could not be opened');
                return;
            }
            this._clearTimer('relax');
            this._forget(id);
            const live = watch && ['running', 'approval'].includes(ev.v.state);
            this._render(list(ev.v.messages), live);
            if (live) {
                for (const r of [...this._runs].filter(q => q.chat === id)) {  // watching replays the whole turn
                    drop(r);
                    this._runs.delete(r);
                }
                this._begin(this._follow({op: 'watch', chat: id}, {chat: id, title: plain(ev.v.title)}));
            }
            this._stick = true;
            this._fit();
            if (queued)
                this._submit(false);
        });
    }

    _render(messages, live) {
        const all = messages.filter(m => m && (m.role === 'user' || m.role === 'mus'));
        if (live && all.at(-1)?.role === 'mus')  // the turn so far; watching sends it again
            all.pop();
        this._turn = null;
        for (const [i, m] of all.entries()) {
            if (m.role === 'user') {
                this._addTurn(plain(m.text));
                continue;
            }
            if (!this._turn || this._turn.used)
                this._addTurn('');
            this._turn.used = true;
            this._turn.setText(plain(m.text));
            for (const ev of list(m.events)) {
                if (!ev || typeof ev !== 'object')
                    continue;
                if (ev.t === 'note' && (i < all.length - 1 || this._saved.has(plain(ev.line))))
                    continue;
                if (ev.t === 'ask' && i < all.length - 1)  // already answered: the text has the list
                    continue;
                this._turn.add(ev);
                if (ev.t === 'error')
                    this._turn.fail(`Didn't finish: ${plain(ev.v)}`);
            }
            this._turn.end();
        }
        if (live && !this._turn)
            this._addTurn('');
    }

    _toggleHistory(open = !this._history.visible) {
        if (open === this._history.visible)
            return;
        this._history.visible = open;
        if (open) {
            this._search.text = '';
            this._chats.destroy_all_children();
            this._disarm = null;
            this._loadHistory();
            this._search.grab_key_focus();
        } else if (this._grab) {
            this._entry.grab_key_focus();
        }
        this._fit();
    }

    _loadHistory() {
        const q = this._search.text.trim();
        this._request({op: 'chats', q, limit: 50}, ev => {
            if (!this._history.visible || q !== this._search.text.trim())
                return;
            this._chats.destroy_all_children();
            this._disarm = null;
            const chats = list(ev.v).filter(c => goodId(c?.id));
            this._firstHit = chats[0]?.id ?? null;
            if (!chats.length) {
                const why = ev.t === 'error' && (plain(ev.v) || 'Past chats could not be read');
                this._chats.add_child(label('mus-history-none', why || (q ? 'No chat matches that' : 'No chats yet')));
            }
            for (const c of chats)
                this._chats.add_child(this._chatRow(c));
            this._chatsScroll.vadjustment.value = 0;
            this._fit();
        });
    }

    _chatRow(chat) {
        const row = new St.BoxLayout({style_class: 'mus-chat-row'});
        const name = new St.BoxLayout({x_expand: true});
        const title = new St.Label({text: plain(chat.title).split('\n')[0] || 'Untitled', x_expand: true,
            y_align: Clutter.ActorAlign.CENTER});
        const state = {running: 'working', approval: 'needs you'}[chat.state] ?? ago(chat.updated);
        name.add_child(title);
        name.add_child(new St.Label({style_class: 'mus-chat-when', text: state,
            y_align: Clutter.ActorAlign.CENTER}));
        const open = new St.Button({style_class: 'mus-chat-open', child: name, can_focus: true, x_expand: true,
            accessible_name: title.text});
        open.connect('clicked', () => this._openChat(chat.id));
        const del = new St.Button({style_class: 'mus-chat-del', can_focus: true, accessible_name: 'Delete this chat',
            child: new St.Icon({icon_name: 'user-trash-symbolic'})});
        let sure = false;
        const arm = on => {
            del.child = on ? new St.Label({text: 'Delete?'}) : new St.Icon({icon_name: 'user-trash-symbolic'});
            del[on ? 'add_style_class_name' : 'remove_style_class_name']('mus-sure');
            sure = on;
            this._disarm = on ? () => arm(false) : null;
        };
        del.connect('clicked', () => {
            if (!sure) {
                this._disarm?.();  // only one row at a time waits for its second click
                arm(true);
                return;
            }
            del.reactive = false;
            this._request({op: 'delete', chat: chat.id}, ev => {
                if (ev.t !== 'ok') {
                    this._setStatus(plain(ev.v) || 'That chat could not be deleted', 'error');
                } else {
                    this._forget(chat.id);
                    if (this._chat === chat.id) {
                        this._newChat();
                        this._toggleHistory(true);
                    }
                }
                if (this._history.visible)
                    this._loadHistory();
            });
        });
        row.add_child(open);
        row.add_child(del);
        return row;
    }

    // One request with one reply. A `view` reply is only for the chat on screen, and is ignored once that's gone.
    _request(req, cb, view = false) {
        const once = ev => {
            if (!this._reqs.delete(run))
                return;
            drop(run);
            if (!run.gone)
                cb(ev);
        };
        const run = send(req, once, () => once({t: 'error', v: 'Mus gave no answer'}),
            () => once({t: 'error', why: 'down', v: DOWN}));
        run.view = view;
        this._reqs.add(run);
    }

    destroy() {
        this._net.disconnect(this._netId);
        Main.layoutManager.disconnect(this._monId);
        for (const r of [...this._runs, ...this._reqs])
            drop(r);
        this._runs.clear();
        this._reqs.clear();
        for (const id of this._timers)
            GLib.source_remove(id);
        this._timers.clear();
        for (const n of [...this._notes.values()])
            n.destroy();
        this._releaseKeys();
        global.focus_manager.remove_group(this.actor);
        this.actor.remove_all_transitions();
        this.actor.destroy();
    }
}
