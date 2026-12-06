/* castd@local - preferences window. Settings are shared with the daemon through
 * GSettings (org.gnome.shell.extensions.castd), which applies them live: the
 * display name immediately, playback options from the next connection. */

import Adw from 'gi://Adw';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Gtk from 'gi://Gtk';

import {ExtensionPreferences, gettext as _} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

const BUS_NAME = 'local.castd';
const OBJECT_PATH = '/local/castd';
const INTERFACE = 'local.castd.Daemon';

const STATE_TEXT = {
    starting: 'Starting…',
    error: 'Unavailable',
    disabled: 'Off',
    idle: 'Waiting for a phone',
    request: 'A phone wants to connect',
    connecting: 'Connecting…',
    negotiating: 'Connecting…',
    mirroring: 'Showing a phone',
};

/** This PC's name as the daemon uses it when no display name is set. */
function defaultDeviceName() {
    try {
        const [ok, out] = GLib.spawn_command_line_sync('hostnamectl --pretty');
        const pretty = ok ? new TextDecoder().decode(out).trim() : '';
        if (pretty)
            return pretty;
    } catch {
        // fall through
    }
    return GLib.get_host_name().split('.')[0];
}

export default class CastdPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        const settings = this.getSettings();
        window._settings = settings;  // keep alive with the window
        window.set_default_size(560, 640);

        const page = new Adw.PreferencesPage({
            title: _('Wireless Display'),
            icon_name: 'video-display-symbolic',
        });
        window.add(page);

        // ---- Receiving -----------------------------------------------------
        const receiving = new Adw.PreferencesGroup({
            title: _('Receiving'),
            description: _('Phones and tablets find this PC under Cast / Screen mirroring.'),
        });
        page.add(receiving);

        const enabledRow = new Adw.SwitchRow({
            title: _('Receive screen casts'),
            subtitle: _('Show this PC as a wireless display to nearby devices'),
        });
        settings.bind('enabled', enabledRow, 'active', Gio.SettingsBindFlags.DEFAULT);
        receiving.add(enabledRow);

        const nameRow = new Adw.EntryRow({
            title: _('Display name (empty: %s)').format(defaultDeviceName()),
            show_apply_button: true,
            text: settings.get_string('device-name'),
        });
        nameRow.connect('apply', () => settings.set_string('device-name', nameRow.text.trim()));
        receiving.add(nameRow);

        const askRow = new Adw.SwitchRow({
            title: _('Ask before connecting'),
            subtitle: _('Show Accept / Decline for each new connection. Requests are declined while the screen is locked.'),
            active: settings.get_string('accept-mode') === 'ask',
        });
        askRow.connect('notify::active', () =>
            settings.set_string('accept-mode', askRow.active ? 'ask' : 'always'));
        settings.connect('changed::accept-mode', () =>
            (askRow.active = settings.get_string('accept-mode') === 'ask'));
        receiving.add(askRow);

        this._addTrusted(page, settings);

        // ---- Playback ------------------------------------------------------
        const playback = new Adw.PreferencesGroup({
            title: _('Playback'),
            description: _('Applies from the next connection.'),
        });
        page.add(playback);

        const fullscreenRow = new Adw.SwitchRow({
            title: _('Open in fullscreen'),
            subtitle: _('F11 or double-click toggles fullscreen in the window'),
        });
        settings.bind('start-fullscreen', fullscreenRow, 'active', Gio.SettingsBindFlags.DEFAULT);
        playback.add(fullscreenRow);

        const latencyRow = new Adw.SpinRow({
            title: _('Network buffer (ms)'),
            subtitle: _('Lower means less delay; raise it if the picture stutters'),
            adjustment: new Gtk.Adjustment({
                lower: 20, upper: 1000, step_increment: 10, page_increment: 100,
            }),
        });
        settings.bind('latency-ms', latencyRow, 'value', Gio.SettingsBindFlags.DEFAULT);
        playback.add(latencyRow);

        const controlRow = new Adw.SwitchRow({
            title: _('Control the phone from this PC (experimental)'),
            subtitle: _('Click, drag, scroll and type in the mirroring window; right-click is Back. Uses Miracast input if the phone offers it, otherwise USB debugging (needs adb, see README).'),
        });
        settings.bind('phone-control', controlRow, 'active', Gio.SettingsBindFlags.DEFAULT);
        playback.add(controlRow);

        // ---- Service -------------------------------------------------------
        const service = new Adw.PreferencesGroup({title: _('Service')});
        page.add(service);

        const statusRow = new Adw.ActionRow({title: _('castd'), subtitle: _('Checking…')});
        const restart = new Gtk.Button({
            label: _('Restart'),
            valign: Gtk.Align.CENTER,
            tooltip_text: _('Restart the castd background service'),
        });
        restart.connect('clicked', () => {
            Gio.Subprocess.new(['systemctl', '--user', 'restart', 'castd.service'],
                Gio.SubprocessFlags.NONE);
        });
        statusRow.add_suffix(restart);
        service.add(statusRow);

        this._watchStatus(window, statusRow);
    }

    /** "Trusted phones": names added with Always Allow, each removable. */
    _addTrusted(page, settings) {
        const group = new Adw.PreferencesGroup({
            title: _('Trusted phones'),
            description: _('These connect without asking, except while the screen is locked. A phone is recognised by the name it announces.'),
        });
        page.add(group);
        let rows = [];
        const rebuild = () => {
            rows.forEach(r => group.remove(r));
            const trusted = settings.get_strv('trusted-devices');
            rows = trusted.length ? trusted.map(name => {
                const row = new Adw.ActionRow({title: name});
                const remove = new Gtk.Button({
                    icon_name: 'user-trash-symbolic',
                    valign: Gtk.Align.CENTER,
                    tooltip_text: _('Ask again before this phone connects'),
                    css_classes: ['flat'],
                });
                remove.connect('clicked', () => settings.set_strv('trusted-devices',
                    settings.get_strv('trusted-devices').filter(n => n !== name)));
                row.add_suffix(remove);
                return row;
            }) : [new Adw.ActionRow({
                title: _('None yet'),
                subtitle: _('Choose “Always Allow” when a phone asks to connect.'),
            })];
            rows.forEach(r => group.add(r));
        };
        const id = settings.connect('changed::trusted-devices', rebuild);
        group.connect('destroy', () => settings.disconnect(id));
        rebuild();
    }

    /** Keep the service row's subtitle in step with the daemon. */
    _watchStatus(window, row) {
        const bus = Gio.DBus.session;
        const refresh = () => {
            bus.call(BUS_NAME, OBJECT_PATH, 'org.freedesktop.DBus.Properties', 'GetAll',
                new GLib.Variant('(s)', [INTERFACE]), null, Gio.DBusCallFlags.NO_AUTO_START,
                2000, null, (conn, res) => {
                    try {
                        const [props] = conn.call_finish(res).recursiveUnpack();
                        let text = _(STATE_TEXT[props.State] ?? props.State);
                        if (props.State === 'error' && props.Error)
                            text += ` — ${props.Error}`;
                        row.subtitle = _('Version %s · %s').format(props.Version, text);
                    } catch {
                        row.subtitle = _('Not running');
                    }
                });
        };
        const subs = [
            bus.signal_subscribe(BUS_NAME, 'org.freedesktop.DBus.Properties', 'PropertiesChanged',
                OBJECT_PATH, null, Gio.DBusSignalFlags.NONE, refresh),
            bus.signal_subscribe('org.freedesktop.DBus', 'org.freedesktop.DBus',
                'NameOwnerChanged', '/org/freedesktop/DBus', BUS_NAME,
                Gio.DBusSignalFlags.NONE, refresh),
        ];
        window.connect('close-request', () => {
            subs.forEach(id => bus.signal_unsubscribe(id));
            return false;
        });
        refresh();
    }
}
