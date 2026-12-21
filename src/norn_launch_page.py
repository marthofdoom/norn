"""The window's Launch page: Steam launch options per game, the proposed line with norn-run, apply and restore,
and the core layout of a game. All file work is in norn_steamopts; nothing is written without a click."""
# norn-managed-file
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QPushButton, QSpinBox, QTreeWidget, QTreeWidgetItem,
                             QVBoxLayout, QWidget)

import norn_launch
import norn_layout as nl
import norn_steamopts as so

NOTE = ("Norn changes a launch line only when you click Apply, only while Steam is closed, and keeps a backup. "
        "Your own options stay in the line. Restore puts the previous line back.")
STEAM_OPEN = "Steam is running: exit it completely (Steam menu, Exit) to apply or restore, then press Refresh."
LAYOUTS = (("All threads (default)", nl.ALL), ("One thread per physical core", nl.PHYSICAL), ("This many cores:", 0))
COLUMNS = ("Game", "Proton", "Current launch options", "State")


def state_text(g):
    if g.get("paste") is not None or g.get("shortcut"):
        return "non-Steam: paste by hand"
    if so.uses_norn(g["current"]):
        return "uses norn-run"
    return "can be applied" if g["proposed"] else "left alone"


def diff_text(old, new):
    return "- %s\n+ %s" % (old or "(no launch options)", new)


class LaunchPage(QWidget):
    def __init__(self, options=None, config=None):
        super().__init__()
        self.options = options or so.Options()
        self.config = config                        # path of launch.json; None: the usual one
        self.games = []
        self.loaded = False
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(NOTE, wordWrap=True))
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

    def reload(self):
        keep = self.selected()
        keep = keep and (keep["file"], keep["appid"])
        self.loaded = True
        try:
            self.games = self.options.listing() + [dict(g, shortcut=True, saved=False, proposed=None, tool="")
                                                    for g in self.options.shortcuts()]
        except (so.Refused, OSError) as e:
            self.games = []
            self.message.setText(str(e))
        self.open = so.steam_running(self.options.proc)
        self.banner.setText(STEAM_OPEN if self.open else "" if self.games else "No Steam launch settings were found.")
        self.view.clear()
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
        self.show_selected()

    def show_selected(self):
        g = self.selected()
        closed = self.loaded and not self.open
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
        self.detail.setText("\n\n".join(lines))
        layout = self.game_layout(g["appid"])
        index = 1 if layout == nl.PHYSICAL else 2 if type(layout) is int else 0
        self.layout_box.setCurrentIndex(index)
        if index == 2:
            self.cores.setValue(layout)
        self.cores.setEnabled(index == 2 and self.layout_box.isEnabled())

    def game_layout(self, appid):
        try:
            return norn_launch.load_config(self.config)["games"].get(appid, {}).get("layout") or nl.ALL
        except (OSError, ValueError, AttributeError):
            return nl.ALL

    def save_layout(self, *_):
        g = self.selected()
        if not g or g.get("shortcut"):
            return
        layout = LAYOUTS[self.layout_box.currentIndex()][1]
        layout = layout or self.cores.value()
        self.cores.setEnabled(type(layout) is int)
        try:
            cfg = norn_launch.load_config(self.config)
            cfg["games"].setdefault(g["appid"], {})["layout"] = layout
            norn_launch.save_config(cfg, self.config)
            self.message.setText("Saved. It takes effect at the next start of the game, through norn-run.")
        except (OSError, ValueError) as e:
            self.message.setText("Could not save: the launch settings file is unreadable (%s)." % e)

    def act(self, fn):
        try:
            self.message.setText(fn())
        except (so.Refused, OSError) as e:
            self.message.setText("Nothing was changed: %s" % e)
        self.reload()

    def on_apply(self):
        g = self.selected()
        if g and g["proposed"]:
            self.act(lambda: "Applied to %s. Backup: %s" % (
                g["name"], self.options.apply(g["file"], g["appid"], expect=g["proposed"])))

    def _restore(self, *which):
        done, skipped = self.options.restore(*which)
        return "Restored %d." % done + "".join("\nNot restored, AppId %s: %s" % s for s in skipped)

    def on_restore(self):
        g = self.selected()
        if g:
            self.act(lambda: self._restore(g["file"], g["appid"]))

    def on_restore_all(self):
        self.act(self._restore)
