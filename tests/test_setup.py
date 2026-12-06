"""setup.sh install + uninstall round trip in a throwaway HOME. Every command
that would touch the real system (systemctl, sudo, gnome-extensions, nmcli,
gsettings, dconf, dnf) is replaced by a stub that only logs its arguments."""
import os
import subprocess

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUBS = {
    "systemctl": "", "sudo": "", "gnome-extensions": "", "dconf": "",
    "dnf": "exit 1", "nmcli": "echo enabled", "gsettings": "echo \"''\"",
}


@pytest.fixture
def sandbox(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "calls.log"
    for name, body in STUBS.items():
        f = stubs / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n{body}\n')
        f.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k not in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
                        "XDG_DATA_HOME")}
    env.update(HOME=str(home), PATH=f"{stubs}:{os.environ['PATH']}")
    return home, env, log


def run(env, *args):
    r = subprocess.run([os.path.join(REPO, "setup.sh"), *args], env=env, cwd=REPO,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def test_install_then_uninstall(sandbox):
    home, env, log = sandbox
    app = home / ".local/share/castd/app"
    ext = home / ".local/share/gnome-shell/extensions/castd@local"
    schema = home / ".local/share/glib-2.0/schemas/org.gnome.shell.extensions.castd.gschema.xml"
    unit = home / ".config/systemd/user/castd.service"

    out = run(env)
    assert (app / "castd" / "daemon.py").exists() and (app / "castd-daemon.py").exists()
    assert not list(app.rglob("__pycache__"))
    assert (ext / "extension.js").exists() and (ext / "schemas" / "gschemas.compiled").exists()
    assert schema.exists()
    assert str(app) in unit.read_text()
    calls = log.read_text()
    assert "gnome-extensions enable castd@local" in calls
    assert "systemctl --user restart castd.service" in calls
    assert "dnf" not in calls
    assert "castd is running" in out

    run(env, "--uninstall")
    for path in (app, ext, schema, unit):
        assert not path.exists(), path
    calls = log.read_text()
    assert "systemctl --user disable --now castd.service" in calls
    assert "gnome-extensions disable castd@local" in calls
    policy = f"/etc/dbus-1/system.d/castd-{os.environ.get('USER')}.conf"
    if os.path.exists(policy):  # the real file is only "removed" through the sudo stub
        assert f"sudo rm -f {policy}" in calls
    assert "dconf reset" not in calls  # settings kept unless the user says so
