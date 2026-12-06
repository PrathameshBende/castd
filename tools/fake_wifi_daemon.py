#!/usr/bin/env python3
"""Run the real castd daemon (not --dev) against tools/fake_wifi.py.

The only thing patched is castd.netutil, which reads real network interfaces
(sysfs, iproute2): the dummy group link is the loopback device, so the phone
is at 127.0.0.1 (where tools/dummy_phone.py listens). Everything else (Wi-Fi
Direct setup, pairing signals, NetworkManager calls, loss and sleep handling)
is castd's real code, talking to the fakes.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if not (os.environ.get("CASTD_FAKE_WIFI") == "1" and os.environ.get("DBUS_SYSTEM_BUS_ADDRESS")):
    sys.exit("fake_wifi_daemon: set CASTD_FAKE_WIFI=1 and DBUS_SYSTEM_BUS_ADDRESS (private bus)")

from castd import netutil  # noqa: E402

netutil.newest_p2p_interface = lambda parent: "lo"
netutil.iface_ipv4 = lambda ifname: "127.0.0.1/8" if ifname == "lo" else None
netutil.gateway_of = lambda ifname: "127.0.0.1"

from castd.daemon import main  # noqa: E402

sys.exit(main())
