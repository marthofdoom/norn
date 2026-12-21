#!/usr/bin/python3
"""Norn window: shows what gets gaming priority and manages the companion app list."""
# norn-managed-file
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from PyQt6.QtCore import QEvent, QEventLoop, QObject, QSize, QThread, QTimer, Qt, pyqtSignal, pyqtSlot  # noqa: E402
from PyQt6.QtGui import QAction, QIcon, QPainter, QPixmap  # noqa: E402
from PyQt6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QMenu, QSystemTrayIcon, QDialog, QDialogButtonBox, QFileDialog, QGridLayout,  # noqa: E402
                             QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QPushButton, QTabWidget, QTreeWidget,
                             QTreeWidgetItem, QVBoxLayout, QWidget)
import norn_cache  # noqa: E402
import norn_common as gp  # noqa: E402
import norn_data  # noqa: E402
import norn_health  # noqa: E402
import norn_launch_page  # noqa: E402
import norn_portal  # noqa: E402
import norn_switches  # noqa: E402
import norn_ui  # noqa: E402
from norn_version import VERSION  # noqa: E402

REFRESH_MS = 2000
TRAY_REFRESH_MS = 15000     # while hidden in the tray: only the game names for the tooltip
TRAY_CHECK_MS = 5000
LOGOUT_WAIT_S = 30          # a logout that has not ended the app after this long was cancelled
TRAY_WAIT_S = 15            # --tray: how long to wait for a tray before showing the window instead
TRY_AGAIN_MS = 1000         # a change refused as too quick is retried once after this long
CACHE_REFRESH_MS = 4000     # the Cache tab, only while it is showing
AUTOSTART_TEXT = "Start in the tray at login"
CACHE_TEXT = "Learn games and preload their files"
CACHE_NOTE = ("Norn notes which parts of a game's files get loaded during a session and reads them into memory "
              "before the next start, only with spare memory and low priority. It stays on this computer. "
              "Software cannot choose what the L3 cache holds, only how it is shared.")
CACHE_COLUMNS = ("Game", "Sessions\nlearned", "Profile\nsize", "Last preload", "Hit rate\n(upper est.)",
                 "Faults, first 3 min\nwith / without", "Data read, first 3 min\nwith / without",
                 "Storage wait")
FRAME_COLUMNS = ("Game (last session)", "Average", "1% low", "0.1% low", "Stutters", "Length", "Norn features")
FRAME_KEYS = ("name", "avg", "low1", "low01", "stutters", "length", "features")
TRAY_HINT = "Norn is still running in the tray. Use Quit in the tray menu to close it."
ACTIVE_COLUMNS = ("Name", "PID", "Source", "GameMode", "Nice", "CPU weight", "OOM adj", "RAM")
GAME_MODE_NOTE = "Which jobs, how many cores and how much cache are set in /etc/norn.conf."
HEALTH_NOTE = "Read-only: nothing here changes a setting."
HEALTH_COLUMNS = ("Item", "Status", "Found", "What to do", "Intentional")
MISSING_TEXT = ("Norn's background part is missing, so there is nothing to show here yet. This Flatpak is only the window: "
                "the part that watches games and keeps their priority comes with the Norn .deb package (then run "
                "norn-setup, as described in its README) or with install.sh from the Norn source. Once it runs, this window "
                "fills in by itself.")
FLATPAK_INTENTIONAL = "Marking rows intentional is not available in the Flatpak."
NOTE = ("Disabled or removed apps are unregistered from GameMode but stay in gaming.slice until they restart. "
        "Changes are picked up by the watcher within 3 seconds.")


class Worker(QObject):
    """Lives in its own thread; collects on request and hands the result back by signal."""
    request = pyqtSignal(int)
    ready = pyqtSignal(int, object)
    light = pyqtSignal()                        # just the names of the running games (tray tooltip)
    light_ready = pyqtSignal(object)

    def __init__(self, data):
        super().__init__()
        self.data = data
        self.request.connect(self.run)
        self.light.connect(self.run_light)

    @pyqtSlot()
    def run_light(self):
        try:
            names = list(self.data.active_games())
        except Exception:
            names = None
        self.light_ready.emit(names)

    @pyqtSlot(int)
    def run(self, generation):
        try:
            d = self.data.games()
        except norn_data.WatchMissing:
            d = {"missing": True}
        except norn_data.DataError as e:
            d = {"error": e.text}
        except Exception as e:
            d = {"error": repr(e)}
        self.ready.emit(generation, d)


class HealthWorker(QObject):
    """Collects the health rows in its own thread, on request only."""
    request = pyqtSignal()
    ready = pyqtSignal(object)

    def __init__(self, data):
        super().__init__()
        self.data = data
        self.request.connect(self.run)

    @pyqtSlot()
    def run(self):
        try:
            rows = self.data.health()
        except norn_data.WatchMissing:
            rows = [norn_health.row("missing", "Background part", norn_health.NA, "Not running", MISSING_TEXT)]
        except Exception as e:
            rows = [norn_health.row("error", "Health check", norn_health.NA, "Check failed: %r" % (e,))]
        self.ready.emit(rows)


class ControlWorker(QObject):
    """Reads the game mode status from the root service, in its own thread."""
    request = pyqtSignal()
    ready = pyqtSignal(object, object)          # status or None, ControlError or None

    def __init__(self, control):
        super().__init__()
        self.control = control
        self.request.connect(self.run)

    @pyqtSlot()
    def run(self):
        try:
            self.ready.emit(self.control.status(), None)
        except norn_switches.ControlError as e:
            self.ready.emit(None, e)
        except Exception as e:
            self.ready.emit(None, norn_switches.ControlError("failed", repr(e)[:120]))


class SetWorker(QObject):
    """Sends one switch change to the root service, in its own thread (a password prompt may be open for a while,
    and the status keeps coming meanwhile through ControlWorker)."""
    request = pyqtSignal(str, bool)
    done = pyqtSignal(str, str)                 # feature, "" when it worked, else one line of text

    def __init__(self, control):
        super().__init__()
        self.control = control
        self.request.connect(self.run)

    retry_ms = TRY_AGAIN_MS

    @pyqtSlot(str, bool)
    def run(self, feature, on):
        try:
            try:
                self.control.set(feature, on)
            except norn_switches.ControlError as e:
                if e.kind != "tryagain":
                    raise
                QThread.msleep(self.retry_ms)           # too quick after the last change: once more, still pending
                self.control.set(feature, on)
            self.done.emit(feature, "")
        except norn_switches.ControlError as e:
            self.done.emit(feature, e.text)
        except Exception as e:
            self.done.emit(feature, "Failed: %s" % repr(e)[:100])


