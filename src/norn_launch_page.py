"""The window's Launch page: Steam launch options per game, the proposed line with norn-run, apply and restore,
and the core layout of a game. All file work is in norn_steamopts; nothing is written without a click."""
# norn-managed-file
import shlex

from PyQt6.QtCore import QObject, QThread, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton, QSpinBox, QTreeWidget,
                             QTreeWidgetItem, QVBoxLayout, QWidget)

import norn_framelog
import norn_launch
import norn_layout as nl
import norn_steamopts as so
import norn_switches
import norn_tune

NOTE = ("Norn changes a launch line only when you click Apply, only while Steam is closed, and keeps a backup. "
        "Your own options stay in the line. Restore puts the previous line back.")
STEAM_OPEN = "Steam is running: exit it completely (Steam menu, Exit) to apply or restore, then press Refresh."
# None: no setting of this game's own; 0: the number in the spin box
LAYOUTS = (("Default", None), ("All threads", nl.ALL), ("One thread per physical core", nl.PHYSICAL),
           ("This many cores:", 0))
NEEDS_INSTALL = ("The Launch page needs the installed version of Norn (the Debian package, or install.sh from the source). "
                 "This sandboxed window cannot see Steam's settings, and it asks for no permission to.")
NOT_MEASURED = "not measured: this game has its own WINEDEBUG setting"
MEASURE_NOTE = ("Off unless you tick it. For games started through norn-run with a recognised Proton, Norn asks Wine "
                "(WINEDEBUG) to write its own debug output about frames. Nothing is loaded into the game. Lows and "
                "stutters require GE-Proton with Norn's frame-time patch, which no release has yet; other Proton "
                "versions give the average frame rate only, where they report it. Once the PC has been up for more than "
                "10.67 days (sleep not counted), measuring needs a reboot or a Proton with that fix. A game can end with "
                "a broken pipe if Norn's filter process is killed. Each game's last result is in the Cache tab. Not "
                "tested with a real game.")
NO_EFFECT = "This layout changes nothing on this CPU: the game keeps all threads."
TUNE_TEXTS = ("Off", "Watch: observe only", "Auto: try layouts and keep a clearly better one")  # norn_tune.MODES
COLUMNS = ("Game", "Proton", "Current launch options", "State")


def state_text(g):
    if g.get("paste") is not None or g.get("shortcut"):
        return "non-Steam: paste by hand"
    if so.uses_norn(g["current"]):
        return "uses norn-run"
    return "can be applied" if g["proposed"] else "left alone"


def diff_text(old, new):
    return "- %s\n+ %s" % (old or "(no launch options)", new)


def sets_own_winedebug(line):
    """Whether these launch options set a WINEDEBUG that turns something on (norn-run then does not measure)."""
    try:
        words = shlex.split(line or "")
    except ValueError:
        return False
    before = words[:words.index("%command%")] if "%command%" in words else []
    return any(w.startswith("WINEDEBUG=") and norn_launch.own_winedebug(w[10:].encode()) for w in before)


def layout_name(layout):
    if type(layout) is int:
        return "%d cores" % layout
    return "one thread per physical core" if layout == nl.PHYSICAL else "all threads"


class Jobs(QObject):
    """Runs the file work of the page in its own thread, one job at a time."""
    request = pyqtSignal(object)
    done = pyqtSignal(object, object)           # result, exception or None

    def __init__(self):
        super().__init__()
        self.request.connect(self.run)

    @pyqtSlot(object)
    def run(self, job):
        try:
            self.done.emit(job(), None)
        except Exception as e:
            self.done.emit(None, e)


