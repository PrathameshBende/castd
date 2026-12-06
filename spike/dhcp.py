"""Minimal DHCP client for the Wi-Fi Direct group link (Fedora ships no dhclient).

When the phone is group owner it runs a DHCP server (Android uses 192.168.49.1/24).
We do DISCOVER -> OFFER -> REQUEST -> ACK over a raw packet socket (the interface
has no IPv4 address yet, so normal UDP sockets can't send or receive), then bring
the address up with `ip`. Needs root.
"""
import random
import socket
import struct
import subprocess
import time

MAGIC = b"\x63\x82\x53\x63"
DISCOVER, OFFER, REQUEST, ACK, NAK = 1, 2, 3, 5, 6


def _mac(ifname):
    with open(f"/sys/class/net/{ifname}/address") as f:
        return bytes.fromhex(f.read().strip().replace(":", ""))


def _packet(xid, mac, msg_type, extra=b""):
    hdr = struct.pack(">BBBBIHH4s4s4s4s16s64s128s",
                      1, 1, 6, 0, xid, 0, 0x8000,  # op, htype, hlen, hops, xid, secs, broadcast flag
                      b"\0" * 4, b"\0" * 4, b"\0" * 4, b"\0" * 4,
                      mac.ljust(16, b"\0"), b"\0" * 64, b"\0" * 128)
    opts = bytes([53, 1, msg_type]) + bytes([61, 7, 1]) + mac
    opts += bytes([55, 3, 1, 3, 6])  # ask for subnet mask, router, DNS
    return hdr + MAGIC + opts + extra + b"\xff"


def _parse(data, xid):
    if len(data) < 240 or data[236:240] != MAGIC:
        return None
    if struct.unpack(">I", data[4:8])[0] != xid:
        return None
    opts, i = {}, 240
    while i < len(data) and data[i] != 255:
        if data[i] == 0:
            i += 1
            continue
        code, ln = data[i], data[i + 1]
        opts[code] = data[i + 2:i + 2 + ln]
        i += 2 + ln
    return {"yiaddr": socket.inet_ntoa(data[16:20]), "opts": opts,
            "type": opts.get(53, b"\0")[0]}


ETH_P_IP = 0x0800


def _csum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f">{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def _ip_udp(payload):
    """Wrap a DHCP payload in IPv4/UDP, 0.0.0.0:68 -> 255.255.255.255:67."""
    udp = struct.pack(">HHHH", 68, 67, 8 + len(payload), 0) + payload  # UDP checksum optional
    hdr = struct.pack(">BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                      b"\0" * 4, b"\xff" * 4)
    hdr = hdr[:10] + struct.pack(">H", _csum(hdr)) + hdr[12:]
    return hdr + udp


def _udp_payload(pkt):
    """Return the payload of an IPv4/UDP packet addressed to port 68, else None."""
    if len(pkt) < 28 or pkt[0] >> 4 != 4 or pkt[9] != 17:
        return None
    ihl = (pkt[0] & 0x0F) * 4
    if struct.unpack(">H", pkt[ihl + 2:ihl + 4])[0] != 68:
        return None
    return pkt[ihl + 8:]


def _wait(sock, xid, want, deadline):
    while time.monotonic() < deadline:
        sock.settimeout(max(0.1, deadline - time.monotonic()))
        try:
            pkt = sock.recv(65535)
        except socket.timeout:
            return None
        payload = _udp_payload(pkt)
        msg = _parse(payload, xid) if payload else None
        if msg and msg["type"] in (want, NAK):
            return msg
    return None


def iface_ipv4(ifname):
    out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", ifname],
                         capture_output=True, text=True).stdout
    for tok in out.split():
        if "/" in tok and tok[0].isdigit():
            return tok
    return None


def lease(ifname, timeout=15, log=print):
    """Get and apply a lease. Returns dict(ip, prefix, server, router)."""
    subprocess.run(["ip", "link", "set", "dev", ifname, "up"], check=False)
    mac = _mac(ifname)
    s = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(ETH_P_IP))
    s.bind((ifname, ETH_P_IP))
    bcast = (ifname, ETH_P_IP, 0, 0, b"\xff" * 6)
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            xid = random.getrandbits(32)
            s.sendto(_ip_udp(_packet(xid, mac, DISCOVER)), bcast)
            offer = _wait(s, xid, OFFER, min(deadline, time.monotonic() + 3))
            if not offer or offer["type"] != OFFER:
                log("dhcp: no offer yet, retrying")
                continue
            server = offer["opts"].get(54)
            req = bytes([50, 4]) + socket.inet_aton(offer["yiaddr"])
            if server:
                req += bytes([54, 4]) + server
            s.sendto(_ip_udp(_packet(xid, mac, REQUEST, req)), bcast)
            ack = _wait(s, xid, ACK, min(deadline, time.monotonic() + 3))
            if not ack or ack["type"] != ACK:
                log("dhcp: request not acknowledged, retrying")
                continue
            mask = ack["opts"].get(1, socket.inet_aton("255.255.255.0"))
            prefix = bin(struct.unpack(">I", mask)[0]).count("1")
            server_ip = socket.inet_ntoa(ack["opts"].get(54, server or b"\0\0\0\0"))
            router = ack["opts"].get(3)
            info = {"ip": ack["yiaddr"], "prefix": prefix, "server": server_ip,
                    "router": socket.inet_ntoa(router[:4]) if router else server_ip}
            subprocess.run(["ip", "addr", "add", f"{info['ip']}/{prefix}", "dev", ifname],
                           check=False)
            return info
        raise TimeoutError(f"no DHCP lease on {ifname} within {timeout}s")
    finally:
        s.close()
