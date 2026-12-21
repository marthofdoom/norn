#!/usr/bin/python3
"""Norn window: shows what gets gaming priority and manages the companion app list."""
# norn-managed-file
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from PyQt6.QtCore import QObject, QThread, QTimer, Qt, pyqtSignal, pyqtSlot  # noqa: E402
from PyQt6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel,  # noqa: E402
                             QLineEdit, QMainWindow, QPushButton, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                             QWidget)
import norn_common as gp  # noqa: E402
import norn_health  # noqa: E402

REFRESH_MS = 2000
ACTIVE_COLUMNS = ("Name", "PID", "Source", "GameMode", "Nice", "CPU weight", "OOM adj", "RAM")
HEALTH_NOTE = "Read-only: nothing here changes a setting."
HEALTH_COLUMNS = ("Item", "Status", "Found", "What to do", "Intentional")
NOTE = ("Disabled or removed apps are unregistered from GameMode but stay in gaming.slice until they restart. "
        "Changes are picked up by the watcher within 3 seconds.")


class Worker(QObject):
    """Lives in its own thread; collects on request and hands the result back by signal."""
    request = pyqtSignal(int)
    ready = pyqtSignal(int, object)

    def __init__(self, collector):
        super().__init__()
        self.collector = collector
        self.request.connect(self.run)

    @pyqtSlot(int)
    def run(self, generation):
        try:
            d = self.collector.collect()
        except Exception as e:
            d = {"error": repr(e)}
        self.ready.emit(generation, d)


class HealthWorker(QObject):
    """Collects the health rows in its own thread, on request only."""
    request = pyqtSignal()
    ready = pyqtSignal(object)

    def __init__(self, health):
        super().__init__()
        self.health = health
        self.request.connect(self.run)

    @pyqtSlot()
    def run(self):
        try:
            rows = self.health.collect()
        except Exception as e:
            rows = [norn_health.row("error", "Health check", norn_health.NA, "Check failed: %r" % (e,))]
        self.ready.emit(rows)


class PickerDialog(QDialog):
    def __init__(self, parent, scan=gp.scan, prefill="", hint=""):
        super().__init__(parent)
        self.keep = False       # "Keep typed name" was pressed
        self.setWindowTitle("Pick a running process")
        self.resize(560, 480)
        self.search = QLineEdit(placeholderText="Filter", clearButtonEnabled=True)
        self.view = QTreeWidget(rootIsDecorated=False, uniformRowHeights=True)
        self.view.setHeaderLabels(["Name", "Match"])
        seen = set()
        procs = scan()
        own = gp.ancestors(procs, os.getpid())
        for pid, p in sorted(procs.items()):
            if not p.exe or pid in own or gp.is_protected(p):
                continue
            name, match = gp.suggest(p)
            if match and match not in seen:
                seen.add(match)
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


class Win(QMainWindow):
    def __init__(self, collector=None, health=None):
        super().__init__()
        self.setWindowTitle(gp.APP_NAME)
        self.resize(980, 700)
        self.comps, self.cstat = gp.load()
        self.busy = False
        self.scan = gp.scan     # used on the UI thread only for the typed-add hint
        self.generation = 0     # bumped on every config change; results collected before it are dropped
        self.timer = QTimer(self)
        self.timer.setInterval(REFRESH_MS)
        self.timer.timeout.connect(self.refresh)

        self.thread = QThread(self)
        self.worker = Worker(collector or gp.Collector())
        self.worker.moveToThread(self.thread)
        self.worker.ready.connect(self.apply)
        self.thread.start()
        self.hthread = QThread(self)
        self.hworker = HealthWorker(health or norn_health.Health())
        self.hworker.moveToThread(self.hthread)
        self.hworker.ready.connect(self.apply_health)
        self.hthread.start()
        self.health_started = False
        self.health_busy = False
        self.health_rows = []

        tabs = QTabWidget()
        self.setCentralWidget(tabs)
        central = QWidget()
        tabs.addTab(central, "Games")
        tabs.addTab(self.build_health(), "Health")
        box = QVBoxLayout(central)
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
        self.set_note()
        self.rebuild_comps()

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
        self.health_label.setText(HEALTH_NOTE)
        self.health_rows = rows
        self.health.blockSignals(True)
        self.health.clear()
        for r in rows:
            it = QTreeWidgetItem([r["item"], r["status"], r["found"], r["todo"], ""])
            it.setData(0, Qt.ItemDataRole.UserRole, r["id"])
            if r["status"] in (norn_health.ATTENTION, norn_health.INTENTIONAL):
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
        if not self.timer.isActive():
            self.refresh()
            self.timer.start()

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self.timer.stop()

    def closeEvent(self, ev):
        """Never destroy the thread while it still runs (that aborts): wait briefly, and if a collection is
        still in flight, hide and finish closing when it ends."""
        self.timer.stop()
        try:
            self.worker.ready.disconnect(self.apply)
        except TypeError:
            pass
        try:
            self.hworker.ready.disconnect(self.apply_health)
        except TypeError:
            pass
        self.thread.quit()
        self.hthread.quit()
        if not (self.thread.wait(1500) and self.hthread.wait(1500)):
            ev.ignore()
            self.hide()
            for t in (self.thread, self.hthread):
                if not t.isFinished():
                    t.finished.connect(self.maybe_finish_close)
            return
        super().closeEvent(ev)

    def maybe_finish_close(self):
        if self.thread.isFinished() and self.hthread.isFinished():
            self.finish_close()

    def finish_close(self):
        self.close()
        self.quit_app()

    def quit_app(self):
        QApplication.quit()

    def refresh(self):
        if not self.busy:
            self.busy = True
            self.worker.request.emit(self.generation)

    @pyqtSlot(int, object)
    def apply(self, generation, d):
        self.busy = False
        if generation != self.generation:
            return          # collected before the last save; the next refresh will be current
        if "error" in d:
            self.status.setText("Could not read status: " + d["error"])
            return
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
        if d["cstat"] == "corrupt":
            self.set_note("The companion list file is unreadable; it will be kept as .bad when you change the list.")
        elif d["cstat"] == "ok" and d["comps"] != self.comps:
            self.comps = d["comps"]
            self.rebuild_comps()
        self.show_running(d["running"], d.get("similar"))

    # ---- companion list -----------------------------------------------------------------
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
        self.generation += 1
        try:
            gp.save(self.comps)
            self.cstat = "ok"
            self.set_note()
        except OSError as e:
            self.set_note("Could not save: %s" % e)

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
            procs = self.scan()
            if not any(gp.matches(t, p) for p in procs.values()) and gp.similar(t, procs):
                dlg = PickerDialog(self, lambda: procs, prefill=t, hint=(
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
        dlg = PickerDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.chosen():
            self.add_companion(*dlg.chosen())

    def on_file(self, *_):
        path, _f = QFileDialog.getOpenFileName(self, "Choose an executable")
        if path:
            self.add_companion(gp.base(path), gp.base(path) if path.lower().endswith(".exe") else path)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName(gp.APP_ID)
    app.setApplicationDisplayName(gp.APP_NAME)
    win = Win()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