class CacheWorker(QObject):
    """Reads the learned summaries, the settings and whether cachestat works, in its own thread, on request only."""
    request = pyqtSignal()
    ready = pyqtSignal(object)

    def __init__(self, data):
        super().__init__()
        self.data = data
        self.request.connect(self.run)

    @pyqtSlot()
    def run(self):
        try:
            d = self.data.cache()
        except norn_data.WatchMissing:
            d = {"rows": [], "avail": "", "settings": {"enabled": False, "limit_gib": None}, "missing": True}
        except Exception as e:
            d = {"rows": [], "avail": "could not read: %r" % (e,), "settings": {"enabled": False, "limit_gib": None}}
        self.ready.emit(d)


class PickerDialog(QDialog):
    def __init__(self, parent, entries, prefill="", hint=""):
        super().__init__(parent)
        self.keep = False       # "Keep typed name" was pressed
        self.setWindowTitle("Pick a running process")
        self.resize(560, 480)
        self.search = QLineEdit(placeholderText="Filter", clearButtonEnabled=True)
        self.view = QTreeWidget(rootIsDecorated=False, uniformRowHeights=True)
        self.view.setHeaderLabels(["Name", "Match"])
        for name, match in entries:
            self.view.addTopLevelItem(QTreeWidgetItem([name, match]))
        self.view.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.view.setColumnWidth(0, 220)
        self.view.header().setSectionResizeMode(1, self.view.header().ResizeMode.Stretch)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Add")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.search.textChanged.connect(self.refilter)
        self.view.itemActivated.connect(lambda *_: self.accept())
        if prefill:
            keep = buttons.addButton("Keep typed name", QDialogButtonBox.ButtonRole.ActionRole)
            keep.clicked.connect(self.keep_typed)
            self.search.setText(prefill)
        lay = QVBoxLayout(self)
        if hint:
            lay.addWidget(QLabel(hint, wordWrap=True))
        lay.addWidget(self.search)
        lay.addWidget(self.view)
        lay.addWidget(buttons)

    def keep_typed(self):
        self.keep = True
        self.accept()

    def refilter(self, q):
        q = q.lower()
        for i in range(self.view.topLevelItemCount()):
            it = self.view.topLevelItem(i)
            it.setHidden(bool(q) and q not in it.text(0).lower() and q not in it.text(1).lower())

    def chosen(self):
        it = self.view.currentItem()
        return (it.text(0), it.text(1)) if it and not it.isHidden() else None


def tray_available():
    return QSystemTrayIcon.isSystemTrayAvailable()


def load_icon(name):
    """The theme's icon, else the file next to the program or in a checkout."""
    ic = QIcon.fromTheme(name)
    if ic.isNull():
        for p in norn_ui.icon_files(name, __file__):
            if os.path.isfile(p):
                ic = QIcon(p)
                break
    return ic


def file_icon(name, sizes=norn_ui.TRAY_SIZES):
    """A QIcon made of pixmaps drawn from the program's own SVG at each size, or a null icon when no file draws. Used for the
    tray, which must not depend on the icon theme (a stale theme cache gives a blank icon)."""
    ic = QIcon()
    for p in norn_ui.tray_icon_files(name, __file__):
        for n in sizes:
            pm = render_svg(p, n)
            if pm is not None and not pm.isNull():
                ic.addPixmap(pm)
        if not ic.isNull():
            break
    return ic


def render_svg(path, n):
    try:
        from PyQt6.QtSvg import QSvgRenderer
    except ImportError:
        pm = QIcon(path).pixmap(QSize(n, n))                       # Qt's SVG icon plugin
        return pm if not pm.isNull() else None
    r = QSvgRenderer(path)
    if not r.isValid():
        return None
    pm = QPixmap(n, n)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    r.render(painter)
    painter.end()
    return pm


class SingleInstance(QObject):
    """One window per user: a second start asks the first to show itself. The socket lives in a 0700 directory of
    the runtime directory and is user-only; a stale socket (nobody answers) is replaced."""
    raised = pyqtSignal()

    def __init__(self, path=None):
        super().__init__()
        self.path = path or norn_ui.socket_path()
        self.server = None

    def other_running(self, raise_it=True):
        sock = QLocalSocket()
        sock.connectToServer(self.path)
        if not sock.waitForConnected(500):
            return False
        sock.write(b"raise\n" if raise_it else b"hello\n")
        sock.waitForBytesWritten(500)
        sock.disconnectFromServer()
        return True

    def listen(self):
        QLocalServer.removeServer(self.path)              # nobody answered: a leftover socket
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self.on_connection)
        return self.server.listen(self.path)

    def close(self):
        """Quitting: stop answering, and remove the socket so nothing can ask a window that is going away."""
        if self.server is not None:
            self.server.close()
            QLocalServer.removeServer(self.path)
            self.server = None

    def on_connection(self):
        sock = self.server.nextPendingConnection()
        if sock is None:
            return
        sock.waitForReadyRead(200)
        if bytes(sock.readAll()).startswith(b"raise"):
            self.raised.emit()
        sock.disconnectFromServer()
        sock.deleteLater()


