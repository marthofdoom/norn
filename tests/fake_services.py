"""Stand-ins for polkit and systemd on a PRIVATE test bus (DBUS_SYSTEM_BUS_ADDRESS), used by test_control.py.
With the argument "nopolkit" only the systemd stand-in runs. Behaviour comes from files in the directory given as argv[1]:
  polkit        one of: yes, no, error, hang   (default no); "delay" holds a number of seconds before the answer
  enabled       uids with an enabled norn@UID.service, space separated
  calls.log     one line per CheckAuthorization: sender-name action flags
Never touches the real system bus."""
import os
import sys
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

D = sys.argv[1]


def rd(name, default=""):
    try:
        with open(os.path.join(D, name)) as f:
            return f.read().strip()
    except OSError:
        return default


class Authority(dbus.service.Object):
    @dbus.service.method("org.freedesktop.PolicyKit1.Authority", in_signature="(sa{sv})sa{ss}us",
                         out_signature="(bba{ss})", async_callbacks=("ok", "err"))
    def CheckAuthorization(self, subject, action, details, flags, cancel, ok=None, err=None):
        with open(os.path.join(D, "calls.log"), "a") as f:
            f.write("%s %s %d %s %s\n" % (subject[1]["name"], action, flags, subject[0], cancel))
        mode, delay = rd("polkit", "no"), float(rd("delay", "0") or 0)

        def answer():
            if mode == "error":
                err(dbus.DBusException("polkit exploded"))
            elif mode != "hang":
                ok((mode == "yes", False, dbus.Dictionary({}, signature="ss")))
            return False

        GLib.timeout_add(int(delay * 1000), answer)


    @dbus.service.method("org.freedesktop.PolicyKit1.Authority", in_signature="s", out_signature="")
    def CancelCheckAuthorization(self, cancel):
        with open(os.path.join(D, "cancels.log"), "a") as f:
            f.write(cancel + "\n")


class Manager(dbus.service.Object):
    @dbus.service.method("org.freedesktop.systemd1.Manager", in_signature="s", out_signature="s")
    def GetUnitFileState(self, unit):
        uid = unit[len("norn@"):-len(".service")]
        return "enabled" if uid in rd("enabled").split() else "disabled"


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    if "nopolkit" not in sys.argv[2:]:
        n1 = dbus.service.BusName("org.freedesktop.PolicyKit1", bus)
        Authority(bus, "/org/freedesktop/PolicyKit1/Authority")
    n2 = dbus.service.BusName("org.freedesktop.systemd1", bus)
    Manager(bus, "/org/freedesktop/systemd1")
    print("ready", flush=True)
    GLib.MainLoop().run()


main()
