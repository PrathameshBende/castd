"""Launch and supervise the player window process (castd.player_app)."""
import os
import socket
import sys

from gi.repository import Gio, GLib

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Player:
    """on_exit(code): 0 = window closed by the user, 2 = playback error,
    negative = killed by us."""

    def __init__(self, title, on_exit, fullscreen=False, latency_ms=80, port=None, uibc=None,
                 control=False, phone_ip=None, on_keyframe=None, audio="aac", log=print):
        self.title, self.on_exit, self.log = title, on_exit, log
        self.port, self.uibc = port, uibc  # uibc: (ip, port) to send input to, or None
        self.control, self.phone_ip = control, phone_ip
        self.on_keyframe = on_keyframe  # the window wants a keyframe (recording starts)
        self.audio = audio              # the phone's audio codec: aac, lpcm or none
        self.fullscreen, self.latency_ms = fullscreen, latency_ms
        self.proc = None
        self.stopping = False

    def start(self):
        argv = [sys.executable, "-m", "castd.player_app", "--title", self.title,
                "--latency", str(self.latency_ms)]
        if self.fullscreen:
            argv.append("--fullscreen")
        argv += ["--audio", self.audio]
        rtp_sock = self._bind_rtp()
        if rtp_sock:
            argv += ["--rtp-fd", "3"]
        elif self.port:
            argv += ["--port", str(self.port)]
        if self.uibc:
            argv += ["--uibc", f"{self.uibc[0]}:{self.uibc[1]}"]
        if self.control:
            argv.append("--control")
            if self.phone_ip:
                argv += ["--phone-ip", self.phone_ip]
        launcher = Gio.SubprocessLauncher.new(
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE
            | Gio.SubprocessFlags.STDIN_PIPE)
        launcher.set_cwd(PROJECT_ROOT)
        launcher.setenv("PYTHONPATH", PROJECT_ROOT, True)
        if rtp_sock:
            launcher.take_fd(os.dup(rtp_sock.fileno()), 3)
        try:
            self.proc = launcher.spawnv(argv)
        finally:
            if rtp_sock:
                rtp_sock.close()  # the window holds its own copy now
        self._read_output(Gio.DataInputStream.new(self.proc.get_stdout_pipe()))
        self.proc.wait_async(None, self._exited)
        self.log(f"player: started (pid {self.proc.get_identifier()})")

    def _bind_rtp(self):
        """Open the RTP port here, before SETUP/PLAY, and hand it to the window.

        The window takes a second or so to start (Python, GTK, GStreamer). If the
        phone's first packets reach a port nobody has opened yet, the laptop answers
        "port unreachable" and Xiaomi phones end the cast on the spot. A socket that
        is already bound just queues the packets until the window reads them."""
        if not self.port:
            return None
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
            sock.bind(("0.0.0.0", self.port))
        except OSError as e:
            sock.close()
            self.log(f"player: could not open UDP port {self.port} early ({e}); "
                     "the window will open it")
            return None
        return sock

    def _read_output(self, stream):
        def got_line(s, res):
            try:
                line, _ = s.read_line_finish_utf8(res)
            except GLib.Error:
                return
            if line is None:
                return
            if line.strip():
                self.log(f"player: {line.strip()}")
                if line.strip() == "castd-player: request keyframe" and self.on_keyframe:
                    self.on_keyframe()
            s.read_line_async(GLib.PRIORITY_DEFAULT, None, got_line)
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, got_line)

    def _exited(self, proc, res):
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        if proc.get_if_signaled():
            code = -proc.get_term_sig()
        else:
            code = proc.get_exit_status()
        self.proc = None
        self.on_exit(-1 if self.stopping else code)

    def set_uibc(self, target):
        """Tell the running window where to send input (or to stop): one line on stdin."""
        self.uibc = target
        if not self.proc:
            return
        line = f"uibc {target[0]}:{target[1]}\n" if target else "uibc off\n"
        try:
            self.proc.get_stdin_pipe().write_all(line.encode(), None)
        except GLib.Error as e:
            self.log(f"player: could not pass the phone control setting: {e.message}")

    def stop(self):
        if self.proc:
            self.stopping = True
            self.proc.send_signal(15)

    @property
    def running(self):
        return self.proc is not None
