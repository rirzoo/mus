// The mouse itself: ears, tail, face, moods and what each wait or failure looks like. No text, no input.
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';
import Cairo from 'cairo';

export const W = 340;        // base mouse width, tail included
export const TAIL = 44;      // tail box width
export const EAR = 46;
// same tokens as stylesheet.css, for cairo
const FUR_DARK = [0x4e / 255, 0x58 / 255, 0x64 / 255];
const FUR = [0x7f / 255, 0x8b / 255, 0x99 / 255];
const PINK = [0xe8 / 255, 0xa3 / 255, 0xa8 / 255];
const INK = [0x1f / 255, 0x25 / 255, 0x2b / 255];
const SCAR = [0.80, 0.34, 0.37];

// How Mus looks while it waits. A big errand is just a big errand: time alone walks it through WORK.
// When the daemon says why it's slow, that reason gets its own face, so the face tells you what's holding it up.
const WORK = [  // [after ms, mood, trait, tail swing ms (0 = still)]
    [0, 'think', 'none', 280],
    [3000, 'focus', 'none', 220],
    [7000, 'focus', 'sweat', 170],
    [14000, 'strain', 'sweat', 120],
    [25000, 'weary', 'sweat', 700],
];
const WAIT = {  // why: [mood, trait, tail swing ms]
    model: ['bored', 'dots', 900],          // network is fine, Gemini is slow to start
    network: ['worried', 'signal', 200],    // Google is slow to reach
    offline: ['worried', 'nosignal', 200],  // Google can't be reached
    quota: ['dizzy', 'none', 0],            // a key ran out, switching to the next
    retry: ['grit', 'none', 180],           // a script failed, trying another way
};
export const FAIL = {  // error why: [mood, trait]; anything else is sad with a scar
    network: ['worried', 'nosignal'],
    quota: ['dizzy', 'sweat'],    // went round every key
    key: ['confused', 'question'],
    blocked: ['wide', 'blush'],   // the model said no
    down: ['sleepy', 'zzz'],
};
const BROWS = {  // [inner, outer] brow height over the eye line, left eye then right
    worried: [[-10, -6], [-10, -6]],   // inner ends up
    grit: [[-6, -10], [-6, -10]],      // inner ends down: determined
    confused: [[-7, -7], [-13, -8]],   // one brow arched up
};
const SHUT = ['sleepy', 'strain', 'weary', 'dizzy'];  // eyes with no blink

export class Mouse {
    constructor() {
        this._mood = 'idle';
        this._lookX = 0;
        this._blinking = false;
        this._trait = 'none';        // cosmetic overlay: blush / sweat / scar / bolt / ...
        this._t0 = 0;
        this._timers = new Set();

        this.actor = new St.Widget({reactive: true, track_hover: true, visible: false});

        this._tail = new St.DrawingArea({width: TAIL, height: 56});
        this._tail.connect('repaint', a => this._drawTail(a));
        this._ears = [0, 1].map(() => {
            const ear = new St.Widget({style_class: 'mus-ear', width: EAR, height: EAR});
            ear.add_child(new St.Widget({style_class: 'mus-ear-inner', x: 11, y: 11, width: 24, height: 24}));
            return ear;
        });

        this._face = new St.BoxLayout({style_class: 'mus-face', vertical: true, y: 24, width: W - TAIL + 14});
        this._mug = new St.DrawingArea({height: 34, x_expand: true});
        this._mug.connect('repaint', a => this._drawMug(a));
    }

    _drawTail(area) {
        const cr = area.get_context();
        const [w, h] = area.get_surface_size();
        if (this._tailLeft) {  // drawn for a tail curling right, mirrored when it sits on the left
            cr.translate(w, 0);
            cr.scale(-1, 1);
        }
        cr.setLineCap(Cairo.LineCap.ROUND);
        cr.setSourceRGB(...PINK);
        cr.setLineWidth(3.5);
        cr.moveTo(2, h - 14);
        cr.curveTo(w * 0.55, h - 2, w * 0.95, h - 18, w * 0.7, h * 0.35);
        cr.curveTo(w * 0.55, h * 0.1, w * 0.3, h * 0.25, w * 0.45, h * 0.4);
        cr.stroke();
        cr.$dispose();
    }

