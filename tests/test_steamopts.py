"""Steam launch options on generated files only."""
import json
import os
import shutil
import struct
import threading
import tempfile
import time
import unittest

import _path
import norn_steamopts as so
import test_launch


def vdf(apps, newline="\n"):
    """A localconfig.vdf as Steam lays it out; apps: {appid: [raw lines]}."""
    out = ['"UserLocalConfigStore"', '{', '\t"friends"', '\t{', '\t\t"name"\t\t"a \\"quoted\\" \\\\ {name}"', '\t}',
           '\t"Software"', '\t{', '\t\t"Valve"', '\t\t{', '\t\t\t"Steam"', '\t\t\t{', '\t\t\t\t"apps"', '\t\t\t\t{']
    for app, lines in apps.items():
        out += ['\t\t\t\t\t"%s"' % app, '\t\t\t\t\t{'] + ['\t\t\t\t\t\t' + l for l in lines] + ['\t\t\t\t\t}']
    out += ['\t\t\t\t}', '\t\t\t}', '\t\t}', '\t}', '\t"odd"   \t  "spacing"   // comment', '}', '']
    return newline.join(out).encode()


ORIGINAL = 'MANGOHUD=1 X=\\"a b\\" gamemoderun %command% -skip \\\\o/'
PLAIN = 'MANGOHUD=1 X="a b" gamemoderun %command% -skip \\o/'
APPS = {"10": ['"LastPlayed"\t\t"1"', '"LaunchOptions"\t\t"%s"' % ORIGINAL], "20": ['"LastPlayed"\t\t"2"'],
        "30": ['"cloud"', '{', '\t"x"\t\t"1"', '}']}


