/* castd@local - GNOME Shell extension for the castd wireless display receiver.
 *
 * - Quick Settings toggle "Wireless Display": on/off (the 'enabled' setting),
 *   status in the subtitle, a menu with details, Disconnect and Settings.
 * - Panel icon while a phone is connecting or being shown.
 * - Connection prompt: castd emits ConnectionRequest when a phone asks to
 *   connect; we show a notification with Decline / Always Allow / Accept.
 *   Trusted phones (Always Allow) connect without asking. While the screen is
 *   locked, every request is declined without asking.
 *
 * Talks to the daemon on the session bus (local.castd, /local/castd). All calls
 * are asynchronous, so a stuck daemon can't freeze the Shell.
 */

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import {Extension, gettext as _} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';

const BUS_NAME = 'local.castd';
const OBJECT_PATH = '/local/castd';
const DAEMON_XML = `
<node>
  <interface name="local.castd.Daemon">
    <property name="State" type="s" access="read"/>
    <property name="Error" type="s" access="read"/>
    <property name="DeviceName" type="s" access="read"/>
    <property name="PeerName" type="s" access="read"/>
    <property name="Resolution" type="s" access="read"/>
    <property name="Enabled" type="b" access="read"/>
    <property name="Version" type="s" access="read"/>
    <method name="SetEnabled"><arg type="b" direction="in"/></method>
    <method name="Accept"/>
    <method name="Reject"/>
    <method name="Disconnect"/>
    <method name="RegisterPrompter"/>
    <method name="UnregisterPrompter"/>
    <signal name="ConnectionRequest"><arg type="s" name="peer_name"/></signal>
  </interface>
</node>`;
const DaemonProxy = Gio.DBusProxy.makeProxyWrapper(DAEMON_XML);

const ICON = 'video-display-symbolic';
const ICON_MIRRORING = 'screen-shared-symbolic';
// States in which a phone is involved: show the panel icon and "Disconnect".
const ACTIVE_STATES = ['request', 'connecting', 'negotiating', 'mirroring'];

function call(proxy, method) {
    proxy?.[`${method}Remote`]((_result, error) => {
        if (error)
            console.warn(`castd: ${method} failed: ${error.message}`);
    });
}

/** What the daemon is doing, as {state, short, detail} for the UI. */
function describe(proxy) {
    const state = proxy?.g_name_owner ? proxy.State ?? 'starting' : 'stopped';
    const peer = proxy?.PeerName || _('Phone');
    switch (state) {
    case 'stopped':
        return {state, short: _('Not running'), detail: _('The castd service is not running.')};
    case 'starting':
        return {state, short: _('Starting…'), detail: ''};
    case 'error':
        return {state, short: _('Unavailable'), detail: proxy.Error};
    case 'disabled':
        return {state, short: _('Off'), detail: ''};
    case 'idle':
        return {state, short: proxy.DeviceName,
            detail: _('Visible to nearby phones as “%s”').format(proxy.DeviceName)};
    case 'request':
        return {state, short: _('%s wants to connect').format(peer), detail: ''};
    case 'connecting':
    case 'negotiating':
        return {state, short: _('Connecting…'), detail: _('Connecting to %s').format(peer)};
    case 'mirroring':
        return {state, short: peer,
            detail: proxy.Resolution
                ? _('Showing %s (%s)').format(peer, proxy.Resolution)
                : _('Showing %s').format(peer)};
    default:
        return {state, short: state, detail: ''};
    }
}

const CastdToggle = GObject.registerClass(
class CastdToggle extends QuickSettings.QuickMenuToggle {
    _init(extension) {
        super._init({
            title: _('Mirroring'),  // "Wireless Display" doesn't fit the tile
            iconName: ICON,
            toggleMode: true,
        });
        this._extension = extension;

        extension.settings.bind('enabled', this, 'checked', Gio.SettingsBindFlags.DEFAULT);

        this.menu.setHeader(ICON, _('Wireless Display'));

        this._detailItem = new PopupMenu.PopupMenuItem('', {reactive: false, can_focus: false});
        this._detailItem.label.clutter_text.line_wrap = true;
        this.menu.addMenuItem(this._detailItem);

        this._disconnectItem = this.menu.addAction(_('Disconnect'),
            () => call(extension.proxy, 'Disconnect'));

        this._startItem = this.menu.addAction(_('Start castd service'),
            () => extension.startService());

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this.menu.addAction(_('Wireless Display Settings'),
            () => extension.openPreferences());
    }

    sync(info) {
        const enabled = this._extension.settings.get_boolean('enabled');
        this.subtitle = enabled || info.state === 'stopped' ? info.short : null;
        this.iconName = info.state === 'mirroring' ? ICON_MIRRORING : ICON;
        this.menu.setHeader(this.iconName, _('Wireless Display'), info.short);
        this._detailItem.label.text = info.detail;
        this._detailItem.visible = Boolean(info.detail);
        this._disconnectItem.visible = ACTIVE_STATES.includes(info.state);
        this._startItem.visible = info.state === 'stopped';
    }
});

