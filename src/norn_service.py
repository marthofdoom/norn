"""The watcher's session-bus service io.github.marthofdoom.norn.Watch: what the window shows, as JSON, for a window that
cannot read the host itself (the Flatpak). Seven read-only methods and two narrow writes (the companion list; the cache
settings or forgetting one game), validated like the files they write. Only the same user may call it. Work runs in a
small thread pool so a slow check never holds up the next call; each thread has its own collector."""
# norn-managed-file
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import dbus
import dbus.service

import norn_data
import norn_common as gp

NAME, PATH = norn_data.NAME, norn_data.PATH


class WatchError(dbus.DBusException):
    _dbus_error_name = norn_data.ERR + "Failed"


class Invalid(WatchError):
    _dbus_error_name = norn_data.ERR + "Invalid"


class Denied(WatchError):
    _dbus_error_name = norn_data.ERR + "AccessDenied"


class Busy(WatchError):
    _dbus_error_name = norn_data.ERR + "Busy"


MAX_PENDING = 32                # calls waiting or running; more are answered "busy" at once


def log(msg):
    print(time.strftime("%H:%M:%S ") + "service: " + msg, flush=True)


class WatchService(dbus.service.Object):
    """data_factory() makes a DirectData; it is called once per worker thread."""

    def __init__(self, bus, data_factory, uid=None, workers=4):
        super().__init__(bus, PATH)
        self.bus = bus
        self.uid = os.getuid() if uid is None else uid
        self.factory = data_factory
        self.local = threading.local()
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="watch-service")
        self.pending = 0
        self.count_lock = threading.Lock()
        self.write_lock = threading.Lock()                  # one write at a time: companions and cache settings

    def data(self):
        if not hasattr(self.local, "data"):
            self.local.data = self.factory()
        return self.local.data

    def check_caller(self, sender):
        try:
            uid = int(self.bus.get_unix_user(sender))
        except (dbus.DBusException, ValueError, TypeError):
            raise Denied("cannot tell who is calling")
        if uid != self.uid:
            raise Denied("only the user this watcher runs for may call it")

    def run(self, sender, ok, err, fn, *args, encode=True):
        """Check the caller now, then do fn(data, *args) in the pool; its result goes back as a JSON string."""
        try:
            self.check_caller(sender)
        except WatchError as e:
            err(e)
            return

        with self.count_lock:
            if self.pending >= MAX_PENDING:
                err(Busy("busy: too many calls waiting, try again"))
                return
            self.pending += 1

        def job():
            try:
                res = fn(self.data(), *args)
                ok(json.dumps(res, separators=(",", ":")) if encode else res)
            except norn_data.DataError as e:
                cls = {"invalid": Invalid, "denied": Denied}.get(e.kind, WatchError)
                err(cls(e.text))
            except Exception as e:
                log("%s failed: %r" % (getattr(fn, "__name__", "call"), e))
                err(WatchError("failed: %s" % type(e).__name__))
            finally:
                with self.count_lock:
                    self.pending -= 1
        try:
            self.pool.submit(job)
        except RuntimeError:                                # shutting down
            with self.count_lock:
                self.pending -= 1
            err(WatchError("the service is stopping"))

    @dbus.service.method(NAME, in_signature="", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def GetVersion(self, sender=None, ok=None, err=None):
        self.run(sender, ok, err, lambda d: d.version(), encode=False)

    @dbus.service.method(NAME, in_signature="", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def GetGames(self, sender=None, ok=None, err=None):
        self.run(sender, ok, err, lambda d: d.games())

    @dbus.service.method(NAME, in_signature="", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def GetActiveGames(self, sender=None, ok=None, err=None):
        self.run(sender, ok, err, lambda d: d.active_games())

    @dbus.service.method(NAME, in_signature="", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def GetHealth(self, sender=None, ok=None, err=None):
        self.run(sender, ok, err, lambda d: d.health())

    @dbus.service.method(NAME, in_signature="", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def GetCache(self, sender=None, ok=None, err=None):
        self.run(sender, ok, err, lambda d: d.cache())

    @dbus.service.method(NAME, in_signature="", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def GetProcesses(self, sender=None, ok=None, err=None):
        self.run(sender, ok, err, lambda d: d.processes())

    @dbus.service.method(NAME, in_signature="s", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def FindSimilar(self, text, sender=None, ok=None, err=None):
        text = str(text)[:norn_data.MAX_TEXT]
        self.run(sender, ok, err, lambda d: d.similar(text))

    @dbus.service.method(NAME, in_signature="s", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def SetCompanions(self, payload, sender=None, ok=None, err=None):
        def job(d):
            try:
                items = norn_data.parse_payload(str(payload))
            except ValueError as e:
                raise norn_data.DataError("invalid", str(e))
            with self.write_lock:
                d.set_companions(items)
            return ""
        self.run(sender, ok, err, job, encode=False)

    @dbus.service.method(NAME, in_signature="s", out_signature="s", sender_keyword="sender", async_callbacks=("ok", "err"))
    def SetCache(self, payload, sender=None, ok=None, err=None):
        def job(d):
            try:
                cmd = norn_data.parse_payload(str(payload))
            except ValueError as e:
                raise norn_data.DataError("invalid", str(e))
            with self.write_lock:
                d.set_cache(cmd)
            return ""
        self.run(sender, ok, err, job, encode=False)


class Service:
    """Owns the name on its own private connection and runs a GLib loop in a thread. start() returns "" or one line of
    text saying why the service is not available (the watcher goes on without it)."""

    def __init__(self, data_factory=None, uid=None):
        self.factory = data_factory or (lambda: norn_data.DirectData(gp.Collector(bus_factory=lambda: dbus.SessionBus(private=True))))
        self.uid = uid
        self.loop = self.bus = self.thread = None
        self.error = None
        self.ready = threading.Event()

    def start(self, timeout=10):
        self.thread = threading.Thread(target=self.main, daemon=True, name="watch-service-loop")
        self.thread.start()
        self.ready.wait(timeout)
        return self.error or ("" if self.loop else "timed out")

    def main(self):
        try:
            import dbus.mainloop.glib
            from gi.repository import GLib
            dbus.mainloop.glib.threads_init()
            self.bus = dbus.SessionBus(mainloop=dbus.mainloop.glib.DBusGMainLoop(), private=True)
            self.bus.set_exit_on_disconnect(False)           # a bus that goes away must not take the watcher down with it
            self.name = dbus.service.BusName(NAME, self.bus, do_not_queue=True)
            self.svc = WatchService(self.bus, self.factory, self.uid)
            self.loop = GLib.MainLoop()
        except Exception as e:
            self.error = "cannot own %s: %s" % (NAME, str(e).splitlines()[0] if str(e) else type(e).__name__)
            self.ready.set()
            return
        self.ready.set()
        self.loop.run()

    def stop(self):
        if self.loop is not None:
            self.loop.quit()
        if self.thread is not None:
            self.thread.join(3)
        if self.bus is not None:
            try:
                self.svc.pool.shutdown(wait=False, cancel_futures=True)
                self.svc.remove_from_connection()           # no replies are sent on a closing connection
                self.bus.close()
            except Exception:
                pass