class Text(unittest.TestCase):
    def test_round_trip_and_only_the_value_changes(self):
        for nl in ("\n", "\r\n"):
            data = b"\xef\xbb\xbf" + vdf(APPS, nl)
            self.assertEqual(so.get_option(data, "10"), PLAIN)
            self.assertEqual(so.set_option(data, "10", PLAIN), data)
            changed = so.set_option(data, "10", 'n "q" %command%')
            self.assertEqual(changed, data.replace(ORIGINAL.encode(), b'n \\"q\\" %command%'))
            self.assertIsNone(so.get_option(data, "20"))
            added = so.set_option(data, "30", "x %command%")
            line = ('\t\t\t\t\t\t"LaunchOptions"\t\t"x %command%"' + nl).encode()
            self.assertEqual(added.replace(line, b""), data)
            self.assertIn(line + b"\t\t\t\t\t}", added)
            self.assertEqual(so.get_option(added, "30"), "x %command%")
            self.assertEqual(so.set_option(added, "30", None), data)

    def test_large_file(self):
        apps = {str(i): ['"LastPlayed"\t\t"%d"' % i, '"LaunchOptions"\t\t"-n%d"' % i] for i in range(1000, 9000)}
        data = vdf(apps)
        new = so.set_option(data, "8999", "-z")
        self.assertEqual(new, data.replace(b'"-n8999"', b'"-z"'))

    def test_refusals(self):
        good = vdf(APPS)
        bad = [good[:-4], good + b"}", b"junk", b'"a" { "b" }', good.replace(b'"10"', b"10"),
               b'"a"\n{\n}\n', good.replace(b'"Valve"', b'"Valve" "x" "Valve"'), good + b"\0"]
        for data in bad:
            with self.assertRaises(so.Refused, msg=data[-40:]):
                so.set_option(data, "10", "x")
        for data in (vdf({"10": ['"LaunchOptions" "a"', '"launchoptions" "b"']}), vdf({"10": ['"LaunchOptions" "a\\q"']})):
            with self.assertRaises(so.Refused):
                so.get_option(data, "10")
        with self.assertRaises(so.Refused):
            so.set_option(good, "999", "x")
        with self.assertRaises(so.Refused):
            so.set_option(good, "10", "two\nlines")
        with self.assertRaises(so.Refused):                                     # app block closed on one line
            so.set_option(good.replace(b'"2"\n\t\t\t\t\t}', b'"2" }'), "20", "x")

    def test_propose(self):
        r = "/h/.local/bin/norn-run"
        for old, new in ((None, r + " %command%"), ("", r + " %command%"), ("%command% -x", r + " %command% -x"),
                         ("A=1 gamemoderun %command%", "A=1 gamemoderun " + r + " %command%"),
                         ("gamescope -f -- %command%", "gamescope -f -- " + r + " %command%"),
                         ('X="a %b" %command%;', 'X="a %b" ' + r + " %command%;"),
                         ("-novid +x 1", r + " %command% -novid +x 1")):
            self.assertEqual(so.propose(old, r), new)
        self.assertEqual(so.propose(None, "/h o/norn-run"), "'/h o/norn-run' %command%")
        for old in ('sh -c "%command%"', "%command% %command%", "A=%command%", "A=1", "FOO=1 -x", '"open %command%',
                    "# %command%", "(%command%)", "x$(%command%)", r + " %command%", "norn-run %command%", "a\nb"):
            with self.assertRaises(so.Refused, msg=old):
                so.propose(old, r)
        self.assertTrue(so.hints("gamemoderun %command%"))
        self.assertFalse(so.hints("%command%"))


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="norn-opts-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp + "/home"
        root = self.home + "/.local/share/Steam"
        self.cfg = root + "/userdata/1/config/localconfig.vdf"
        self.data = vdf(APPS)
        self.put(self.cfg, self.data)
        for app, name in (("10", "Ten"), ("20", "Twenty"), ("30", "Proton 10.0")):
            self.put(root + "/steamapps/appmanifest_%s.acf" % app,
                     ('"AppState" { "appid" "%s" "name" "%s" }' % (app, name)).encode())
        self.put(self.home + "/.local/bin/norn-run", b"#!/bin/sh\n")
        os.chmod(self.home + "/.local/bin/norn-run", 0o755)
        os.makedirs(self.tmp + "/proc")
        self.o = so.Options(self.home, proc=self.tmp + "/proc")

    def put(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def now(self, path=None):
        with open(path or self.cfg, "rb") as f:
            return f.read()

    def test_list_apply_restore(self):
        os.chmod(self.cfg, 0o640)
        games = {g["appid"]: g for g in self.o.listing()}
        self.assertEqual(set(games), {"10", "20"})                              # the tool is not listed
        cfg = games["10"]["file"]
        backup = self.o.apply(cfg, "10", expect=games["10"]["proposed"])
        self.assertEqual(self.now(backup), self.data)
        self.assertEqual(so.get_option(self.now(), "10"), games["10"]["proposed"])
        self.assertEqual(os.stat(self.cfg).st_mode & 0o777, 0o640)
        self.o.apply(cfg, "20")
        self.assertTrue(all(g["saved"] for g in self.o.listing()))
        with self.assertRaises(so.Refused):
            self.o.apply(cfg, "20")                                             # already uses norn-run
        self.assertEqual(self.o.restore(cfg, "10"), (1, []))
        self.assertEqual(so.get_option(self.now(), "10"), PLAIN)
        self.assertEqual(self.o.restore(), (1, []))
        self.assertEqual(self.now(), self.data)                                 # byte for byte
        self.assertEqual(self.o.saved(), {})
        self.assertEqual(os.listdir(os.path.dirname(self.cfg)), ["localconfig.vdf"])

    def test_changed_since_is_left_alone(self):
        cfg = self.o.configs()[0]
        self.o.apply(cfg, "10")
        self.o.apply(cfg, "20")
        self.put(self.cfg, so.set_option(self.now(), "10", "mine %command%"))
        done, skipped = self.o.restore()
        self.assertEqual((done, [a for a, _ in skipped]), (1, ["10"]))
        self.assertEqual(so.get_option(self.now(), "10"), "mine %command%")

    def test_refusals_change_nothing(self):
        cfg = self.o.configs()[0]
        with self.assertRaises(so.Refused):
            self.o.apply(cfg, "10", expect="something else")
        with self.assertRaises(so.Refused):
            self.o.apply(self.tmp + "/other.vdf", "10")
        os.unlink(self.o.runner)
        with self.assertRaises(so.Refused):
            self.o.apply(cfg, "10")
        self.assertEqual(self.now(), self.data)
        self.put(self.o.state + "/launch-originals.json", b"{broken")
        with self.assertRaises(so.Refused):
            self.o.restore()

    def test_refused_while_steam_runs(self):
        cfg = self.o.configs()[0]
        self.o.apply(cfg, "10")
        applied = self.now()
        self.put(self.tmp + "/proc/77/comm", b"steamwebhelper\n")
        self.assertTrue(so.steam_running(self.tmp + "/proc"))
        for fn in (lambda: self.o.apply(cfg, "20"), self.o.restore):
            with self.assertRaises(so.Refused):
                fn()
        self.assertEqual(self.now(), applied)
        self.assertTrue(so.steam_running(self.tmp + "/no-proc"))

    def test_steam_starting_during_the_write(self):
        cfg, real = self.o.configs()[0], self.o.backup

        def backup(path, data):
            self.put(self.tmp + "/proc/77/comm", b"steam\n")
            return real(path, data)
        self.o.backup = backup
        with self.assertRaises(so.Refused):
            self.o.apply(cfg, "10")
        self.assertEqual(self.now(), self.data)
        self.assertEqual(os.listdir(os.path.dirname(self.cfg)), ["localconfig.vdf"])

    def test_flatpak_is_listed_but_not_written(self):
        path = self.home + "/.var/app/com.valvesoftware.Steam/.local/share/Steam/userdata/2/config/localconfig.vdf"
        self.put(path, vdf({"20": []}))
        g = next(g for g in self.o.listing() if g["file"] == os.path.realpath(path))
        self.assertIsNone(g["proposed"])
        self.assertIn("Flatpak", g["reason"])
        with self.assertRaises(so.Refused):
            self.o.apply(g["file"], "20")

    def test_a_thousand_games_are_quick(self):
        apps = {str(i): ['"LaunchOptions"\t\t"-n%d"' % i] for i in range(1000, 2000)}
        self.put(self.cfg, vdf(apps))
        t = time.process_time()
        self.assertEqual(len(self.o.listing()), 1000)
        self.assertLess(time.process_time() - t, 1.0)
        cfg = self.o.configs()[0]
        entries = {}
        for a in apps:
            entries[cfg + "\n" + a] = {"original": "-o", "applied": "-n" + a}
        self.o.save(entries)
        t = time.process_time()
        self.assertEqual(self.o.restore(), (1000, []))
        self.assertLess(time.process_time() - t, 1.0)

    def test_read_back_failure_says_the_file_was_replaced(self):
        cfg, real = self.o.configs()[0], self.o.write_atomic

        def write(path, data, mode, check=None):
            real(path, data, mode, check)
            if path == cfg:
                self.put(path, b"garbled")
        self.o.write_atomic = write
        with self.assertRaises(so.ReadBack) as e:
            self.o.apply(cfg, "10")
        self.assertIn("WAS replaced", str(e.exception))

    def test_shortcuts_are_read_only(self):
        def s(k, v):
            return b"\x01" + k + b"\0" + v + b"\0"
        data = (b"\x00shortcuts\0\x000\0\x02appid\0" + struct.pack("<I", 0x90000001) + s(b"AppName", b"Other game")
                + s(b"LaunchOptions", b"-w") + b"\x08\x08\x08")
        path = os.path.dirname(self.cfg) + "/shortcuts.vdf"
        self.put(path, data)
        g, = self.o.shortcuts()
        self.assertEqual((g["name"], g["paste"]), ("Other game", self.o.runner + " %command% -w"))
        self.assertEqual(self.now(path), data)


try:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    import norn_launch_page as page
except ImportError:
    page = None


@unittest.skipUnless(page, "needs PyQt6")
class Page(Files):
    """The same files, driven through the window's page."""

    def wait(self, w):
        end = time.monotonic() + 10
        while w.busy and time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        self.assertFalse(w.busy)

    def page(self, **config):
        Page.app = QApplication.instance() or QApplication([])                  # must outlive the page
        sys_root = test_launch.sysfs(self.tmp + "/sys", cores=8, smt=False)
        if config:
            self.put(self.tmp + "/launch.json", json.dumps(config).encode())
        w = page.LaunchPage(self.o, self.tmp + "/launch.json", sys_root)
        self.addCleanup(w.stop)
        w.reload()
        self.wait(w)
        w.view.setCurrentItem(w.view.topLevelItem(0))                           # "Ten"
        return w

    def test_clicks(self):
        real = self.o.listing
        threads = []
        self.o.listing = lambda: threads.append(threading.current_thread()) or real()
        w = self.page()
        self.assertNotIn(threading.main_thread(), threads)
        self.assertEqual(self.now(), self.data)                                 # opening changes nothing
        self.assertIn("norn-run", w.detail.text())
        w.apply_btn.click()
        self.wait(w)
        self.assertIn("norn-run", so.get_option(self.now(), "10"))
        w.layout_box.setCurrentIndex(3)
        w.save_layout()
        self.assertEqual(w.settings("10"), (6, None))
        w.restore_all_btn.click()
        self.wait(w)
        self.assertEqual(self.now(), self.data)
        self.put(self.tmp + "/proc/5/comm", b"steam\n")
        w.reload()
        self.wait(w)
        self.assertFalse(w.apply_btn.isEnabled() or w.restore_btn.isEnabled())
        self.assertIn("Steam is running", w.banner.text())

    def test_in_the_flatpak_the_page_only_says_what_it_needs(self):
        Page.app = QApplication.instance() or QApplication([])
        self.o.listing = lambda: self.fail("the sandbox must not look for Steam's files")
        w = page.LaunchPage(self.o, flatpak=True)
        self.addCleanup(w.stop)
        w.reload()
        self.assertFalse(w.busy)
        from PyQt6.QtWidgets import QLabel, QPushButton
        self.assertEqual([x.text() for x in w.findChildren(QLabel)], [page.NEEDS_INSTALL])
        self.assertEqual(w.findChildren(QPushButton), [])

    def test_the_measuring_switch(self):
        w = self.page()
        self.assertFalse(w.measure_box.isChecked())                             # off unless asked for
        self.assertFalse(os.path.exists(self.tmp + "/launch.json"))
        for on in (True, False):
            w.measure_box.click()
            self.assertEqual(page.norn_launch.load_config(self.tmp + "/launch.json")["measure_frames"], on)
        self.put(self.tmp + "/launch.json", b"{oops")
        w.measure_box.click()
        self.assertFalse(w.measure_box.isChecked())
        self.assertIn("Could not save", w.message.text())
        with open(self.tmp + "/launch.json", "rb") as f:
            self.assertEqual(f.read(), b"{oops")

    def test_own_winedebug_is_reported_as_not_measured(self):
        self.put(self.cfg, vdf({"10": ['"LaunchOptions"\t\t"WINEDEBUG=+seh %command%"']}))
        self.assertIn(page.NOT_MEASURED, self.page(measure_frames=True).detail.text())
        self.assertNotIn(page.NOT_MEASURED, self.page(measure_frames=False).detail.text())
        for line, own in (("WINEDEBUG=-all %command%", False), ('WINEDEBUG="fixme-all,+x" %command%', True),
                          ("%command% WINEDEBUG=+seh", False), (None, False)):
            self.assertEqual(page.sets_own_winedebug(line), own, line)

    def test_inherited_and_ineffective_layouts(self):
        w = self.page(layout="physical")
        self.assertEqual(w.layout_box.currentText(), "Default: one thread per physical core (from the settings file)")
        self.assertIn(page.NO_EFFECT, w.detail.text())                          # no SMT: nothing to restrict
        w.layout_box.setCurrentIndex(3)
        w.save_layout()
        self.assertNotIn(page.NO_EFFECT, w.detail.text())
        w.layout_box.setCurrentIndex(0)
        w.save_layout()
        self.assertEqual(w.settings("10"), (None, "physical"))


for name in [n for n in vars(Files) if n.startswith("test_")]:
    setattr(Page, name, None)                                                   # run once, in Files


if __name__ == "__main__":
    unittest.main()