    _drawMug(area) {
        const cr = area.get_context();
        const [w] = area.get_surface_size();
        const cx = w / 2, ey = 13, dx = 30;
        cr.setLineCap(Cairo.LineCap.ROUND);

        // whiskers
        cr.setSourceRGBA(...FUR_DARK, 0.9);
        cr.setLineWidth(1.2);
        for (const s of [-1, 1]) {
            for (const [dy, len] of [[-3, 52], [1, 56], [5, 50]]) {
                cr.moveTo(cx + s * 10, 23 + dy / 2);
                cr.lineTo(cx + s * len, 23 + dy * 1.6);
            }
        }
        cr.stroke();

        // eyes
        const m = this._mood;
        cr.setSourceRGB(...INK);
        for (const s of [-1, 1]) {
            const x = cx + s * dx;
            if (this._blinking || m === 'sleepy') {       // eyes shut: a content little curve
                cr.setSourceRGB(...INK);
                cr.setLineWidth(2.2);
                cr.arc(x, ey - 2, 6, Math.PI * 0.2, Math.PI * 0.8);
                cr.stroke();
            } else if (this._mood === 'happy') {
                cr.setLineWidth(2.2);
                cr.arc(x, ey + 3, 5, Math.PI * 1.1, Math.PI * 1.9);
                cr.stroke();
            } else if (this._mood === 'sad') {
                cr.setLineWidth(2.2);
                cr.moveTo(x - 4, ey + 1);
                cr.lineTo(x + 4, ey + 1);
                cr.stroke();
            } else if (m === 'strain') {   // squeezed shut: > <
                cr.setLineWidth(2.2);
                cr.moveTo(x + s * 4, ey - 4);
                cr.lineTo(x - s * 3, ey);
                cr.lineTo(x + s * 4, ey + 4);
                cr.stroke();
            } else if (m === 'weary') {    // heavy lids: half an eye under a flat line
                cr.arc(x, ey, 5, 0, Math.PI);
                cr.fill();
                cr.setLineWidth(2.2);
                cr.moveTo(x - 6, ey);
                cr.lineTo(x + 6, ey);
                cr.stroke();
            } else if (m === 'dizzy') {    // swirls
                cr.setLineWidth(1.5);
                for (let a = 0; a < 4 * Math.PI; a += 0.3)
                    cr.lineTo(x + (0.6 + a * 0.42) * Math.cos(s * a), ey + (0.6 + a * 0.42) * Math.sin(s * a));
                cr.stroke();
            } else {
                const r = m === 'wide' ? 6.5 : 5;
                const look = m === 'think' ? 2 : 0;
                const lx = this._lookX * 2.2;                  // curious: glance to one side
                const ly = m === 'bored' ? -2.5 : 0;           // bored: eyes up, waiting on someone else
                const sq = m === 'focus' || m === 'grit' ? 0.55 : 1;  // concentrating: a squint
                cr.setSourceRGB(...INK);
                cr.save();
                cr.translate(x + lx, ey + ly);
                cr.scale(1, sq);
                cr.arc(0, 0, r, 0, 2 * Math.PI);
                cr.restore();
                cr.fill();
                cr.setSourceRGBA(1, 1, 1, 0.9);
                cr.arc(x + lx + look + 1.6, ey + ly - 1.8 * sq - look / 2, 1.5, 0, 2 * Math.PI);
                cr.fill();
                cr.setSourceRGB(...INK);
            }
        }
        if (BROWS[m]) {
            cr.setSourceRGB(...INK);
            cr.setLineWidth(1.8);
            for (const [i, s] of [-1, 1].entries()) {
                const [inner, outer] = BROWS[m][i];
                cr.moveTo(cx + s * (dx - 5), ey + inner);
                cr.lineTo(cx + s * (dx + 6), ey + outer);
            }
            cr.stroke();
        }

        // nose and the little mouth under it
        cr.setSourceRGB(...PINK);
        cr.save();
        cr.translate(cx, 22);
        cr.scale(1.3, 1);
        cr.arc(0, 0, 4, 0, 2 * Math.PI);
        cr.restore();
        cr.fill();
        cr.setSourceRGB(...FUR_DARK);
        cr.setLineWidth(1.4);
        cr.arc(cx - 3, 27, 3, 0, Math.PI);
        cr.stroke();
        cr.arc(cx + 3, 27, 3, 0, Math.PI);
        cr.stroke();

        this._drawTrait(cr, cx);
        cr.$dispose();
    }

