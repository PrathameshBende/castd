"""Small Linux networking helpers (sysfs and iproute2)."""
import os
import subprocess


def iface_ipv4(ifname):
    """First IPv4 address of an interface as 'a.b.c.d/nn', or None."""
    out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", ifname],
                         capture_output=True, text=True).stdout
    for tok in out.split():
        if "/" in tok and tok[0].isdigit():
            return tok
    return None


def gateway_of(ifname):
    """Default gateway NetworkManager set for an interface, or None."""
    out = subprocess.run(["nmcli", "-g", "IP4.GATEWAY", "device", "show", ifname],
                         capture_output=True, text=True).stdout.strip()
    return out or None


def newest_p2p_interface(parent):
    """Most recently created Wi-Fi Direct group interface (p2p-<parent>-N)."""
    best = None
    prefix = f"p2p-{parent}-"
    for name in os.listdir("/sys/class/net"):
        if not name.startswith(prefix):
            continue
        try:
            with open(f"/sys/class/net/{name}/ifindex") as f:
                idx = int(f.read())
        except (OSError, ValueError):
            continue
        if best is None or idx > best[0]:
            best = (idx, name)
    return best[1] if best else None
