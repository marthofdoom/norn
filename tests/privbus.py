"""A private session bus (its own dbus-daemon in a temp directory) for tests; the real session bus is never used.
Skipped by callers when python3-dbus, python3-gi or dbus-daemon is missing."""
import getpass
import os
import shutil
import subprocess
import sys
import tempfile

CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path=%(sock)s</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow user="%(me)s"/>
    <allow own="*"/>
    <allow send_type="method_call"/>
    <allow send_type="signal"/>
    <allow send_requested_reply="true" send_type="method_return"/>
    <allow send_requested_reply="true" send_type="error"/>
    <allow receive_type="method_call"/>
    <allow receive_type="method_return"/>
    <allow receive_type="error"/>
    <allow receive_type="signal"/>
  </policy>
</busconfig>
"""
HAVE = shutil.which("dbus-daemon") is not None
try:
    import dbus  # noqa: F401
    import gi  # noqa: F401
except ImportError:
    HAVE = False
HERE = os.path.dirname(os.path.abspath(__file__))


class PrivateBus:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        with open(t + "/bus.conf", "w") as f:
            f.write(CONFIG % dict(sock=t + "/sock", me=getpass.getuser()))
        self.address = "unix:path=" + t + "/sock"
        self.daemon = subprocess.Popen(["dbus-daemon", "--config-file=" + t + "/bus.conf", "--nofork", "--print-address"],
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.daemon.stdout.readline()
        self.procs = []

    def env(self, **extra):
        e = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=self.address)
        e.pop("DBUS_STARTER_ADDRESS", None)
        e.update(extra)
        return e

    def conn(self):
        import dbus.bus
        return dbus.bus.BusConnection(self.address)

    def spawn(self, script, *args, **env):
        """Run tests/<script> on this bus; returns once it printed "ready"."""
        p = subprocess.Popen([sys.executable, os.path.join(HERE, script), *args], env=self.env(**env),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        line = p.stdout.readline()
        if line.strip() != "ready":
            p.kill()
            raise RuntimeError("%s did not start: %s %s" % (script, line, p.stderr.read()))
        return p

    def close(self):
        for p in self.procs + [self.daemon]:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()
        self.tmp.cleanup()
