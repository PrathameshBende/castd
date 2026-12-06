"""The daemon opens the RTP port before PLAY and hands it to the window."""
import socket

from castd.player import Player


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_rtp_port_is_open_before_the_window_starts():
    port = free_udp_port()
    sock = Player("Phone", lambda code: None, port=port, log=lambda m: None)._bind_rtp()
    try:
        assert sock.getsockname()[1] == port
        # a packet sent now waits in the socket instead of bouncing as "port unreachable"
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.connect(("127.0.0.1", port))
        tx.send(b"first packet")
        sock.settimeout(1)
        assert sock.recv(64) == b"first packet"
        tx.send(b"again")  # no ECONNREFUSED
        tx.close()
    finally:
        sock.close()


def test_port_in_use_falls_back_to_the_window_opening_it():
    port = free_udp_port()
    busy = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    busy.bind(("0.0.0.0", port))
    logs = []
    try:
        assert Player("Phone", lambda code: None, port=port, log=logs.append)._bind_rtp() is None
        assert "could not open UDP port" in logs[0]
    finally:
        busy.close()