const CastdIndicator = GObject.registerClass(
class CastdIndicator extends QuickSettings.SystemIndicator {
    _init(extension) {
        super._init();
        this._icon = this._addIndicator();
        this._icon.icon_name = ICON;
        this._icon.visible = false;

        this.toggle = new CastdToggle(extension);
        this.quickSettingsItems.push(this.toggle);
    }

    sync(info) {
        // Nothing of castd on the lock screen: no toggling it from there.
        this.toggle.visible = !info.locked;
        this._icon.visible = !info.locked && ACTIVE_STATES.includes(info.state);
        this._icon.icon_name = info.state === 'mirroring' ? ICON_MIRRORING : ICON;
        this.toggle.sync(info);
    }

    destroy() {
        this.quickSettingsItems.forEach(item => item.destroy());
        super.destroy();
    }
});

export default class CastdExtension extends Extension {
    enable() {
        this.settings = this.getSettings();
        this.proxy = null;
        this._request = null;   // the open connection-request notification
        this._source = null;

        this._indicator = new CastdIndicator(this);
        Main.panel.statusArea.quickSettings.addExternalIndicator(this._indicator);
        this.settings.connectObject('changed::enabled', () => this._sync(), this);
        Main.sessionMode.connectObject('updated', () => this._sync(), this);
        this._sync();

        this._cancellable = new Gio.Cancellable();
        new DaemonProxy(Gio.DBus.session, BUS_NAME, OBJECT_PATH, (proxy, error) => {
            if (error) {
                if (!error.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                    console.warn(`castd: could not reach the daemon: ${error.message}`);
                return;
            }
            this.proxy = proxy;
            proxy.connectObject(
                'g-properties-changed', () => this._sync(),
                'notify::g-name-owner', () => this._onOwnerChanged(),
                this);
            this._requestSignal = proxy.connectSignal('ConnectionRequest',
                (_proxy, _sender, [peer]) => this._showRequest(peer));
            this._onOwnerChanged();
        }, this._cancellable, Gio.DBusProxyFlags.DO_NOT_AUTO_START);
    }

    disable() {
        // Kept running on the lock screen (session-modes) so phone requests are
        // declined there rather than auto-accepted; disabled only when the user
        // turns the extension off or logs out.
        this._cancellable.cancel();
        if (this.proxy) {
            if (this.proxy.g_name_owner)
                call(this.proxy, 'UnregisterPrompter');
            this.proxy.disconnectSignal(this._requestSignal);
            this.proxy.disconnectObject(this);
            this.proxy = null;
        }
        this._closeRequest();
        this._source?.destroy();
        this._source = null;
        Main.sessionMode.disconnectObject(this);
        this.settings.disconnectObject(this);
        this.settings = null;
        this._indicator.destroy();
        this._indicator = null;
    }

    _onOwnerChanged() {
        // A (re)started daemon forgets us: register again so it asks before
        // accepting a phone instead of accepting automatically.
        if (this.proxy?.g_name_owner)
            call(this.proxy, 'RegisterPrompter');
        this._sync();
    }

    _sync() {
        const info = {...describe(this.proxy), locked: Main.sessionMode.isLocked};
        this._indicator?.sync(info);
        if (info.state !== 'request')
            this._closeRequest();  // answered elsewhere, timed out, or the phone gave up
    }

    startService() {
        try {
            Gio.Subprocess.new(['systemctl', '--user', 'start', 'castd.service'],
                Gio.SubprocessFlags.NONE);
        } catch (e) {
            console.warn(`castd: could not start the service: ${e.message}`);
        }
    }

    // ---- connection prompt ---------------------------------------------------
    _showRequest(peer) {
        this._closeRequest();
        if (Main.sessionMode.isLocked) {
            call(this.proxy, 'Reject');
            return;
        }
        if (this.settings.get_strv('trusted-devices').includes(peer)) {
            call(this.proxy, 'Accept');
            const note = new MessageTray.Notification({
                source: this._ensureSource(),
                title: _('%s is sharing its screen').format(peer),
                body: _('A trusted phone. Manage trusted phones in Wireless Display Settings.'),
                iconName: ICON,
            });
            this._source.addNotification(note);
            return;
        }
        const notification = new MessageTray.Notification({
            source: this._ensureSource(),
            title: _('%s wants to share its screen').format(peer),
            body: _('Accept to show it in a window on this PC.'),
            iconName: ICON,
            urgency: MessageTray.Urgency.CRITICAL,
        });
        notification.addAction(_('Decline'), () => this._answer(notification, 'Reject'));
        notification.addAction(_('Always Allow'), () => {
            const trusted = this.settings.get_strv('trusted-devices');
            if (!trusted.includes(peer))
                this.settings.set_strv('trusted-devices', [...trusted, peer]);
            this._answer(notification, 'Accept');
        });
        notification.addAction(_('Accept'), () => this._answer(notification, 'Accept'));
        notification.connect('destroy', (_n, reason) => {
            if (this._request !== notification)
                return;
            this._request = null;
            if (reason === MessageTray.NotificationDestroyedReason.DISMISSED)
                call(this.proxy, 'Reject');  // closed with ×
        });
        this._request = notification;
        this._source.addNotification(notification);
    }

    _ensureSource() {
        if (!this._source) {
            this._source = new MessageTray.Source({
                title: _('Wireless Display'),
                iconName: ICON,
            });
            this._source.connect('destroy', () => (this._source = null));
            Main.messageTray.add(this._source);
        }
        return this._source;
    }

    _answer(notification, method) {
        if (this._request === notification)
            this._request = null;  // so the destroy that follows doesn't Reject
        call(this.proxy, method);
    }

    _closeRequest() {
        const notification = this._request;
        this._request = null;
        notification?.destroy(MessageTray.NotificationDestroyedReason.SOURCE_CLOSED);
    }
}