class LaunchPage(QWidget):
    def __init__(self, options=None, config=None, sys_root="/sys", flatpak=False):
        super().__init__()
        self.flatpak = flatpak
        self.options = options or so.Options()
        self.config = config                        # path of launch.json; None: the usual one
        self.games = []
        self.loaded = False
        self.open = False
        self.busy = False
        self.topology = nl.topology(sys_root)
        self.thread = QThread(self)
        self.jobs = Jobs()
        self.jobs.moveToThread(self.thread)
        self.jobs.done.connect(self.job_done)
        self.thread.start()
        lay = QVBoxLayout(self)
        if flatpak:                                 # nothing else is built, and no file is ever looked at
            lay.addWidget(QLabel(NEEDS_INSTALL, wordWrap=True))
            lay.addStretch(1)
            return
        lay.addWidget(QLabel(NOTE, wordWrap=True))
        self.measure_box = QCheckBox("Measure frame rates (all games)")
        self.measure_box.setChecked(self.measuring())
        self.measure_box.clicked.connect(self.save_measure)
        lay.addWidget(self.measure_box)
        lay.addWidget(QLabel(MEASURE_NOTE, wordWrap=True))
        row = QHBoxLayout()
        row.addWidget(QLabel("Live tuning (all games):"))
        self.tune_box = QComboBox()
        self.tune_box.addItems(TUNE_TEXTS)
        self.tune_box.setCurrentIndex(norn_tune.MODES.index(norn_tune.mode()))
        self.tune_box.activated.connect(self.save_tune)
        row.addWidget(self.tune_box)
        row.addStretch(1)
        lay.addLayout(row)
        self.banner = QLabel(wordWrap=True)
        lay.addWidget(self.banner)
        self.view = QTreeWidget(rootIsDecorated=False, alternatingRowColors=True, uniformRowHeights=True)
        self.view.setHeaderLabels(COLUMNS)
        self.view.itemSelectionChanged.connect(self.show_selected)
        lay.addWidget(self.view, 2)
        self.detail = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText,
                             textInteractionFlags=Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail.setMinimumHeight(170)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignTop)
        lay.addWidget(self.detail, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel("Core layout of this game:"))
        self.layout_box = QComboBox()
        self.layout_box.addItems([t for t, _ in LAYOUTS])
        self.layout_box.activated.connect(self.save_layout)
        self.cores = QSpinBox(minimum=1, maximum=64, value=6)
        self.cores.editingFinished.connect(self.save_layout)
        row.addWidget(self.layout_box)
        row.addWidget(self.cores)
        row.addStretch(1)
        lay.addLayout(row)

        bar = QHBoxLayout()
        self.apply_btn = QPushButton("Apply to this game")
        self.apply_btn.clicked.connect(self.on_apply)
        self.restore_btn = QPushButton("Restore this game")
        self.restore_btn.clicked.connect(self.on_restore)
        self.restore_all_btn = QPushButton("Restore all")
        self.restore_all_btn.clicked.connect(self.on_restore_all)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(lambda *_: self.reload())
        for w in (self.apply_btn, self.restore_btn, self.restore_all_btn):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.refresh_btn)
        lay.addLayout(bar)
        self.message = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        lay.addWidget(self.message)
        self.show_selected()

    def selected(self):
        it = self.view.currentItem()
        return self.games[it.data(0, Qt.ItemDataRole.UserRole)] if it else None

    def stop(self):
        """End the page's thread (the window does this itself)."""
        self.thread.quit()
        self.thread.wait()

    def start(self, work):
        """Do work() and then read the files again, off the UI thread. work returns the message to show, or None."""
        if self.busy or self.flatpak:
            return
        self.busy = True
        self.refresh_btn.setEnabled(False)
        self.banner.setText("Working...")
        self.show_selected()
        options = self.options

        def job():
            message = None
            if work:
                try:
                    message = work()
                except so.ReadBack as e:
                    message = str(e)
                except (so.Refused, OSError) as e:
                    message = "Nothing was changed: %s" % e
            try:
                games = options.listing() + [dict(g, shortcut=True, saved=False, proposed=None, tool="")
                                             for g in options.shortcuts()]
            except (so.Refused, OSError) as e:
                games, message = [], "%s%s" % (message + "\n" if message else "", e)
            return message, games, so.steam_running(options.proc)
        self.jobs.request.emit(job)

    def reload(self):
        self.start(None)

    @pyqtSlot(object, object)
    def job_done(self, result, error):
        self.busy = False
        self.refresh_btn.setEnabled(True)
        if error is not None:
            self.banner.setText("")
            self.message.setText("Could not read the Steam settings: %r" % (error,))
            self.show_selected()
            return
        message, games, self.open = result
        keep = self.selected()
        keep = keep and (keep["file"], keep["appid"])
        self.loaded = True
        self.measure_box.setChecked(self.measuring())
        self.tune_box.setCurrentIndex(norn_tune.MODES.index(norn_tune.mode()))
        if message is not None:
            self.message.setText(message)
        self.banner.setText(STEAM_OPEN if self.open else "" if games else "No Steam launch settings were found.")
        self.view.blockSignals(True)
        self.view.clear()
        self.games = games
        current = None
        for i, g in enumerate(self.games):
            it = QTreeWidgetItem([g["name"], g["tool"], g["current"] or "", state_text(g)])
            it.setData(0, Qt.ItemDataRole.UserRole, i)
            it.setToolTip(2, g["current"] or "")
            self.view.addTopLevelItem(it)
            if (g["file"], g["appid"]) == keep:
                current = it
        hdr = self.view.header()
        hdr.setStretchLastSection(False)
        for col, mode in enumerate((hdr.ResizeMode.ResizeToContents, hdr.ResizeMode.ResizeToContents,
                                    hdr.ResizeMode.Stretch, hdr.ResizeMode.ResizeToContents)):
            hdr.setSectionResizeMode(col, mode)
        if current:
            self.view.setCurrentItem(current)
        self.view.blockSignals(False)
        self.show_selected()

    def show_selected(self):
        g = self.selected()
        closed = self.loaded and not self.open and not self.busy
        self.restore_all_btn.setEnabled(closed and any(x["saved"] for x in self.games))
        self.apply_btn.setEnabled(bool(g and closed and g["proposed"]))
        self.restore_btn.setEnabled(bool(g and closed and g["saved"]))
        self.layout_box.setEnabled(bool(g and not g.get("shortcut")))
        self.cores.setEnabled(False)
        if not g:
            self.detail.setText("Select a game to see the proposed line.")
            return
        lines = []
        if g.get("shortcut"):
            lines.append("Norn does not write shortcuts.vdf. To use norn-run, paste this into the shortcut's "
                         "launch options in Steam:\n%s" % g["paste"] if g["paste"] else g["reason"])
        elif g["proposed"]:
            lines.append(diff_text(g["current"], g["proposed"]))
            lines += so.explain(g["current"], g["proposed"])
        else:
            lines.append(g["reason"])
            lines += so.hints(g["current"])
        own, inherited = self.settings(g["appid"])
        self.layout_box.setItemText(0, "Default: %s%s" % (
            layout_name(inherited or nl.ALL), " (from the settings file)" if inherited else ""))
        index = 0 if own is None else 1 if own == nl.ALL else 2 if own == nl.PHYSICAL else 3
        self.layout_box.setCurrentIndex(index)
        if index == 3:
            self.cores.setValue(own)
        self.cores.setEnabled(index == 3 and self.layout_box.isEnabled())
        effective = own or inherited or nl.ALL
        if not g.get("shortcut") and effective != nl.ALL and nl.plan(effective, *self.topology) is None:
            lines.append(NO_EFFECT)
        if sets_own_winedebug(g["current"]) and self.measuring():
            lines.append(NOT_MEASURED)
        learned = str(g["appid"]).isdigit() and norn_tune.load_record(norn_framelog.game_key(int(g["appid"])))
        if learned:
            lines.append("Live tuning: %s" % norn_tune.verdict(learned)[0])
        self.detail.setText("\n\n".join(lines))

    def save_tune(self, index):
        name = norn_tune.MODES[index]

        def work():
            try:
                norn_switches.Client().set("tune_" + name, True)
            except norn_switches.ControlError as e:
                return "Live tuning was not changed: %s" % e.text
            return "Live tuning is %s. It takes effect within a few seconds." % name
        self.start(work)

    def measuring(self):
        try:
            return norn_launch.load_config(self.config)["measure_frames"]
        except (OSError, ValueError, AttributeError):
            return False

    def settings(self, appid):
        """(the game's own layout, the one for all games), each None when not set."""
        try:
            cfg = norn_launch.load_config(self.config)
            return cfg["games"].get(appid, {}).get("layout"), cfg["layout"]
        except (OSError, ValueError, AttributeError):
            return None, None

    def save_measure(self, on):
        try:
            cfg = norn_launch.load_config(self.config)
            cfg["measure_frames"] = bool(on)
            norn_launch.save_config(cfg, self.config)
            self.message.setText("Saved. It takes effect at the next start of a game, through norn-run.")
        except (OSError, ValueError, AttributeError) as e:
            self.message.setText("Could not save: the launch settings file is unreadable (%s)." % e)
        self.measure_box.setChecked(self.measuring())
        self.show_selected()

    def save_layout(self, *_):
        g = self.selected()
        if not g or g.get("shortcut"):
            return
        layout = LAYOUTS[self.layout_box.currentIndex()][1]
        if layout == 0:
            layout = self.cores.value()
        try:
            cfg = norn_launch.load_config(self.config)
            game = cfg["games"].setdefault(g["appid"], {})
            if layout is None:
                game.pop("layout", None)
            else:
                game["layout"] = layout
            norn_launch.save_config(cfg, self.config)
            self.message.setText("Saved. It takes effect at the next start of the game, through norn-run.")
        except (OSError, ValueError) as e:
            self.message.setText("Could not save: the launch settings file is unreadable (%s)." % e)
        self.show_selected()

    def on_apply(self):
        g = self.selected()
        if g and g["proposed"]:
            self.start(lambda: "Applied to %s. Backup: %s" % (
                g["name"], self.options.apply(g["file"], g["appid"], expect=g["proposed"])))

    def _restore(self, *which):
        done, skipped = self.options.restore(*which)
        return "Restored %d." % done + "".join("\nNot restored, AppId %s: %s" % s for s in skipped)

    def on_restore(self):
        g = self.selected()
        if g:
            self.start(lambda: self._restore(g["file"], g["appid"]))

    def on_restore_all(self):
        self.start(self._restore)