    // a small overlay that reads the last/current errand's health at a glance
    _drawTrait(cr, cx) {
        const t = this._trait;
        if (t === 'blush') {                            // warm cheeks: snappy
            cr.setSourceRGBA(...PINK, 0.4);
            for (const s of [-1, 1]) {
                cr.save();
                cr.translate(cx + s * 25, 26);
                cr.scale(1.5, 1);
                cr.arc(0, 0, 5, 0, 2 * Math.PI);
                cr.restore();
                cr.fill();
            }
        }
        if (t === 'bolt') {                             // a yellow ⚡, like the CLI's: answered from memory
            cr.setSourceRGBA(1, 0.84, 0.3, 0.95);
            for (const [px, py] of [[6, 0], [0, 9], [4, 9], [2, 17], [9, 6], [5, 6], [8, 0]])
                cr.lineTo(cx + 39 + px, py);
            cr.closePath();
            cr.fill();
        }
        if (t === 'sweat') {                            // a bead of effort: slow link
            cr.setSourceRGBA(0.55, 0.78, 0.96, 0.92);
            const tx = cx + 42, ty = 1;
            cr.moveTo(tx, ty);
            cr.curveTo(tx - 4, ty + 7, tx - 4, ty + 12, tx, ty + 12);
            cr.curveTo(tx + 4, ty + 12, tx + 4, ty + 7, tx, ty);
            cr.fill();
        }
        if (t === 'scar') {                             // stitched scar: last errand broke
            cr.setSourceRGBA(...SCAR, 0.95);
            cr.setLineCap(Cairo.LineCap.ROUND);
            cr.setLineWidth(1.6);
            const sx = cx - 34, sy = 2;
            cr.moveTo(sx, sy); cr.lineTo(sx + 7, sy + 15);
            cr.stroke();
            for (let i = 1; i <= 3; i++) {              // little cross-stitches
                const px = sx + (7 * i) / 4, py = sy + (15 * i) / 4;
                cr.moveTo(px - 3, py + 1.5); cr.lineTo(px + 3, py - 1.5);
            }
            cr.stroke();
        }
        if (t === 'dots') {                             // "…": waiting on Gemini
            cr.setSourceRGBA(1, 1, 1, 0.9);
            for (const i of [0, 1, 2]) {
                cr.arc(cx + 38 + i * 5, 4, 1.6, 0, 2 * Math.PI);
                cr.fill();
            }
        }
        if (t === 'signal' || t === 'nosignal') {       // weak signal: only the inner bar lit; none: all dim, struck out
            const sx = cx + 44, sy = 15;
            cr.setLineWidth(1.6);
            for (const [i, r] of [3, 7, 11].entries()) {
                cr.setSourceRGBA(1, 1, 1, t === 'signal' && i === 0 ? 0.95 : 0.3);
                cr.arc(sx, sy, r, -0.75 * Math.PI, -0.25 * Math.PI);
                cr.stroke();
            }
            if (t === 'nosignal') {
                cr.setSourceRGBA(...SCAR, 0.95);
                cr.moveTo(sx - 7, sy - 12);
                cr.lineTo(sx + 7, sy);
                cr.stroke();
            }
        }
        if (t === 'question' || t === 'zzz') {          // "?": no key that works; "zzz": the daemon is asleep
            cr.setSourceRGBA(1, 1, 1, 0.95);
            cr.selectFontFace('Sans', Cairo.FontSlant.NORMAL, Cairo.FontWeight.BOLD);
            const glyphs = t === 'question' ? [[38, 14, 14, '?']] : [[36, 18, 7, 'z'], [42, 12, 9, 'z'], [49, 7, 11, 'z']];
            for (const [gx, gy, size, ch] of glyphs) {
                cr.setFontSize(size);
                cr.moveTo(cx + gx, gy);
                cr.showText(ch);
            }
        }
    }

    _setTrait(t) {
        this._trait = t;
        this._mug.queue_repaint();
    }

    _setMood(mood, swing = mood === 'think' ? 280 : 0) {  // swing: ms per tail flick, faster under strain
        this._mood = mood;
        this._mug.queue_repaint();
        this._tail.remove_all_transitions();
        this._tail.rotation_angle_z = 0;
        if (swing && St.Settings.get().enable_animations) {
            this._tail.rotation_angle_z = -8;
            this._tail.ease({rotation_angle_z: 8, duration: swing, mode: Clutter.AnimationMode.EASE_IN_OUT_SINE,
                repeatCount: -1, autoReverse: true});
        }
    }

    // the face while waiting: a known reason picks its own; otherwise time walks the WORK steps
    _wait() {
        const ms = (GLib.get_monotonic_time() - this._t0) / 1000;
        const [mood, trait, swing] = WAIT[this._why] ?? WORK.findLast(([after]) => ms >= after).slice(1);
        if (`${mood} ${trait}` === this._waitKey)
            return;
        this._waitKey = `${mood} ${trait}`;
        this._setMood(mood, swing);
        this._setTrait(trait);
    }

    _scheduleBlink() {
        this._timer('blink', 2500 + Math.random() * 3500, () => {
            this._blink();
            return GLib.SOURCE_REMOVE;
        });
    }

    _blink() {
        if (!this.actor.visible)
            return;
        if (SHUT.includes(this._mood)) {  // no round eyes to blink
            this._scheduleBlink();
            return;
        }
        this._blinking = true;
        this._mug.queue_repaint();
        this._timer('blinkoff', 140, () => {
            this._blinking = false;
            this._mug.queue_repaint();
            this._scheduleBlink();
            return GLib.SOURCE_REMOVE;
        });
    }

    _layoutTail() {
        this._tail.y = this._face.y + this._face.height - 46;
        this._tail.set_pivot_point(this._tailLeft ? 1 : 0, 0.8);
    }

    _timer(name, ms, fn) {
        this._clearTimer(name);
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            const again = fn();
            if (!again)
                this._timers.delete(id);
            return again;
        });
        this._timers.add(id);
        this[`_${name}Id`] = id;
    }

    _clearTimer(name) {
        const id = this[`_${name}Id`];
        if (id && this._timers.delete(id))
            GLib.source_remove(id);
        this[`_${name}Id`] = 0;
    }
}