class Win(QMainWindow):
    def __init__(self, collector=None, health=None, control=None, tray=None, data=None, flatpak=None):
        super().__init__()
        self.flatpak = norn_ui.in_flatpak() if flatpak is None else flatpak
        self.data = data or (norn_data.WatchData() if self.flatpak else norn_data.DirectData(collector, health))
        self.missing = False                    # the watcher's service did not answer
        self.tray_probe = tray_available
        self.tray = None
        self.single = None                      # the SingleInstance, set by main
        self.quitting = False
        self.ui = norn_ui.load_ui()
        self.setWindowTitle(gp.APP_NAME)
        self.resize(980, 700)
        self.comps, self.cstat = self.data.initial_companions()
        self.busy = False
        self.generation = 0     # bumped on every config change; results collected before it are dropped
        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_MS)
        self.timer.timeout.connect(self.refresh)

        self.thread = QThread(self)
        self.worker = Worker(self.data)
        self.worker.moveToThread(self.thread)
        self.worker.ready.connect(self.apply)
        self.worker.light_ready.connect(self.apply_light)
        self.thread.start()
        self.light_busy = False
        self.hthread = QThread(self)
        self.hworker = HealthWorker(self.data)
        self.hworker.moveToThread(self.hthread)
        self.hworker.ready.connect(self.apply_health)
        self.hthread.start()
        self.health_started = False
        self.health_busy = False
        self.health_rows = []
        control = control or norn_switches.Client()
        self.cthread = QThread(self)
        self.cworker = ControlWorker(control)
        self.cworker.moveToThread(self.cthread)
        self.cworker.ready.connect(self.apply_control)
        self.cthread.start()
        self.sthread = QThread(self)
        self.sworker = SetWorker(control)
        self.sworker.moveToThread(self.sthread)
        self.sworker.done.connect(self.set_done)
        self.sthread.start()
        self.control_busy = self.control_again = False
        self.control_epoch = self.change_epoch = 0
        self.gm_settle = {}                      # feature -> change epoch whose status read it still waits for
        self.gm_status, self.gm_error = None, None
        self.gm_pending = set()                  # features with a change waiting for the root service
        self.gm_view = {f: norn_switches.view(f, None) for f in norn_switches.FEATURES}

        tabs = QTabWidget()
        self.setCentralWidget(tabs)
        central = QWidget()
        tabs.addTab(central, "Games")
        tabs.addTab(self.build_health(), "Health")
        self.tabs = tabs
        tabs.addTab(self.build_cache(), "Cache")
        self.launch_page = norn_launch_page.LaunchPage(flatpak=self.flatpak)
        tabs.addTab(self.launch_page, "Launch")
        tabs.currentChanged.connect(lambda *_: self.cache_tab_changed())
        tabs.currentChanged.connect(lambda *_: self.launch_tab_changed())
        box = QVBoxLayout(central)
        box.addWidget(self.build_game_mode())
        self.status = QLabel(wordWrap=True, textInteractionFlags=Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(self.status)

        box.addWidget(self.heading("Active now"))
        self.active = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, uniformRowHeights=True)
        self.active.setHeaderLabels(ACTIVE_COLUMNS)
        self.active.header().setStretchLastSection(False)
        box.addWidget(self.active, 1)

        box.addWidget(self.heading("Companion apps"))
        self.list = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, uniformRowHeights=True)
        self.list.setHeaderLabels(["Name (tick to enable)", "Match", "State"])
        self.list.header().setSectionResizeMode(1, self.list.header().ResizeMode.Stretch)
        self.list.itemChanged.connect(self.on_item_changed)
        box.addWidget(self.list, 1)

        bar = QHBoxLayout()
        b1 = QPushButton("Pick running process...")
        b1.clicked.connect(self.on_pick)
        b2 = QPushButton("Choose executable...")
        b2.clicked.connect(self.on_file)
        self.entry = QLineEdit(placeholderText="or type a name, e.g. SimHub")
        self.entry.returnPressed.connect(self.on_typed)
        b3 = QPushButton("Add")
        b3.clicked.connect(self.on_typed)
        self.remove_btn = QPushButton("Remove selected")
        self.remove_btn.clicked.connect(self.on_remove)
        for w in (b1, b2):
            bar.addWidget(w)
        bar.addWidget(self.entry, 1)
        bar.addWidget(b3)
        bar.addWidget(self.remove_btn)
        box.addLayout(bar)
        self.note = QLabel(wordWrap=True)
        box.addWidget(self.note)
        self.autostart_cb = QCheckBox(AUTOSTART_TEXT)
        self.autostart_cb.clicked.connect(self.on_autostart)
        box.addWidget(self.autostart_cb)
        self.set_note()
        self.rebuild_comps()
        self.render_autostart()

        self.setWindowIcon(load_icon(norn_ui.DESKTOP_ID))
        self.tip_names = None
        self.tip_timer = QTimer(self)
        self.tip_timer.setInterval(TRAY_REFRESH_MS)
        self.tip_timer.timeout.connect(self.refresh_light)
        self.tray_timer = QTimer(self)
        self.tray_timer.setInterval(TRAY_CHECK_MS)
        self.tray_timer.timeout.connect(self.check_tray)
        self.logout_timer = QTimer(self)
        self.logout_timer.setSingleShot(True)
        self.logout_timer.setInterval(LOGOUT_WAIT_S * 1000)
        self.logout_timer.timeout.connect(self.cancel_quit)
        self.was_visible = False
        self.sync_comp_controls()               # a Flatpak window waits for the host's list before it allows an edit
        self.tray_timer.start()                 # always: the tray may appear after Norn starts (login race)
        if self.tray_probe() if tray is None else tray:
            self.build_tray()
        QApplication.setQuitOnLastWindowClosed(self.tray is None)

    # ---- cache tab: read only while it is showing -------------------------------------------
    def build_cache(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.cworker2 = CacheWorker(self.data)
        self.cthread2 = QThread(self)
        self.cworker2.moveToThread(self.cthread2)
        self.cworker2.ready.connect(self.apply_cache)
        self.cthread2.start()
        self.cache_busy = False
        self.cache_data = None
        self.cache_note = ""                    # the last forget or save message, kept across refreshes
        self.cache_timer = QTimer(self)
        self.cache_timer.setInterval(CACHE_REFRESH_MS)
        self.cache_timer.timeout.connect(self.refresh_cache)
        self.cache_cb = QCheckBox(CACHE_TEXT)
        self.cache_cb.clicked.connect(self.on_cache_setting)
        lay.addWidget(self.cache_cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("Preload at most:"))
        self.cache_mode = QComboBox()
        self.cache_mode.addItems(["Automatic (spare memory minus a reserve)", "A fixed amount"])
        self.cache_mode.activated.connect(self.on_cache_setting)
        self.cache_limit = QDoubleSpinBox(minimum=1, maximum=1024, decimals=1, value=8, suffix=" GiB")
        self.cache_limit.editingFinished.connect(self.on_cache_setting)
        row.addWidget(self.cache_mode)
        row.addWidget(self.cache_limit)
        row.addStretch(1)
        lay.addLayout(row)
        self.cache_msg = QLabel(wordWrap=True)
        lay.addWidget(self.cache_msg)
        lay.addWidget(QLabel(CACHE_NOTE, wordWrap=True))
        lay.addWidget(self.heading("Games learned"))
        self.cache_view = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, uniformRowHeights=True)
        self.cache_view.setHeaderLabels(CACHE_COLUMNS)
        self.cache_view.header().setStretchLastSection(False)
        self.cache_view.itemSelectionChanged.connect(self.render_cache_detail)
        lay.addWidget(self.cache_view, 1)
        self.cache_detail = QLabel(wordWrap=True, textInteractionFlags=Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.cache_detail)
        bar = QHBoxLayout()
        self.forget_btn = QPushButton("Forget what was learned")
        self.forget_btn.setEnabled(False)
        self.forget_btn.clicked.connect(self.on_forget)
        bar.addWidget(self.forget_btn)
        bar.addStretch(1)
        lay.addLayout(bar)
        self.frame_title = self.heading("Frame times")          # shown only once something was recorded
        self.frame_view = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, uniformRowHeights=True)
        self.frame_view.setHeaderLabels(FRAME_COLUMNS)
        for x in (self.frame_title, self.frame_view):
            lay.addWidget(x)
            x.setVisible(False)
        lay.addWidget(self.heading("L3 cache shares now"))
        self.l3_label = QLabel(wordWrap=True, textInteractionFlags=Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.l3_label)
        self.render_l3()
        return w

    def launch_tab_changed(self):
        """Steam's files are read only when the Launch page is opened."""
        if self.tabs.currentWidget() is self.launch_page:
            self.launch_page.reload()

    def cache_showing(self):
        return self.isVisible() and self.tabs.currentWidget() is self.tabs.widget(2)

    def cache_tab_changed(self):
        if self.cache_showing():
            self.refresh_cache()
            self.cache_timer.start()
        else:
            self.cache_timer.stop()

    def refresh_cache(self):
        if not self.cache_busy:
            self.cache_busy = True
            self.cworker2.request.emit()

    @pyqtSlot(object)
    def apply_cache(self, d):
        self.cache_busy = False
        self.cache_data = d
        st = d["settings"]
        gone = bool(d.get("missing"))
        for w in (self.cache_cb, self.cache_mode, self.cache_limit):
            w.setEnabled(not gone)
        self.cache_cb.setChecked(st["enabled"])
        fixed = st["limit_gib"] is not None
        self.cache_mode.setCurrentIndex(1 if fixed else 0)
        self.cache_limit.setEnabled(fixed and not gone)
        if fixed and not self.cache_limit.hasFocus():
            self.cache_limit.setValue(st["limit_gib"])
        self.cache_msg.setText(MISSING_TEXT if gone else
                               "Switched off here: %s." % d["avail"] if d["avail"] else self.cache_note)
        keep = self.cache_view.currentItem().data(0, Qt.ItemDataRole.UserRole) if self.cache_view.currentItem() else None
        self.cache_view.setUpdatesEnabled(False)
        self.cache_view.clear()
        self.cache_rows = {}
        for s in d["rows"]:
            r = norn_cache.format_row(s)
            self.cache_rows[r["key"]] = r
            it = QTreeWidgetItem([r["name"], r["sessions"], r["profile"], r["last"], r["hit"], r["faults"], r["read"], r["storage"]])
            it.setData(0, Qt.ItemDataRole.UserRole, r["key"])
            for col in (1, 2):
                it.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.cache_view.addTopLevelItem(it)
            if r["key"] == keep:
                self.cache_view.setCurrentItem(it)
        hdr = self.cache_view.header()
        for col in range(1, len(CACHE_COLUMNS)):
            hdr.setSectionResizeMode(col, hdr.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(0, hdr.ResizeMode.Stretch)
        hdr.setMinimumSectionSize(60)
        self.cache_view.setUpdatesEnabled(True)
        self.render_cache_detail()
        self.render_frames(d.get("frames") or [])

    def render_frames(self, rows):
        self.frame_view.clear()
        for r in rows:
            it = QTreeWidgetItem([r[k] for k in FRAME_KEYS])
            for col in range(len(FRAME_KEYS)):
                it.setToolTip(col, r["note"])
            self.frame_view.addTopLevelItem(it)
        for col in range(len(FRAME_KEYS)):
            self.frame_view.resizeColumnToContents(col)
        self.frame_title.setVisible(bool(rows))
        self.frame_view.setVisible(bool(rows))

    def render_cache_detail(self):
        it = self.cache_view.currentItem()
        r = getattr(self, "cache_rows", {}).get(it.data(0, Qt.ItemDataRole.UserRole)) if it else None
        self.forget_btn.setEnabled(r is not None)
        if r:
            self.cache_detail.setText(r["detail"])
        elif self.cache_view.topLevelItemCount() == 0:
            self.cache_detail.setText("Nothing learned yet. A game is learned from its first run onwards (%s)." % norn_cache.NOT_YET)
        else:
            self.cache_detail.setText("Select a game to see how long it waited on storage.")

    def render_l3(self):
        self.l3_label.setText(norn_cache.l3_text(self.gm_status) if self.gm_status or self.gm_error else
                              "Asking the root service...")

    def on_cache_setting(self, *_):
        fixed = self.cache_mode.currentIndex() == 1
        self.cache_limit.setEnabled(fixed)
        try:
            self.data.set_cache({"settings": {"enabled": self.cache_cb.isChecked(),
                                              "limit_gib": round(self.cache_limit.value(), 1) if fixed else None}})
            self.cache_note = ""
        except norn_data.DataError as e:
            self.cache_note = MISSING_TEXT if e.kind == "missing" else "Could not save: %s" % e.text
        self.cache_msg.setText(self.cache_note)

    def on_forget(self):
        it = self.cache_view.currentItem()
        if it is None:
            return
        key = it.data(0, Qt.ItemDataRole.UserRole)
        name = it.text(0)
        try:
            self.data.set_cache({"forget": key})
        except norn_data.DataError as e:
            self.cache_note = MISSING_TEXT if e.kind == "missing" else "Could not forget: %s" % e.text
            self.cache_msg.setText(self.cache_note)
            return
        self.cache_note = "Forgot what was learned for %s." % name
        self.cache_msg.setText(self.cache_note)
        self.refresh_cache()

    def build_game_mode(self):
        grp = QGroupBox("Game mode")
        lay = QVBoxLayout(grp)
        grid = QGridLayout()
        self.gm_boxes, self.gm_labels = {}, {}
        for row, f in enumerate(norn_switches.FEATURES):
            cb = QCheckBox(norn_switches.TITLES[f])
            cb.clicked.connect(lambda checked, feature=f: self.on_gm_clicked(feature, checked))
            lbl = QLabel(wordWrap=True)
            self.gm_boxes[f], self.gm_labels[f] = cb, lbl
            grid.addWidget(cb, row, 0)
            grid.addWidget(lbl, row, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        self.gm_msg = QLabel(wordWrap=True)
        lay.addWidget(self.gm_msg)
        lay.addWidget(QLabel(GAME_MODE_NOTE, wordWrap=True))
        self.render_game_mode()
        return grp

    # ---- game mode switches: read every refresh, changed only through the root service -------
    def refresh_control(self, force=False):
        """One status read at a time. force: a read that started before the last change does not count, so ask again
        as soon as the running one is back."""
        if self.control_busy:
            if force:
                self.control_again = True
            return
        self.control_busy = True
        self.control_epoch = self.change_epoch
        self.cworker.request.emit()

    @pyqtSlot(object, object)
    def apply_control(self, status, error):
        self.control_busy = False
        self.gm_status, self.gm_error = status, error
        for f, epoch in list(self.gm_settle.items()):
            if epoch <= self.control_epoch:       # this read started after the change: the box may move now
                del self.gm_settle[f]
                self.gm_pending.discard(f)
        self.render_game_mode()
        if self.cache_showing():
            self.render_l3()
        if self.control_again:
            self.control_again = False
            self.refresh_control()

    def render_game_mode(self):
        for f in norn_switches.FEATURES:
            if f in self.gm_pending:
                continue                          # keeps showing the real value, disabled, until the answer
            v = norn_switches.view(f, self.gm_status, self.gm_error)
            self.gm_view[f] = v
            self.gm_boxes[f].setChecked(v["checked"])
            self.gm_boxes[f].setEnabled(v["enabled"])
            self.gm_labels[f].setText(v["text"])
        self.sync_tray_actions()

    def on_gm_clicked(self, feature, checked):
        """Never optimistic: the box goes back to the real value at once and moves only when the service says so."""
        cb = self.gm_boxes[feature]
        cb.setChecked(self.gm_view[feature]["checked"])
        cb.setEnabled(False)
        self.gm_pending.add(feature)
        self.gm_msg.setText("")
        self.gm_labels[feature].setText("waiting for the root service...")
        self.sync_tray_actions()
        self.sworker.request.emit(feature, checked)

    @pyqtSlot(str, str)
    def set_done(self, feature, problem):
        self.gm_msg.setText(problem)
        if problem:
            self.gm_pending.discard(feature)      # nothing changed: back to the real value now
        else:
            self.change_epoch += 1                # stays pending until a status read that started after this
            self.gm_settle[feature] = self.change_epoch
        self.render_game_mode()
        self.refresh_control(force=True)

    # ---- tray ----------------------------------------------------------------------------
    def tray_active(self):
        return self.tray is not None and bool(self.tray_probe())

    def tray_icon(self):
        light = QApplication.palette().windowText().color().lightness()
        name = norn_ui.tray_icon_name(light)
        ic = file_icon(name)
        return ic if not ic.isNull() else load_icon(name)

    def build_tray(self):
        self.tray = QSystemTrayIcon(self.tray_icon(), self)
        self.tray.setToolTip("Norn: no game running")
        menu = QMenu(self)
        self.tray_menu = menu
        menu.addAction("Open").triggered.connect(lambda *_: self.present())
        menu.addSeparator()
        self.tray_acts = {}
        for f in norn_switches.FEATURES:
            act = QAction(norn_switches.TITLES[f], menu, checkable=True)
            act.triggered.connect(lambda checked, feature=f: self.on_gm_clicked(feature, checked))
            menu.addAction(act)
            self.tray_acts[f] = act
        menu.addSeparator()
        self.tray_autostart = QAction(AUTOSTART_TEXT, menu, checkable=True)
        self.tray_autostart.triggered.connect(self.on_autostart)
        menu.addAction(self.tray_autostart)
        menu.addAction("Quit").triggered.connect(lambda *_: self.quit_all())
        menu.aboutToShow.connect(self.on_menu_show)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()
        self.tray_timer.start()
        self.sync_tray_actions()
        self.render_autostart()

    def sync_tray_actions(self):
        """The menu shows the same state, pending and disabled logic as the checkboxes."""
        if self.tray is None:
            return
        for f, act in self.tray_acts.items():
            v, title = self.gm_view[f], norn_switches.TITLES[f]
            waiting = f in self.gm_pending
            act.setChecked(v["checked"])
            act.setEnabled(v["enabled"] and not waiting)
            act.setText(title + (" (waiting...)" if waiting else "" if v["enabled"] else " (%s)" % v["text"]))

    def on_menu_show(self):
        self.refresh_control(force=True)              # the only time the service is asked while hidden

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.present()

    def present(self):
        if self.quitting:
            return                                  # on its way out: no new window
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def start_hidden(self):
        self.hide()
        self.tip_timer.start()
        self.refresh_light()

    def begin_quit(self):
        """Once quitting: the tray icon goes, the single-instance socket is closed and show requests are ignored."""
        self.quitting = True
        if self.tray is not None:
            self.tray.hide()
        if self.single is not None:
            self.single.close()

    def begin_logout(self):
        """The session is ending: quit as usual, but if the app is still here LOGOUT_WAIT_S later the logout was cancelled."""
        self.was_visible = self.isVisible()
        self.begin_quit()
        self.logout_timer.start()

    def cancel_quit(self):
        """A cancelled logout: the tray icon, the single-instance socket and the show requests come back, and so do the
        timers of what was on screen."""
        self.logout_timer.stop()
        if not self.quitting:
            return
        self.quitting = False
        if self.tray is not None and self.tray_probe():
            self.tray.show()
        if self.single is not None and self.single.server is None:
            self.single.listen()
        self.tray_timer.start()
        if self.was_visible:
            self.present()
            self.timer.start()

    def quit_all(self):
        self.begin_quit()
        self.close()

    def check_tray(self):
        """The tray may appear after Norn started: build it then. The tray went away while the window is hidden: show
        the window again, nothing else would be left."""
        if self.quitting:
            return
        ok = bool(self.tray_probe())
        if self.tray is None:
            if ok:
                self.build_tray()
                QApplication.setQuitOnLastWindowClosed(False)
            return
        if not ok and not self.isVisible():
            self.present()
        elif ok and not self.tray.isVisible():
            self.tray.show()

    def refresh_light(self):
        if not self.light_busy:
            self.light_busy = True
            self.worker.light.emit()

    @pyqtSlot(object)
    def apply_light(self, names):
        self.light_busy = False
        if names is not None:
            self.set_tip(names)

    def set_tip(self, names):
        self.tip_names = names
        if self.tray is not None:
            self.tray.setToolTip("Norn: " + (", ".join(names) if names else "no game running"))

    def changeEvent(self, ev):
        super().changeEvent(ev)
        if ev.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange) and self.tray is not None:
            self.tray.setIcon(self.tray_icon())

    # ---- "Start in the tray at login" ---------------------------------------------------
    def render_autostart(self):
        state = norn_ui.autostart_state(self.ui if self.flatpak else None)
        for w in (self.autostart_cb, getattr(self, "tray_autostart", None)):
            if w is not None:
                w.setChecked(state == "on")
                w.setEnabled(state != "foreign")
                w.setToolTip("%s exists and is not Norn's; left alone" % norn_ui.autostart_path()
                             if state == "foreign" else "")

    def on_autostart(self, checked):
        if self.flatpak:
            self.autostart_portal(checked)
            return
        err = norn_ui.set_autostart(checked, os.path.abspath(__file__))
        self.render_autostart()
        if err:
            self.set_note(err)

    def autostart_portal(self, checked):
        """In a Flatpak the Background portal keeps the autostart entry; the answer says whether it was done."""
        if getattr(self, "portal", None) is None:
            self.portal = norn_portal.Background(self)
            self.portal.done.connect(self.portal_done)
        for w in (self.autostart_cb, getattr(self, "tray_autostart", None)):
            if w is not None:
                w.setEnabled(False)
        self.portal_want = checked
        self.portal.request(checked, [norn_ui.FLATPAK_COMMAND, "--tray"], "Start Norn in the tray at login")

    @pyqtSlot(bool, str)
    def portal_done(self, ok, text):
        if ok:
            self.ui["autostart"] = bool(self.portal_want)
            try:
                norn_ui.save_ui(self.ui)
            except OSError:
                pass
        self.render_autostart()
        self.set_note("" if ok else "Could not change the autostart entry: %s" % text)

    def build_health(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        bar = QHBoxLayout()
        self.health_btn = QPushButton("Check again")
        self.health_btn.clicked.connect(self.refresh_health)
        self.health_label = QLabel(HEALTH_NOTE)
        bar.addWidget(self.health_btn)
        bar.addWidget(self.health_label, 1)
        lay.addLayout(bar)
        self.health = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, uniformRowHeights=False)
        self.health.setHeaderLabels(HEALTH_COLUMNS)
        self.health.setWordWrap(True)
        self.health.header().setStretchLastSection(False)
        self.health.itemChanged.connect(self.on_health_item_changed)
        lay.addWidget(self.health, 1)
        return w

    # ---- health tab: collected on demand and once at start, never on the 2 s timer ------------
    def refresh_health(self):
        if not self.health_busy:
            self.health_busy = True
            self.health_btn.setEnabled(False)
            self.health_label.setText("Checking...")
            self.hworker.request.emit()

    @pyqtSlot(object)
    def apply_health(self, rows):
        self.health_busy = False
        self.health_btn.setEnabled(True)
        self.health_label.setText(HEALTH_NOTE + (" " + FLATPAK_INTENTIONAL if self.flatpak else ""))
        self.health_rows = rows
        self.health.blockSignals(True)
        self.health.clear()
        for r in rows:
            it = QTreeWidgetItem([r["item"], r["status"], r["found"], r["todo"], ""])
            it.setData(0, Qt.ItemDataRole.UserRole, r["id"])
            if r["status"] in (norn_health.ATTENTION, norn_health.INTENTIONAL) and not self.flatpak:
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(4, Qt.CheckState.Checked if r.get("marked") else Qt.CheckState.Unchecked)
            self.health.addTopLevelItem(it)
            for col in (2, 3):
                it.setToolTip(col, it.text(col))
        hdr = self.health.header()
        for col, mode in enumerate((hdr.ResizeMode.ResizeToContents, hdr.ResizeMode.ResizeToContents,
                                    hdr.ResizeMode.Stretch, hdr.ResizeMode.Stretch, hdr.ResizeMode.ResizeToContents)):
            hdr.setSectionResizeMode(col, mode)
        self.health.blockSignals(False)

    def on_health_item_changed(self, it, col):
        if col != 4:
            return
        ids = norn_health.load_intentional()
        rid = it.data(0, Qt.ItemDataRole.UserRole)
        marked = it.checkState(4) == Qt.CheckState.Checked
        ids.add(rid) if marked else ids.discard(rid)
        try:
            norn_health.save_intentional(ids)
        except OSError as e:
            self.health_label.setText("Could not save: %s" % e)
            return
        self.health.blockSignals(True)
        it.setText(1, norn_health.INTENTIONAL if marked else norn_health.ATTENTION)
        self.health.blockSignals(False)

    @staticmethod
    def heading(t):
        lbl = QLabel(t)
        f = lbl.font()
        f.setBold(True)
        lbl.setFont(f)
        return lbl

    # ---- refresh: only while visible; collection runs off the UI thread -------------------
    def showEvent(self, ev):
        super().showEvent(ev)
        if not self.health_started:
            self.health_started = True
            self.refresh_health()
        self.tip_timer.stop()
        if not self.timer.isActive():
            self.refresh()
            self.timer.start()
        self.render_autostart()
        self.cache_tab_changed()

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self.timer.stop()
        self.cache_timer.stop()
        if self.tray_active() and not self.quitting:
            self.tip_timer.start()
            self.refresh_light()

    def closeEvent(self, ev):
        """With a tray, closing only hides (Quit in the tray menu ends the app). Otherwise: never destroy a thread
        while it still runs (that aborts): wait briefly, and if a collection is still in flight, hide and finish
        closing when it ends."""
        if self.tray_active() and not self.quitting:
            ev.ignore()
            self.hide()
            if not self.ui.get("tray_hint_shown"):
                self.tray.showMessage("Norn", TRAY_HINT, self.windowIcon(), 8000)
                self.ui["tray_hint_shown"] = True
                try:
                    norn_ui.save_ui(self.ui)
                except OSError:
                    pass
            return
        self.timer.stop()
        self.cache_timer.stop()
        self.tip_timer.stop()
        self.tray_timer.stop()
        if not self.stop_threads(1500):
            ev.ignore()
            self.hide()
            for t in self.all_threads():
                if not t.isFinished():
                    t.finished.connect(self.maybe_finish_close)
            return
        super().closeEvent(ev)
        if self.quitting:
            self.quit_app()

    def all_threads(self):
        return (self.thread, self.hthread, self.cthread, self.sthread, self.cthread2, self.launch_page.thread)

    def stop_threads(self, wait_ms):
        """Stop taking results and end the worker threads. True if they all ended within wait_ms each."""
        for sig, slot in ((self.worker.ready, self.apply), (self.worker.light_ready, self.apply_light),
                          (self.hworker.ready, self.apply_health), (self.cworker.ready, self.apply_control),
                          (self.sworker.done, self.set_done), (self.cworker2.ready, self.apply_cache),
                          (self.launch_page.jobs.done, self.launch_page.job_done)):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        for t in self.all_threads():
            t.quit()
        return all(t.wait(wait_ms) for t in self.all_threads())

    def maybe_finish_close(self):
        if all(t.isFinished() for t in self.all_threads()):
            self.finish_close()

    def finish_close(self):
        self.close()
        self.quit_app()

    def quit_app(self):
        QApplication.quit()

    def refresh(self):
        self.refresh_control()
        if not self.busy:
            self.busy = True
            self.worker.request.emit(self.generation)

    @pyqtSlot(int, object)
    def apply(self, generation, d):
        self.busy = False
        if generation != self.generation:
            return          # collected before the last save; the next refresh will be current
        self.set_missing("missing" in d)
        if "missing" in d:
            self.status.setText(MISSING_TEXT)
            return
        if "error" in d:
            self.status.setText("Could not read status: " + d["error"])
            return
        self.set_tip(sorted({r[0] for r in d["rows"] if r[2] == "Game"}))
        na = gp.NA
        yn = lambda v: na if v is None else ("running" if v else "not running")
        gm = d["gm"]
        gmtxt = na if gm is None else ("active (%d registered)" % d["gm_clients"] if gm else "inactive")
        prot = d["protect"]
        prot = na if prot is None else ("in force" if prot else "not in force")
        self.status.setText(
            "GameMode: %s    CPU governor: %s\n%s: %s    %s: %s\n"
            "gaming.slice RAM: %s    VRAM: %s    Memory protection: %s" % (
                gmtxt, d["governor"] or na, gp.ROOT_UNIT, yn(d["svc_root"]), gp.WATCH_UNIT, yn(d["svc_user"]),
                gp.fmt(d["slice_ram"]), gp.fmt(d["slice_vram"]), prot))
        cur = self.active.currentItem()
        keep = cur.text(1) if cur else None
        self.active.setUpdatesEnabled(False)
        self.active.clear()
        for r in d["rows"]:
            it = QTreeWidgetItem([str(x) for x in r[:7]] + [gp.fmt(r[7])])
            for col in (1, 4, 5, 6, 7):
                it.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.active.addTopLevelItem(it)
            if keep == it.text(1):
                self.active.setCurrentItem(it)
        for i in range(1, len(ACTIVE_COLUMNS)):
            self.active.resizeColumnToContents(i)
        self.active.header().setSectionResizeMode(0, self.active.header().ResizeMode.Stretch)
        self.active.setUpdatesEnabled(True)
        first = self.cstat == "pending"
        if d["cstat"] == "corrupt":
            self.set_note("The companion list file is unreadable; it will be kept as .bad when you change the list.")
        if first or (d["cstat"] == "ok" and d["comps"] != self.comps):
            self.comps = d["comps"]                          # the host's list, whatever it says ("missing": none yet)
            self.rebuild_comps()
        self.cstat = d["cstat"]                              # every good answer counts, so a new user can add the first one
        if first:
            self.sync_comp_controls()
            if d["cstat"] != "corrupt":
                self.set_note()
        self.show_running(d["running"], d.get("similar"))

    # ---- companion list -----------------------------------------------------------------
    def set_missing(self, gone):
        """No watcher service to talk to (Flatpak without the background part): the list cannot be edited."""
        if gone == self.missing:
            return
        self.missing = gone
        self.sync_comp_controls()

    def comp_locked(self):
        """The list cannot be edited: no watcher, or (Flatpak) the host's list has not arrived yet, in which case saving
        would overwrite it with an empty one."""
        return self.missing or self.cstat == "pending"

    def sync_comp_controls(self):
        locked = self.comp_locked()
        for w in (self.list, self.entry, self.remove_btn):
            w.setEnabled(not locked)
        for b in self.findChildren(QPushButton):
            if b.text() in ("Pick running process...", "Choose executable...", "Add"):
                b.setEnabled(not locked)
        if not locked:
            self.remove_btn.setEnabled(bool(self.comps))
        elif not self.missing:
            self.set_note("Waiting for the companion list from the background part; editing is off until it arrives.")

    def set_note(self, extra=""):
        self.note.setText((extra + "\n" if extra else "") + NOTE)

    def show_running(self, running, similar=None):
        similar = similar or {}
        self.list.blockSignals(True)
        for i, c in enumerate(self.comps):
            it = self.list.topLevelItem(i)
            if it is not None:
                m = c["match"]
                sim = similar.get(m)
                it.setText(2, "running" if m in running else
                           ("not running (similar: %s)" % ", ".join(sim[:2]) if sim else "not running"))
        self.list.blockSignals(False)

    def rebuild_comps(self):
        self.list.blockSignals(True)
        self.list.clear()
        for c in self.comps:
            it = QTreeWidgetItem([c["name"], c["match"], ""])
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(0, Qt.CheckState.Checked if c["enabled"] else Qt.CheckState.Unchecked)
            self.list.addTopLevelItem(it)
        self.list.setColumnWidth(0, 220)
        self.list.blockSignals(False)
        self.remove_btn.setEnabled(bool(self.comps))

    def persist(self):
        if self.cstat == "pending" and not self.missing:
            self.set_note("The companion list has not arrived yet; nothing was saved.")
            return
        self.generation += 1
        try:
            self.data.set_companions(self.comps)
            self.cstat = "ok"
            self.set_note()
        except norn_data.DataError as e:
            self.set_note(MISSING_TEXT if e.kind == "missing" else "Could not save: %s" % e.text)

    def on_item_changed(self, it, col):
        if col == 0:
            self.comps[self.list.indexOfTopLevelItem(it)]["enabled"] = it.checkState(0) == Qt.CheckState.Checked
            self.persist()

    def on_remove(self):
        it = self.list.currentItem()
        if it is None:
            self.set_note("Select an app in the list first.")
            return
        del self.comps[self.list.indexOfTopLevelItem(it)]
        self.persist()
        self.rebuild_comps()

    def add_companion(self, name, match):
        name, match = name.strip(), match.strip()
        if not match:
            return
        if self.cstat == "pending" and not self.missing:
            self.set_note("The companion list has not arrived yet; try again in a moment.")
            return
        if gp.is_interpreter(match):
            self.set_note("%s only names a program that runs other programs, so it would match every app that uses "
                          "it. Pick the app's own file or script instead." % match)
            return
        if any(x["match"] == match for x in self.comps):
            self.set_note("%s is already in the list." % match)
            return
        self.comps.append({"name": name or match, "match": match, "enabled": True})
        self.persist()
        self.rebuild_comps()

    def on_typed(self, *_):
        t = self.entry.text().strip()
        if not t:
            return
        if "/" not in t and not gp.is_interpreter(t):
            try:
                hint = self.data.similar(t)
                entries = self.data.processes() if not hint["exact"] and hint["similar"] else []
            except norn_data.DataError:
                hint, entries = {"exact": True}, []             # no hint: add what was typed
            if not hint["exact"] and hint["similar"]:
                dlg = PickerDialog(self, entries, prefill=t, hint=(
                    "Nothing running is called exactly \"%s\". Choose the program, or keep the typed name." % t))
                if dlg.exec() != QDialog.DialogCode.Accepted:
                    return
                if not dlg.keep and dlg.chosen():
                    self.add_companion(*dlg.chosen())
                    self.entry.clear()
                    return
        self.add_companion(t, t)
        self.entry.clear()

    def on_pick(self, *_):
        try:
            entries = self.data.processes()
        except norn_data.DataError as e:
            self.set_note(MISSING_TEXT if e.kind == "missing" else "Could not list the running programs: %s" % e.text)
            return
        dlg = PickerDialog(self, entries)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.chosen():
            self.add_companion(*dlg.chosen())

    def on_file(self, *_):
        path, _f = QFileDialog.getOpenFileName(self, "Choose an executable")
        if path:
            # in a Flatpak the path is the sandbox's view (a portal copy); only the file name means anything on the host
            self.add_companion(gp.base(path), gp.base(path) if self.flatpak or path.lower().endswith(".exe") else path)


def main():
    if "--version" in sys.argv[1:]:
        print("%s %s" % (gp.APP_ID, VERSION))
        return 0
    args = [a for a in sys.argv if a != "--tray"]
    tray_start = len(args) != len(sys.argv)
    app = QApplication(args)
    app.setApplicationName(gp.APP_ID)
    app.setApplicationVersion(VERSION)
    app.setApplicationDisplayName(gp.APP_NAME)
    app.setDesktopFileName(norn_ui.DESKTOP_ID)           # Wayland: the window gets the icon of this desktop file
    app.setWindowIcon(load_icon(norn_ui.DESKTOP_ID))
    if not norn_ui.in_flatpak():
        norn_ui.refresh_autostart(os.path.abspath(__file__))    # an entry from an older version gets the lines KDE needs
    one = SingleInstance()
    if one.other_running(raise_it=not tray_start):
        return 0
    one.listen()
    win = Win()
    win.single = one
    one.raised.connect(win.present)
    app.commitDataRequest.connect(lambda *_: win.begin_logout())    # logout: closing really closes
    app.aboutToQuit.connect(lambda: win.stop_threads(1500))
    if tray_start:
        wait_for_tray(win, TRAY_WAIT_S)
    settle_start(win, tray_start)
    return app.exec()


def settle_start(win, tray_start):
    """Hidden in the tray with --tray and a tray; otherwise shown. A window the user already raised while Norn was
    waiting for the tray stays."""
    if tray_start and win.tray_active():
        if not win.isVisible():
            win.start_hidden()
    else:
        win.show()


def wait_for_tray(win, seconds, step_ms=250):
    """--tray at login: the panel may not be up yet. Wait up to `seconds` for a tray (the window stays hidden), building
    it as soon as it appears."""
    end = time.monotonic() + seconds
    while win.tray is None and time.monotonic() < end:
        win.check_tray()
        if win.tray is not None:
            break
        loop = QEventLoop()
        QTimer.singleShot(step_ms, loop.quit)
        loop.exec()


if __name__ == "__main__":
    sys.exit(main())
