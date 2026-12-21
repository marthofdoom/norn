"""root/norn-control on a PRIVATE dbus-daemon started by the test (never the real system bus), with stand-ins for
polkit and systemd (tests/fake_services.py). Skipped when python3-dbus, python3-gi or dbus-daemon is missing."""
import getpass
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

import _path
import norn_switches as sw

try:
    import dbus
    import gi  # noqa: F401
    HAVE = shutil.which("dbus-daemon") is not None
except ImportError:
    HAVE = False

CONTROL = os.path.join(_path.ROOT, "root", "norn-control")
POLICY = os.path.join(_path.ROOT, "root", "io.github.marthofdoom.norn.Control.conf")
FAKES = os.path.join(_path.ROOT, "tests", "fake_services.py")
NAME = "io.github.marthofdoom.norn.Control"
PATH = "/io/github/marthofdoom/norn/Control"
UID = os.getuid()

CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path=%(sock)s</listen>
  <auth>EXTERNAL</auth>
  <servicedir>%(services)s</servicedir>
  <policy context="default">
    <allow user="*"/>
    <deny own="*"/>
    <deny send_type="method_call"/>
    <allow send_type="signal"/>
    <allow send_requested_reply="true" send_type="method_return"/>
    <allow send_requested_reply="true" send_type="error"/>
    <allow receive_type="method_call"/>
    <allow receive_type="method_return"/>
    <allow receive_type="error"/>
    <allow receive_type="signal"/>
    <allow send_destination="org.freedesktop.DBus" send_interface="org.freedesktop.DBus"/>
    <allow send_destination="org.freedesktop.PolicyKit1"/>
    <allow send_destination="org.freedesktop.systemd1"/>
  </policy>
  <policy user="%(me)s">
    <allow own="org.freedesktop.PolicyKit1"/>
    <allow own="org.freedesktop.systemd1"/>
  </policy>
  <include>%(policy)s</include>
