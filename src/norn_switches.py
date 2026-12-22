"""Window side of the game mode switches: talks to the root service norn-control over the system bus and turns its
answer into what the checkboxes show. No Qt here, so it can be tested without a display. Never changes anything
except through SetFeature, which the root service checks and polkit authorises."""
# norn-managed-file
import json

NAME = "io.github.marthofdoom.norn.Control"
PATH = "/io/github/marthofdoom/norn/Control"
FEATURES = ("core_split", "cache_split", "pause")
TITLES = {"core_split": "Keep background work on a few CPU cores",
          "cache_split": "Hold background work to a small part of the L3 cache",
          "pause": "Pause the background jobs listed in /etc/norn.conf"}
NOT_INSTALLED = "root part not installed"
STATUS_TIMEOUT = 10         # seconds
SET_TIMEOUT = 130           # seconds; a password prompt may be open (the service gives polkit 120 s)


class ControlError(Exception):
    """kind: missing (service not installed), refused (not set up for this user), denied, busy, tryagain or failed."""

    def __init__(self, kind, text):
        super().__init__(text)
        self.kind, self.text = kind, text


def classify(name, message):
    if name in ("org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner") \
            or name.startswith("org.freedesktop.DBus.Error.Spawn") or name.endswith("ActivationFailed") or name.endswith(".NoSuchUnit"):
        return ControlError("missing", NOT_INSTALLED)
    if name in ("org.freedesktop.DBus.Error.NoServer", "org.freedesktop.DBus.Error.FileNotFound"):
        return ControlError("missing", "the system bus cannot be reached")
    if name.endswith(".Error.Refused"):
        return ControlError("refused", "Norn's root service is not enabled for your user")
    if name.endswith(".Error.NotAuthorized"):
        return ControlError("denied", "Not authorised")
    if name.endswith(".Error.TryAgain"):
        return ControlError("tryagain", "A change was just stored; try again in a second")
    if name.endswith(".Error.Busy"):
        return ControlError("busy", "Another change is waiting for authorisation")
    lines = (message or name or "").strip().splitlines()
    return ControlError("failed", lines[0][:120] if lines else "failed")


class Client:
    """Uses its own connection per call (a call may run for minutes while a password prompt is open, and calls
    come from worker threads)."""

    def __init__(self, bus_factory=None):
        self.bus_factory = bus_factory

    def call(self, method, *args, timeout=STATUS_TIMEOUT):
        import dbus
        try:
            bus = self.bus_factory() if self.bus_factory else dbus.SystemBus(private=True)
            try:
                obj = bus.get_object(NAME, PATH, introspect=False)
                return getattr(dbus.Interface(obj, NAME), method)(*args, timeout=timeout)
            finally:
                bus.close()
        except dbus.DBusException as e:
            raise classify(e.get_dbus_name() or "", e.get_dbus_message() or "")

    def status(self):
        try:
            return json.loads(str(self.call("GetStatus")))
        except ValueError:
            raise ControlError("failed", "unreadable answer from the root service")

    def set(self, feature, on):
        import dbus
        self.call("SetFeature", dbus.String(feature), dbus.Boolean(bool(on)), timeout=SET_TIMEOUT)


def view(feature, status, error=None):
    """What one checkbox shows: {"checked", "enabled", "text"}. status is the parsed GetStatus answer or None;
    error is a ControlError when the call failed."""
    if status is None:
        return {"checked": False, "enabled": False, "text": error.text if error else "waiting for the root service..."}
    f = status["features"][feature]
    if status.get("helper") != "ok":
        return {"checked": False, "enabled": False, "text": f["reason"]}
    if not f["supported"]:
        return {"checked": False, "enabled": False, "text": f["reason"]}
    if f["pending"]:
        return {"checked": f["stored"] == "on", "enabled": True,
                "text": "changing... (takes effect within a few seconds)"}
    if not f["configured"]:
        return {"checked": False, "enabled": True, "text": "off, still being undone" if f["applied"] else "off"}
    if f["applied"]:
        return {"checked": True, "enabled": True, "text": "active now"}
    if f["reason"] == "no game running":
        return {"checked": True, "enabled": True, "text": "on, applies when a game starts"}
    return {"checked": True, "enabled": True, "text": "on, but %s" % f["reason"]}
