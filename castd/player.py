"""Launch and supervise the player window process (castd.player_app)."""
import os
import sys

from gi.repository import Gio, GLib

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Player:
    """on_exit(code): 0 = window closed by the user, 2 = playback error,
    negative = killed by us."""

    def __init__(self, title, on_exit, fullscreen=False, latency_ms=80, port=None, log=print):
        self.title, self.on_exit, self.log = title, on_exit, log
        self.port = port
        self.fullscreen, self.latency_ms = fullscreen, latency_ms
        self.proc = None
        self.stopping = False

    def start(self):
        argv = [sys.executable, "-m", "castd.player_app", "--title", self.title,
                "--latency", str(self.latency_ms)]
        if self.fullscreen:
            argv.append("--fullscreen")
        if self.port:
            argv += ["--port", str(self.port)]
        launcher = Gio.SubprocessLauncher.new(
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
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

    def stop(self):
        if self.proc:
            self.stopping = True
            self.proc.send_signal(15)

    @property
    def running(self):
        return self.proc is not None
