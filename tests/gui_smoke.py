"""Headless GUI check (needs PyQt6): QT_QPA_PLATFORM=offscreen python3 tests/gui_smoke.py [screenshot-dir]
Uses a temporary config file and made-up data. Adds, toggles and removes a companion and saves screenshots."""
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import _path  # noqa: E402,F401
from PyQt6.QtCore import QEventLoop, QTimer, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import norn_common as gp  # noqa: E402

FAKE = {
    "comps": [], "cstat": "ok", "gm": True, "gm_clients": 2, "governor": "performance",
    "svc_root": True, "svc_user": True, "slice_ram": 9 * 2**30, "slice_vram": 6 * 2**30, "protect": True,
    "running": {"SimHub"},
    "rows": [("Example Racing Game", 4101, "Game", "yes", 0, "1000", "100", 5 * 2**30),
             ("Non-Steam game (AppId 3000000000)", 4150, "Game", "no", 0, "1000", "100", 2**30),
             ("SimHub", 4200, "Companion", "yes", 0, "1000", "100", 400 * 2**20),
             ("steam", 3900, "Steam", "no", 0, "1000", "100", 600 * 2**20)],
}


def fake_procs():
    out = {}
    for pid, comm, exe in ((2001, "mixer-app", "/usr/bin/mixer-app"), (2002, "overlay-tool", "/opt/tools/overlay-tool"),
                           (2003, "SimHub.exe", "/usr/bin/wine64"), (2004, "voice-chat", "/usr/bin/voice-chat")):
        p = gp.Proc()
        p.pid, p.ppid, p.start, p.comm, p.argv, p.exe, p.nice, p.rss = pid, 1, 1, comm, [comm], exe, 0, 1
        out[pid] = p
    return out


class FakeCollector:
    def collect(self):
        d = dict(FAKE)
        d["comps"], d["cstat"] = gp.load()
        return d


def pump(ms=400):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def main():
    shots = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp()
    os.makedirs(shots, exist_ok=True)
    cfg = tempfile.mkdtemp()
    os.environ["NORN_CONFIG"] = os.path.join(cfg, "companions.json")
    gp.save([{"name": "SimHub", "match": "SimHub", "enabled": True}])
    gp.ROOT_UNIT = "norn@1234.service"
    app = QApplication(sys.argv)
    mod = __import__("importlib").util.spec_from_file_location(
        "gui", os.path.join(_path.ROOT, "src", "norn-gui.py"))
    gui = __import__("importlib").util.module_from_spec(mod)
    mod.loader.exec_module(gui)
    w = gui.Win(FakeCollector())
    w.show()
    pump()
    assert w.list.topLevelItemCount() == 1 and w.active.topLevelItemCount() == 4
    assert w.list.topLevelItem(0).text(2) == "running"
    w.grab().save(os.path.join(shots, "main.png"))

    w.entry.setText("Overlay Tool")
    w.on_typed()
    assert [c["match"] for c in gp.load()[0]] == ["SimHub", "Overlay Tool"], gp.load()
    it = w.list.topLevelItem(1)
    it.setCheckState(0, Qt.CheckState.Unchecked)
    assert gp.load()[0][1]["enabled"] is False
    it.setCheckState(0, Qt.CheckState.Checked)
    assert gp.load()[0][1]["enabled"] is True
    w.list.setCurrentItem(w.list.topLevelItem(1))
    w.on_remove()
    assert [c["match"] for c in gp.load()[0]] == ["SimHub"]
    w.on_typed()                                    # empty entry: no change
    w.add_companion("dup", "SimHub")                # duplicate: refused
    assert len(gp.load()[0]) == 1
    pump()

    # window hidden: the timer must stop
    w.hide()
    assert not w.timer.isActive()
    w.show()
    assert w.timer.isActive()

    dlg = gui.PickerDialog(w, scan=fake_procs)
    dlg.show()
    pump(100)
    dlg.grab().save(os.path.join(shots, "picker.png"))
    dlg.close()
    w.close()
    print("gui smoke ok; screenshots in", shots)


main()
