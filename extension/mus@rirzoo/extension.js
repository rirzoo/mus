// Mus popup: a little mouse that scurries in from a screen edge and talks to `mus serve`.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {Popup} from './chat.js';

export default class MusExtension extends Extension {
    enable() {
        this._mouse = new Popup();
        Main.layoutManager.addTopChrome(this._mouse.actor);

        this._button = new PanelMenu.Button(0.0, 'Mus', true);
        this._button.add_child(new St.Icon({
            gicon: Gio.icon_new_for_string(`${this.path}/icons/mus-symbolic.svg`),
            style_class: 'system-status-icon',
        }));
        this._button.connect('button-press-event', () => {
            this._mouse.toggle();
            return Clutter.EVENT_STOP;
        });
        Main.panel.addToStatusArea(this.uuid, this._button);

        Main.wm.addKeybinding('mus-toggle', this.getSettings(), Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW | Shell.ActionMode.POPUP, () => this._mouse.toggle());
    }

    disable() {
        Main.wm.removeKeybinding('mus-toggle');
        this._button?.destroy();
        this._button = null;
        if (this._mouse) {
            Main.layoutManager.removeChrome(this._mouse.actor);
            this._mouse.destroy();
        }
        this._mouse = null;
    }
}
