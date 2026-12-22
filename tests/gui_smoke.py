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


FAKE_HEALTH = [
    ("rebar", "Resizable BAR", "OK", "The CPU can address all 16.0 GiB of video memory.", ""),
    ("vrr", "Variable refresh rate", "Attention", "VRR is off (never).", "Set Adaptive Sync to Automatic in the display settings."),
    ("services", "Norn services and memory protection", "OK", "norn@1234.service: running; norn-watch.service: running; memory protection in force.", ""),
    ("gamemode", "GameMode", "Attention", "gamemoded is installed but you are not in the gamemode group.", "Add yourself to the gamemode group and log in again."),
    ("ntsync", "NT synchronisation (/dev/ntsync)", "Attention", "/dev/ntsync does not exist.", "Needs kernel 6.14 or newer with the ntsync module loaded."),
    ("map_count", "vm.max_map_count", "OK", "It is 1048576.", ""),
    ("swap", "zram or swap", "OK", "Swap in use: /dev/zram0.", ""),
    ("l3", "L3 cache allocation support", "Not available", "The CPU does not report cat_l3.", "The cache split of game mode cannot be used."),
    ("conf", "Game mode settings (/etc/norn.conf)", "Info", "Core split on, cache split off, 0 paused unit(s).", ""),
    ("game", "Game mode active now", "Info", "No game is active.", ""),
    ("boost", "CPU boost", "Info", "Boost is off.", ""),
    ("governor", "CPU governor", "Info", "performance", ""),
    ("sched", "Disk schedulers", "Info", "nvme0n1: none, sda: mq-deadline", ""),
]


class FakeHealth:
    def collect(self):
        return [dict(id=i, item=n, status=s, found=f, todo=t, marked=False) for i, n, s, f, t in FAKE_HEALTH]


def _feat(**kw):
    f = {"configured": False, "supported": True, "applied": False, "reason": "", "switch": None, "stored": None,
         "pending": False}
    f.update(kw)
    return f


class FakeControl:
    """Made-up answers of the root service; a change is accepted at once."""

    def __init__(self):
        self.st = {"uid": 1234, "helper": "ok", "conf": "ok", "game_active": True, "switches_error": "", "features": {
            "core_split": _feat(configured=True, applied=True, switch="on", stored="on"),
            "cache_split": _feat(supported=False, reason="this CPU has no cache allocation"),
            "pause": _feat(configured=False, switch="off", stored="off")}}

    def status(self):
        return self.st

    def set(self, name, on):
        self.st["features"][name].update(configured=on, applied=on, stored="on" if on else "off",
                                         switch="on" if on else "off")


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
    os.environ["NORN_HEALTH"] = os.path.join(cfg, "health.json")
    w = gui.Win(FakeCollector(), FakeHealth(), FakeControl())
    w.resize(1100, 700)
    w.show()
    pump()
    assert w.health.topLevelItemCount() == len(FAKE_HEALTH)
    w.centralWidget().setCurrentIndex(1)
    pump(100)
    w.health.topLevelItem(4).setCheckState(4, Qt.CheckState.Checked)       # mark one row intentional
    assert w.health.topLevelItem(4).text(1) == "OK (intentional)"
    w.grab().save(os.path.join(shots, "health.png"))
    w.health.topLevelItem(4).setCheckState(4, Qt.CheckState.Unchecked)
    w.centralWidget().setCurrentIndex(0)
    assert w.list.topLevelItemCount() == 1 and w.active.topLevelItemCount() == 4
    assert w.list.topLevelItem(0).text(2) == "running"
    boxes = w.gm_boxes
    assert [boxes[f].isChecked() for f in ("core_split", "cache_split", "pause")] == [True, False, False]
    assert [boxes[f].isEnabled() for f in ("core_split", "cache_split", "pause")] == [True, False, True]
    assert w.gm_labels["core_split"].text() == "active now"
    assert w.gm_labels["cache_split"].text() == "this CPU has no cache allocation"
    assert not w.windowIcon().isNull()
    w.grab().save(os.path.join(shots, "main.png"))
    boxes["pause"].click()                                          # accepted by the fake service
    for _ in range(50):
        pump(50)
        if boxes["pause"].isChecked() and boxes["pause"].isEnabled():
            break
    assert boxes["pause"].isChecked() and w.gm_labels["pause"].text() == "active now", w.gm_labels["pause"].text()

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

    dlg = gui.PickerDialog(w, [gp.suggest(p) for p in fake_procs().values()])
    dlg.show()
    pump(100)
    dlg.grab().save(os.path.join(shots, "picker.png"))
    dlg.close()
    w.close()
    print("gui smoke ok; screenshots in", shots)


main()
