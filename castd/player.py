"""Launch and supervise the player window process (castd.player_app)."""
import os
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
        if self.port:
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
        self.proc = launcher.spawnv(argv)
        self._read_output(Gio.DataInputStream.new(self.proc.get_stdout_pipe()))
        self.proc.wait_async(None, self._exited)
        self.log(f"player: started (pid {self.proc.get_identifier()})")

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