</busconfig>
"""


def load_module():
    loader = importlib.machinery.SourceFileLoader("norn_control", CONTROL)
    spec = importlib.util.spec_from_loader("norn_control", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True                  # no root/__pycache__ in the repo
    loader.exec_module(mod)
    return mod


class PrivateBus:
    """A dbus-daemon with the REAL policy file of norn-control (user root replaced by the current user), the fake
    polkit and systemd, and norn-control D-Bus activated with the given hooks."""

    def __init__(self, **hooks):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.sock, self.fk, self.sw, self.st = t + "/sock", t + "/fk", t + "/sw", t + "/st"
        for d in (self.fk, self.sw, self.st, t + "/services"):
            os.mkdir(d)
        os.chmod(self.sw, 0o755)
        os.chmod(self.st, 0o755)
        with open(POLICY) as f, open(t + "/policy.conf", "w") as g:
            g.write(f.read().replace('user="root"', 'user="%s"' % getpass.getuser()))
        with open(t + "/services/%s.service" % NAME, "w") as f:
            f.write("[D-BUS Service]\nName=%s\nExec=%s -I %s\n" % (NAME, sys.executable, CONTROL))
        with open(t + "/bus.conf", "w") as f:
            f.write(CONFIG % dict(sock=self.sock, services=t + "/services", me=getpass.getuser(), policy=t + "/policy.conf"))
        self.address = "unix:path=" + self.sock
        env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=self.address, SWITCH_DIR=self.sw, STATE_DIR=self.st,
                   OWNER=str(UID), POLKIT_TIMEOUT="2", IDLE_EXIT="60", MIN_GAP="0")
        env.update(hooks)
        self.daemon = subprocess.Popen(["dbus-daemon", "--config-file=" + t + "/bus.conf", "--nofork", "--print-address"],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.daemon.stdout.readline()
        self.write("enabled", str(UID))
        self.env = env
        self.fakes = None
        self.restart_fakes()

    def restart_fakes(self, *args):
        if self.fakes:
            self.fakes.kill()
            self.fakes.wait()
            self.fakes.stdout.close()
        self.fakes = subprocess.Popen([sys.executable, FAKES, self.fk, *args], env=self.env, stdout=subprocess.PIPE, text=True)
        self.fakes.stdout.readline()

    def write(self, name, text):
        with open(os.path.join(self.fk, name), "w") as f:
            f.write(text)

    def calls(self):
        try:
            with open(self.fk + "/calls.log") as f:
                return f.read().splitlines()
        except OSError:
            return []

    def conn(self):
        return dbus.bus.BusConnection(self.address)

    def iface(self, conn=None, name=NAME):
        conn = conn or self.conn()
        return dbus.Interface(conn.get_object(NAME, PATH, introspect=False), name)

    def owned(self):
        c = self.conn()
        try:
            return bool(c.name_has_owner(NAME))
        finally:
            c.close()

    def reset(self):
        for d in (self.sw, self.st):
            for n in os.listdir(d):
                os.unlink(os.path.join(d, n))
        for n in ("calls.log", "cancels.log", "polkit", "delay"):
            try:
                os.unlink(os.path.join(self.fk, n))
            except OSError:
                pass
        self.write("enabled", str(UID))

    def status_file(self, features=None, age=0, mode=0o644, text=None):
        p = "%s/%d.status" % (self.st, UID)
        f = {"configured": False, "supported": True, "applied": False, "reason": "", "switch": None}
        feats = {k: dict(f) for k in ("core_split", "cache_split", "pause")}
        for k, v in (features or {}).items():
            feats[k].update(v)
        with open(p, "w") as fh:
            fh.write(text if text is not None else json.dumps({"version": 1, "uid": UID, "conf": "ok", "game_active": False,
                                                              "features": feats}))
        os.chmod(p, mode)
        t = time.time() - age
        os.utime(p, (t, t))

    def switches_text(self):
        try:
            with open("%s/%d.switches" % (self.sw, UID)) as f:
                return f.read()
        except OSError:
            return None

    def close(self):
        for p in (self.fakes, self.daemon):
            p.kill()
            p.wait()
            p.stdout.close()
        # norn-control ends when its bus connection does
        self.tmp.cleanup()


def error_name(exc):
    return exc.get_dbus_name()


@unittest.skipUnless(HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class OnBus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bus = PrivateBus()
        c = cls.bus.conn()
        cls.was_owned = c.name_has_owner(NAME)               # nothing started it yet: D-Bus activation does
        c.close()

    @classmethod
    def tearDownClass(cls):
        cls.bus.close()

    def setUp(self):
        self.bus.reset()

    def status(self):
        return json.loads(self.bus.iface().GetStatus())

    def set(self, feature, on=True, conn=None):
        return self.bus.iface(conn).SetFeature(feature, on, timeout=10)

    # ---- activation, policy, allow-list ----
    def test_00_activated_by_the_first_call(self):
        self.assertFalse(self.was_owned)
        self.status()
        self.assertTrue(self.bus.owned())

    def test_policy_file_only_root_owns_the_name_and_two_methods_are_allowed(self):
        root = ET.parse(POLICY).getroot()
        owners = [(p.get("user") or p.get("context"), a.get("own")) for p in root for a in p if a.get("own")]
        self.assertEqual(owners, [("root", NAME)])
        members = sorted(a.get("send_member") for p in root if p.get("context") == "default" for a in p)
        self.assertEqual(members, ["GetStatus", "SetFeature"])

    def test_other_members_and_interfaces_are_blocked_by_the_bus_policy(self):
        for iface, member in ((NAME, "Quit"), ("org.freedesktop.DBus.Introspectable", "Introspect"),
                              ("org.freedesktop.DBus.Properties", "GetAll"), ("org.freedesktop.DBus.Peer", "Ping")):
            c = self.bus.conn()
            obj = c.get_object(NAME, PATH, introspect=False)
            with self.assertRaises(dbus.DBusException) as cm:
                if member == "GetAll":
                    dbus.Interface(obj, iface).GetAll(NAME)
                else:
                    getattr(dbus.Interface(obj, iface), member)()
            self.assertEqual(error_name(cm.exception), "org.freedesktop.DBus.Error.AccessDenied", member)
            c.close()

    def test_only_the_three_features_are_accepted(self):
        for bad in ("", "x", "CORE_SPLIT", "core_split ", " core_split", "core_split\n", "../x", "core_split;pause",
                    "core", "pause\0x".replace("\0", "")):
            with self.assertRaises(dbus.DBusException, msg=repr(bad)) as cm:
                self.set(bad)
            self.assertEqual(error_name(cm.exception), "org.freedesktop.DBus.Error.InvalidArgs", repr(bad))
        self.assertEqual(self.bus.calls(), [])                  # polkit was never asked
        self.assertIsNone(self.bus.switches_text())

    def test_wrong_argument_types_and_counts_are_errors(self):
        i = self.bus.iface()
        for call in (lambda: i.SetFeature("pause", 1), lambda: i.SetFeature("pause"), lambda: i.SetFeature(1, True),
                     lambda: i.GetStatus("extra"), lambda: i.SetFeature("pause", True, "extra")):
            with self.assertRaises(dbus.DBusException):
                call()
        self.assertEqual(self.bus.calls(), [])

    # ---- the caller ----
    def test_the_uid_is_the_one_the_bus_reports_and_the_answer_is_for_it(self):
        self.bus.status_file()
        self.assertEqual(self.status()["uid"], UID)
        other = "%s/%d.status" % (self.bus.st, UID + 1)
        with open(other, "w") as f:
            f.write("{}")
        self.assertEqual(self.status()["uid"], UID)               # a file of another uid is never looked at

    def test_a_uid_without_an_enabled_unit_is_refused_for_both_methods(self):
        self.bus.write("enabled", "")
        self.bus.write("polkit", "yes")
        with self.assertRaises(dbus.DBusException) as cm:
            self.status()
        self.assertTrue(error_name(cm.exception).endswith(".Error.Refused"))
        with self.assertRaises(dbus.DBusException) as cm:
            self.set("pause")
        self.assertTrue(error_name(cm.exception).endswith(".Error.Refused"))
        self.assertEqual(self.bus.calls(), [])
        self.assertIsNone(self.bus.switches_text())

    def test_root_is_refused(self):
        mod = load_module()
        ctl = mod.Control.__new__(mod.Control)

        class FakeBus:
            def get_unix_user(self, name):
                return 0
        ctl.bus = FakeBus()
        ctl.unit_enabled = lambda uid: True
        with self.assertRaises(mod.Refused):
            ctl.caller_uid(":1.5")

    # ---- authorisation ----
    def test_allowed_stores_the_switch_and_polkit_is_asked_about_the_caller(self):
        self.bus.write("polkit", "yes")
        c = self.bus.conn()
        self.set("pause", True, c)
        self.assertEqual(self.bus.switches_text(), "PAUSE=on\n")
        call = self.bus.calls()[0].split()
        self.assertEqual(call[:4], [c.get_unique_name(), "io.github.marthofdoom.norn.set-feature", "1", "system-bus-name"])
        self.assertTrue(call[4].startswith("norn-") and len(call[4]) > 12)               # a cancellation id
        self.set("core_split", False, c)
        self.set("pause", False, c)
        self.assertEqual(self.bus.switches_text(), "CORE_SPLIT=off\nPAUSE=off\n")
        st = os.stat("%s/%d.switches" % (self.bus.sw, UID))
        self.assertEqual(st.st_mode & 0o777, 0o644)
        c.close()

    def test_denied_error_and_timeout_store_nothing(self):
        for mode in ("no", "error", "hang"):
            self.bus.reset()
            self.bus.write("polkit", mode)
            t = time.monotonic()
            with self.assertRaises(dbus.DBusException, msg=mode) as cm:
                self.set("core_split")
            self.assertTrue(error_name(cm.exception).endswith(".Error.NotAuthorized"), mode)
            self.assertIsNone(self.bus.switches_text(), mode)
            if mode == "hang":
                self.assertLess(time.monotonic() - t, 6)           # the 2 s polkit timeout, not the bus default

    def cancels(self):
        try:
            with open(self.bus.fk + "/cancels.log") as f:
                return f.read().split()
        except OSError:
            return []

    def test_a_timeout_cancels_the_polkit_request(self):
        self.bus.write("polkit", "hang")
        with self.assertRaises(dbus.DBusException):
            self.set("pause")
        cid = self.bus.calls()[0].split()[4]
        self.assertTrue(wait_for(lambda: self.cancels() == [cid]))

    def test_a_caller_that_leaves_the_bus_cancels_the_request_and_stores_nothing(self):
        self.bus.write("polkit", "yes")
        self.bus.write("delay", "1.5")
        code = ("import dbus,sys\nb=dbus.SystemBus(private=True)\n"
                "dbus.Interface(b.get_object(%r,%r,introspect=False),%r).SetFeature('pause',True)\n" % (NAME, PATH, NAME))
        pr = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=self.bus.address))
        try:
            self.assertTrue(wait_for(lambda: self.bus.calls()))
            pr.kill()
            pr.wait()
            cid = self.bus.calls()[0].split()[4]
            self.assertTrue(wait_for(lambda: self.cancels() == [cid]))
            time.sleep(1.8)                                          # the late answer changes nothing
            self.assertIsNone(self.bus.switches_text())
            self.bus.write("polkit", "yes")
            self.bus.write("delay", "0")
            self.set("pause")                                        # and the pending slot was freed
            self.assertEqual(self.bus.switches_text(), "PAUSE=on\n")
        finally:
            pr.kill()

    def test_polkit_missing_is_a_denial(self):
        self.bus.restart_fakes("nopolkit")
        try:
            with self.assertRaises(dbus.DBusException) as cm:
                self.set("pause")
            self.assertTrue(error_name(cm.exception).endswith(".Error.NotAuthorized"), str(cm.exception))
            self.assertIsNone(self.bus.switches_text())
        finally:
            self.bus.restart_fakes()

    def test_status_is_answered_while_a_prompt_is_pending(self):
        self.bus.write("polkit", "yes")
        self.bus.write("delay", "1.5")
        self.bus.status_file()
        result = []
        th = threading.Thread(target=lambda: result.append(self.set("pause")))
        th.start()
        try:
            end = time.monotonic() + 5
            while not self.bus.calls() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertTrue(self.bus.calls())                      # polkit now holds the question
            t = time.monotonic()
            self.assertEqual(self.status()["uid"], UID)
            self.assertLess(time.monotonic() - t, 1.0)
            with self.assertRaises(dbus.DBusException) as cm:       # a second change waits its turn: refused, not queued
                self.set("core_split")
            self.assertTrue(error_name(cm.exception).endswith(".Error.Busy"))
            self.assertIsNone(self.bus.switches_text())            # nothing stored before the answer
        finally:
            th.join(10)
        self.assertEqual(self.bus.switches_text(), "PAUSE=on\n")

    # ---- the window's client talks to the same service ----
    def test_client_status_set_and_errors(self):
        client = sw.Client(self.bus.conn)
        self.bus.status_file({"pause": {"configured": True}})
        self.assertEqual(client.status()["features"]["pause"]["configured"], True)
        self.bus.write("polkit", "yes")
        client.set("core_split", True)
        self.assertEqual(self.bus.switches_text(), "CORE_SPLIT=on\n")
        self.bus.write("polkit", "no")
        with self.assertRaises(sw.ControlError) as cm:
            client.set("pause", True)
        self.assertEqual(cm.exception.kind, "denied")
        with self.assertRaises(sw.ControlError) as cm:
            client.set("nonsense", True)
        self.assertEqual(cm.exception.kind, "failed")
        self.bus.write("enabled", "")
        with self.assertRaises(sw.ControlError) as cm:
            client.status()
        self.assertEqual(cm.exception.kind, "refused")

    def test_client_error_names(self):
        c = sw.classify
        self.assertEqual(c("org.freedesktop.DBus.Error.ServiceUnknown", "x").text, "root part not installed")
        self.assertEqual(c("org.freedesktop.DBus.Error.Spawn.ExecFailed", "x").kind, "missing")
        self.assertEqual(c("org.freedesktop.systemd1.Whatever.ActivationFailed", "x").kind, "missing")
        self.assertEqual(c("io.github.marthofdoom.norn.Control.Error.Busy", "x").kind, "busy")
        self.assertEqual(c("org.freedesktop.DBus.Error.NoReply", "line one\nline two").text, "line one")
        self.assertEqual(c("", "").text, "failed")

    # ---- the answer ----
    def test_status_helper_not_running_stale_and_unsafe(self):
        s = self.status()
        self.assertEqual(s["helper"], "not running")
        self.assertEqual(s["features"]["pause"]["reason"], "the root service is not running")
        self.assertFalse(s["features"]["pause"]["supported"])
        self.bus.status_file(age=300)
        s = self.status()
        self.assertEqual(s["helper"], "stale")
        self.assertIn("not responding", s["features"]["core_split"]["reason"])
        self.bus.status_file(mode=0o666)                             # writable by others: not trusted
        self.assertEqual(self.status()["helper"], "not running")
        self.bus.status_file(text="{not json")
        self.assertEqual(self.status()["helper"], "not running")
        self.bus.status_file(age=5)
        self.assertEqual(self.status()["helper"], "ok")

    def test_the_l3_numbers_are_passed_on_but_only_plain_whitelisted_ones(self):
        feats = {k: {"configured": False, "supported": True, "applied": True, "reason": "", "switch": None}
                 for k in ("core_split", "cache_split", "pause")}
        l3 = {"mode": "auto", "ways_total": 16, "ways_background": 3, "game_occupancy_mib": 100, "background_share_mib": 8,
              "game_bandwidth_mib_s": -5, "ways_min": "1", "ways_max": True, "note": "x" * 500, "evil": 1,
              "background_occupancy_mib": 1 << 50}
        self.bus.status_file(text=json.dumps({"version": 1, "uid": UID, "conf": "ok", "game_active": True, "features": feats, "l3": l3}))
        got = self.status()["l3"]
        self.assertEqual(got, {"mode": "auto", "ways_total": 16, "ways_background": 3, "game_occupancy_mib": 100,
                               "background_share_mib": 8, "note": "x" * 120})
        self.bus.status_file(text=json.dumps({"version": 1, "uid": UID, "conf": "ok", "game_active": True, "features": feats,
                                              "l3": "no"}))
        self.assertEqual(self.status()["l3"], {})
        self.bus.status_file(age=300)
        self.assertEqual(self.status()["l3"], {})

    def test_status_has_the_stored_switch_and_a_pending_flag(self):
        self.bus.write("polkit", "yes")
        self.bus.status_file({"pause": {"configured": True, "switch": None}})
        self.assertFalse(self.status()["features"]["pause"]["pending"])
        self.set("pause", False)
        f = self.status()["features"]["pause"]
        self.assertEqual((f["stored"], f["switch"], f["pending"]), ("off", None, True))      # the helper has not seen it yet
        self.bus.status_file({"pause": {"configured": False, "switch": "off"}})
        f = self.status()["features"]["pause"]
        self.assertEqual((f["stored"], f["pending"], f["configured"]), ("off", False, False))

    def test_a_corrupt_switches_file_is_reported_and_replaced_by_the_next_change(self):
        self.bus.status_file()
        with open("%s/%d.switches" % (self.bus.sw, UID), "w") as f:
            f.write("PAUSE=maybe\n")
        os.chmod("%s/%d.switches" % (self.bus.sw, UID), 0o644)
        s = self.status()
        self.assertIn("corrupt", s["switches_error"])
        self.assertIsNone(s["features"]["pause"]["stored"])
        self.bus.write("polkit", "yes")
        self.set("core_split", True)
        self.assertEqual(self.bus.switches_text(), "CORE_SPLIT=on\n")
        self.assertEqual(self.status()["switches_error"], "")


def wait_for(fn, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.05)
    return fn()


@unittest.skipUnless(HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class RateAndTemp(unittest.TestCase):
    def test_one_stored_change_per_second_and_no_write_for_the_stored_value(self):
        bus = PrivateBus(MIN_GAP="1")
        try:
            bus.write("polkit", "yes")
            i = bus.iface()
            i.SetFeature("pause", True)
            p = "%s/%d.switches" % (bus.sw, UID)
            m = os.stat(p).st_mtime_ns
            i.SetFeature("pause", True)                              # the stored value: succeeds, nothing written
            self.assertEqual(os.stat(p).st_mtime_ns, m)
            with self.assertRaises(dbus.DBusException) as cm:
                i.SetFeature("core_split", True)                     # a second change within a second
            self.assertTrue(error_name(cm.exception).endswith(".Error.TryAgain"))
            self.assertIn("try again", cm.exception.get_dbus_message())
            self.assertEqual(len(bus.calls()), 2)                    # the refused one never reached polkit
            time.sleep(1.1)
            i.SetFeature("core_split", True)
            self.assertEqual(bus.switches_text(), "CORE_SPLIT=on\nPAUSE=on\n")
        finally:
            bus.close()

    def test_stale_temporary_files_are_removed_at_start(self):
        bus = PrivateBus()
        try:
            for n in ("%d.switches.tmp123" % UID, "7.switches.tmp9"):
                open(os.path.join(bus.sw, n), "w").close()
            keep = ["notes.tmp", "x.switches.tmp1", "%d.switches.tmp1x" % UID]
            for n in keep:
                open(os.path.join(bus.sw, n), "w").close()
            bus.iface().GetStatus()                                  # activation: the service starts
            self.assertEqual(sorted(os.listdir(bus.sw)), sorted(keep))
        finally:
            bus.close()


@unittest.skipUnless(HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class Idle(unittest.TestCase):
    def test_exits_when_idle_and_is_activated_again(self):
        bus = PrivateBus(IDLE_EXIT="1")
        try:
            self.assertTrue(json.loads(bus.iface().GetStatus()))
            end = time.monotonic() + 8
            while bus.owned() and time.monotonic() < end:
                time.sleep(0.2)
            self.assertFalse(bus.owned())
            self.assertTrue(json.loads(bus.iface().GetStatus()))     # and the next call starts it again
        finally:
            bus.close()


@unittest.skipUnless(HAVE, "python3-dbus, python3-gi or dbus-daemon missing")
class Storage(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.sw = self.tmp.name + "/sw"
        os.mkdir(self.sw)
        os.chmod(self.sw, 0o755)
        self.mod.SWITCH_DIR, self.mod.OWNER = self.sw, os.getuid()
        self.path = "%s/%d.switches" % (self.sw, UID)

    def tearDown(self):
        self.tmp.cleanup()

    def text(self):
        with open(self.path) as f:
            return f.read()

    def test_written_in_a_fixed_order_with_the_right_mode_and_no_leftovers(self):
        self.mod.write_switch(UID, "PAUSE", True)
        self.mod.write_switch(UID, "CORE_SPLIT", False)
        self.assertEqual(self.text(), "CORE_SPLIT=off\nPAUSE=on\n")
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o644)
        self.assertEqual(os.listdir(self.sw), ["%d.switches" % UID])
        self.assertEqual(self.mod.read_switches(UID), ({"CORE_SPLIT": False, "PAUSE": True}, ""))

    def test_the_file_and_the_directory_are_fsynced_and_the_swap_is_atomic(self):
        self.mod.write_switch(UID, "PAUSE", True)
        calls, real_fsync, real_replace = [], os.fsync, os.replace
        self.mod.os.fsync = lambda fd: (calls.append(fd), real_fsync(fd))[1]
        try:
            self.mod.write_switch(UID, "PAUSE", False)
            self.assertGreaterEqual(len(calls), 2)                 # file, then directory
            def boom(a, b):
                raise OSError("disk full")
            self.mod.os.replace = boom
            with self.assertRaises(OSError):
                self.mod.write_switch(UID, "PAUSE", True)
        finally:
            self.mod.os.fsync, self.mod.os.replace = real_fsync, real_replace
        self.assertEqual(self.text(), "PAUSE=off\n")                 # the old file is whole
        self.assertEqual(os.listdir(self.sw), ["%d.switches" % UID])    # and the temporary file is gone

    def test_a_directory_others_can_write_or_that_is_not_ours_refuses_writes(self):
        os.chmod(self.sw, 0o775)
        with self.assertRaises(OSError):
            self.mod.write_switch(UID, "PAUSE", True)
        os.chmod(self.sw, 0o755)
        self.mod.OWNER = os.getuid() + 1
        with self.assertRaises(OSError):
            self.mod.write_switch(UID, "PAUSE", True)
        self.assertEqual(os.listdir(self.sw), [])

    def test_wrongly_owned_group_writable_symlinked_or_corrupt_files_are_ignored(self):
        self.mod.write_switch(UID, "PAUSE", True)
        self.mod.OWNER = os.getuid() + 1
        self.assertIn("not safe", self.mod.read_switches(UID)[1])
        self.mod.OWNER = os.getuid()
        os.chmod(self.path, 0o664)
        self.assertEqual(self.mod.read_switches(UID)[0], {})
        os.unlink(self.path)
        with open(self.tmp.name + "/real", "w") as f:
            f.write("PAUSE=on\n")
        os.symlink(self.tmp.name + "/real", self.path)
        self.assertEqual(self.mod.read_switches(UID)[0], {})
        os.unlink(self.path)
        for text in ("PAUSE=yes\n", "FOO=on\n", "PAUSE=on\nPAUSE=off\n", "PAUSE=on\n\n", "PAUSE\n", "PAUSE=on\x00\n"):
            with open(self.path, "w") as f:
                f.write(text)
            os.chmod(self.path, 0o644)
            vals, err = self.mod.read_switches(UID)
            self.assertEqual((vals, bool(err)), ({}, True), text)

    def test_a_corrupt_file_is_replaced_without_keeping_its_keys(self):
        with open(self.path, "w") as f:
            f.write("CORE_SPLIT=on\nbad\n")
        os.chmod(self.path, 0o644)
        self.mod.write_switch(UID, "PAUSE", True)
        self.assertEqual(self.text(), "PAUSE=on\n")


if __name__ == "__main__":
    unittest.main()
