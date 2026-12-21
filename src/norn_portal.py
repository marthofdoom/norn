"""The Background portal (org.freedesktop.portal.Background), used for "Start in the tray at login" inside a Flatpak:
the sandbox cannot write ~/.config/autostart, the portal does it for the app. Qt only; the answer comes back by signal."""
# norn-managed-file
import itertools

from PyQt6.QtCore import QMetaType, QObject, QTimer, QVariant, pyqtSignal, pyqtSlot
from PyQt6.QtDBus import QDBus, QDBusConnection, QDBusMessage

SERVICE = "org.freedesktop.portal.Desktop"
OBJECT = "/org/freedesktop/portal/desktop"
BACKGROUND = "org.freedesktop.portal.Background"
REQUEST = "org.freedesktop.portal.Request"
WAIT_S = 130            # the portal may ask the user first
_tokens = itertools.count(1)


class Background(QObject):
    """request(on, commandline, reason) asks the portal to add (on) or remove the autostart entry; done(ok, text) follows."""
    done = pyqtSignal(bool, str)

    def __init__(self, parent=None, bus=None):
        super().__init__(parent)
        self.bus = bus or QDBusConnection.sessionBus()
        self.path = None
        self.wanted = False
        self.timer = QTimer(self, singleShot=True, interval=WAIT_S * 1000)
        self.timer.timeout.connect(lambda: self.finish(False, "the portal did not answer"))

    def request(self, on, commandline, reason):
        if self.path is not None:
            return                                      # one question at a time
        if not self.bus.isConnected():
            self.done.emit(False, "no session bus")
            return
        token = "norn%d" % next(_tokens)
        sender = self.bus.baseService()[1:].replace(".", "_")
        self.wanted = bool(on)
        self.path = "/org/freedesktop/portal/desktop/request/%s/%s" % (sender, token)
        # listen before asking: the answer may arrive before the reply to the call
        self.bus.connect(SERVICE, self.path, REQUEST, "Response", self.on_response)
        msg = QDBusMessage.createMethodCall(SERVICE, OBJECT, BACKGROUND, "RequestBackground")
        # the portal wants commandline as 'as'; a plain list goes out as 'av', so the variant is converted to a string list
        argv = QVariant(list(commandline))
        argv.convert(QMetaType(QMetaType.Type.QStringList.value))
        msg.setArguments(["", {"handle_token": token, "reason": reason, "autostart": bool(on),
                               "commandline": argv, "dbus-activatable": False}])
        reply = self.bus.call(msg, QDBus.CallMode.Block, 5000)               # only starts the request; the answer is the Response signal
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            self.finish(False, reply.errorMessage() or reply.errorName())
            return
        self.timer.start()

    @pyqtSlot(QDBusMessage)
    def on_response(self, msg):
        args = msg.arguments()
        code = args[0] if args else 2
        results = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
        if code == 0 and results.get("autostart") is False and self.wanted:
            self.finish(False, "the portal refused to set up the start at login")   # answered, but without doing it
            return
        self.finish(code == 0, "" if code == 0 else
                    "you declined" if code == 1 else "the portal refused")

    def finish(self, ok, text):
        self.timer.stop()
        if self.path is not None:
            self.bus.disconnect(SERVICE, self.path, REQUEST, "Response", self.on_response)
            self.path = None
        self.done.emit(ok, text)
