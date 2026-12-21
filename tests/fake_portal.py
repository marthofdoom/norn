"""A stand-in for the Background portal on the private bus. RequestBackground records its options in the file named by
PORTAL_LOG and answers with a Response signal carrying the code in PORTAL_CODE (default 0). Prints "ready"."""
import json
import os
import sys

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib


class Request(dbus.service.Object):
    @dbus.service.signal("org.freedesktop.portal.Request", signature="ua{sv}")
    def Response(self, code, results):
        pass


class Portal(dbus.service.Object):
    @dbus.service.method("org.freedesktop.portal.Background", in_signature="sa{sv}", out_signature="o", sender_keyword="sender")
    def RequestBackground(self, parent, options, sender=None):
        # the real portal rejects wrong option types ("Expected type 'as' for option 'commandline', got 'av'"): check them all
        want = {"handle_token": dbus.String, "reason": dbus.String, "autostart": dbus.Boolean, "dbus-activatable": dbus.Boolean,
                "commandline": dbus.Array}
        for key, value in options.items():
            if key not in want or not isinstance(value, want[key]):
                raise dbus.DBusException("Expected type for option %r, got %s" % (key, type(value).__name__),
                                         name="org.freedesktop.portal.Error.InvalidArgument")
        if "commandline" in options and (options["commandline"].signature != "s"
                                        or not all(isinstance(x, dbus.String) for x in options["commandline"])):
            raise dbus.DBusException("Expected type 'as' for option 'commandline', got 'a%s'" % options["commandline"].signature,
                                     name="org.freedesktop.portal.Error.InvalidArgument")
        with open(os.environ["PORTAL_LOG"], "a") as f:
            f.write(json.dumps({"parent": str(parent), "options": json.loads(json.dumps(options, default=lambda o: bool(o)
                                if isinstance(o, dbus.Boolean) else str(o)))}) + "\n")
        path = "/org/freedesktop/portal/desktop/request/%s/%s" % (sender[1:].replace(".", "_"), options["handle_token"])
        code = int(os.environ.get("PORTAL_CODE", "0"))
        req = Request(self.bus, path)
        results = {"background": dbus.Boolean(True), "autostart": dbus.Boolean(options["autostart"])}
        if os.environ.get("PORTAL_AUTOSTART"):                  # the portal may say yes to the call but no to the autostart
            results["autostart"] = dbus.Boolean(os.environ["PORTAL_AUTOSTART"] == "1")
        GLib.timeout_add(50, lambda: (req.Response(dbus.UInt32(code), dbus.Dictionary(results, signature="sv")), False)[1])
        return dbus.ObjectPath(path)

    def __init__(self, bus):
        super().__init__(bus, "/org/freedesktop/portal/desktop")
        self.bus = bus


dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.SessionBus()
name = dbus.service.BusName("org.freedesktop.portal.Desktop", bus)
Portal(bus)
print("ready", flush=True)
GLib.MainLoop().run()
