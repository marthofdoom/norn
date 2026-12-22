"""deck/: the manifest the Deck installer reads, its units and stubs."""
import os
import re
import subprocess
import tempfile
import unittest

import _path

R = _path.ROOT


def read(*p):
    with open(os.path.join(R, *p)) as f:
        return f.read()


def manifest():
    return [line.split("\t") for line in read("deck/MANIFEST").splitlines() if line and not line.startswith("#")]


class Manifest(unittest.TestCase):
    def test_every_line_is_complete_and_its_source_is_marked(self):
        seen = set()
        for row in manifest():
            self.assertEqual(len(row), 4, row)
            src, dest, mode, owner = row
            self.assertIn("norn-managed-file", read(src), src)
            self.assertIn(mode, ("0644", "0755"), row)
            self.assertIn(owner, ("root", "user"), row)
            if owner == "user":
                self.assertTrue(dest.startswith("~/."), dest)
            else:
                self.assertRegex(dest, r"^/(etc|var/lib/norn-app)/")
            self.assertNotIn(dest, seen)
            seen.add(dest)

    def test_every_module_an_installed_program_imports_is_installed(self):
        have = {os.path.basename(d) for _s, d, _m, _o in manifest() if d.startswith("/var/lib/norn-app/")}
        for name in [n for n in have if n.endswith(".py")]:
            for a, b in re.findall(r"^\s*(?:import (norn_\w+)|from (norn_\w+) import)", read("src", name), re.M):
                self.assertIn((a or b) + ".py", have, name)

    def test_units_and_stubs_point_at_installed_programs(self):
        dests = {d for _s, d, _m, _o in manifest()}
        for f in ("norn@.service", "norn-control.service", "norn-watch.service", "norn", "norn-run"):
            targets = re.findall(r"/var/lib/norn-app/[\w.-]+", read("deck", f))
            self.assertTrue(targets, f)
            for t in targets:
                self.assertIn(t, dests, f)

    def test_the_keep_list_names_every_etc_file(self):
        keep = {l for l in read("deck/keep.conf").splitlines() if l and not l.startswith("#")}
        for _s, d, _m, _o in manifest():
            if d.startswith("/etc/"):
                self.assertIn(d, keep)

    def test_the_settings_choose_the_scopes_layout(self):
        self.assertIn("\nLAYOUT=scopes\n", read("deck/norn.conf"))

    def test_the_user_units_and_root_units_differ_from_the_desktop_only_in_paths(self):
        strip = lambda t: [l for l in t.splitlines() if not l.startswith(("Exec", "Description"))]
        for f in ("norn@.service", "norn-control.service"):
            own = lambda t: [l for l in strip(t) if "NORN_LAYOUT" not in l and not l.startswith("# the layout")]
            self.assertEqual(own(read("root", f)), own(read("deck", f)), f)

    def test_norn_run_is_the_desktop_stub_and_runs_the_game_without_norn(self):
        stub = read("deck/norn-run")
        installsh = read("install.sh")
        for line in stub.splitlines()[3:]:                  # the loop and the two exec lines
            self.assertIn("printf '%s\\n'" % line, installsh)
        with tempfile.TemporaryDirectory() as t:
            p = t + "/norn-run"
            with open(p, "w") as f:
                f.write(stub.replace("/var/lib/norn-app", t + "/gone"))
            r = subprocess.run(["sh", p, "echo", "game"], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, "game\n"))


if __name__ == "__main__":
    unittest.main()
