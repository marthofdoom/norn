"""deck/deck-install.sh against a fake SteamOS root (ROOT_PREFIX), a temp HOME and stubbed sudo, systemctl, curl, df and
passwd on PATH; the release files come from packaging/build-deck.sh run on a small fixture repository."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest

import _path
from norn_version import VERSION

SCRIPT = os.path.join(_path.ROOT, "deck", "deck-install.sh")
MARK = "norn-managed-file"
NEXT = "9.9.9"
PROTON = "GE-Proton11-19-merismus"
NO_SUCH = "there is no terminal"

FILES = [("root/norn", "/var/lib/norn-app/norn", "755", "root"),
         ("root/norn@.service", "/etc/systemd/system/norn@.service", "644", "root"),
         ("root/norn-control.service", "/etc/systemd/system/norn-control.service", "644", "root"),
         ("root/control.conf", "/etc/dbus-1/system.d/io.github.marthofdoom.norn.Control.conf", "644", "root"),
         ("root/atomic.conf", "/etc/atomic-update.conf.d/norn.conf", "644", "root"),
         ("root/norn.conf", "/etc/norn.conf", "644", "root"),
         ("user/norn-run", "~/.local/bin/norn-run", "755", "user"),
         ("user/norn-watch.service", "~/.config/systemd/user/norn-watch.service", "644", "user"),
         ("user/dropin.conf", "~/.config/systemd/user/gaming.slice.d/50-norn.conf", "644", "user")]
CONF = "# %s\n# mine\nCORE_SPLIT=off\nSD_READAHEAD=off\nSD_WRITE_LIMIT=off\nSD_PRELOAD=off\n" % MARK

VDF = ('"InstallConfigStore"\r\n{\r\n\t"Software"\r\n\t{\r\n\t\t"Valve"\r\n\t\t{\r\n\t\t\t"Steam"\r\n\t\t\t{\r\n'
       '\t\t\t\t"CompatToolMapping"\r\n\t\t\t\t{\r\n\t\t\t\t\t"0"\r\n\t\t\t\t\t{\r\n\t\t\t\t\t\t"name"\t\t"proton_9"\r\n'
       '\t\t\t\t\t\t"config"\t\t""\r\n\t\t\t\t\t\t"Priority"\t\t"75"\r\n\t\t\t\t\t}\r\n\t\t\t\t\t"10"\r\n\t\t\t\t\t{\r\n'
       '\t\t\t\t\t\t"name"\t\t"proton_8"\r\n\t\t\t\t\t\t"priority"\t\t"250"\r\n\t\t\t\t\t}\r\n\t\t\t\t}\r\n'
       '\t\t\t\t"Other"\t\t"x \\"y\\""\r\n\t\t\t}\r\n\t\t}\r\n\t}\r\n}\r\n').encode()


def slurp(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def spit(path, data, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)
    if mode:
        os.chmod(path, mode)


def snapshot(*roots):
    out = {}
    for root in roots:
        for base, _d, files in os.walk(root):
            for f in files:
                p = os.path.join(base, f)
                out[p] = os.readlink(p) if os.path.islink(p) else slurp(p, "rb")
    return out


def build_releases(www):
    """The two fixture releases and a fake Proton under www."""
    repo = tempfile.mkdtemp(prefix="deck-repo-")
    R = _path.ROOT
    for f in ("src/norn_proton.py", "src/norn_steamopts.py", "src/norn_common.py", "packaging/build-deck.sh"):
        os.makedirs(os.path.dirname(os.path.join(repo, f)), exist_ok=True)
        shutil.copy(os.path.join(R, f), os.path.join(repo, f))
    for src, dest, _m, _o in FILES:
        spit(os.path.join(repo, src), CONF if dest == "/etc/norn.conf" else "# %s\nv1 %s\n" % (MARK, src))
    spit(repo + "/root/norn-control.service", "# %s\n[Install]\nWantedBy=multi-user.target\n" % MARK)
    spit(repo + "/deck/MANIFEST", "# comment\n" + "".join("\t".join(f) + "\n" for f in FILES))
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

    def git(*a):
        subprocess.run(["git", "-C", repo] + list(a), env=env, check=True, capture_output=True)
    git("init", "-q")
    script = slurp(SCRIPT)
    for ver in (VERSION, NEXT):
        spit(repo + "/src/norn_version.py", 'VERSION = "%s"\n' % ver)
        spit(repo + "/deck/deck-install.sh", script.replace('NORN_VERSION="%s"' % VERSION, 'NORN_VERSION="%s"' % ver))
        if ver == NEXT:
            spit(repo + "/root/norn", "# %s\nv2\n" % MARK)
        git("add", "-A")
        git("commit", "-qm", ver)
        os.makedirs("%s/v%s" % (www, ver))
        subprocess.run(["bash", repo + "/packaging/build-deck.sh", "%s/v%s" % (www, ver)], check=True, capture_output=True)
    spit(www + "/releases.json", json.dumps([
        {"tag_name": "v%s" % v, "prerelease": True, "assets": [{"name": "norn-deck-%s.tar.gz" % v}]} for v in (VERSION, NEXT)
    ] + [{"tag_name": "v10.0.0", "assets": []}]))
    return repo


def build_proton(www):
    d = "%s/%s" % (www, PROTON)
    os.makedirs(d)
    with tarfile.open("%s/%s.tar.gz" % (d, PROTON), "w:gz") as t:
        def add(name, data=b"", **kw):
            m = tarfile.TarInfo(name)
            m.size, m.mode = len(data), 0o755
            for k, v in kw.items():
                setattr(m, k, v)
            t.addfile(m, io.BytesIO(data))
        add(PROTON, type=tarfile.DIRTYPE)
        add(PROTON + "/compatibilitytool.vdf",
            ('"compatibilitytools" { "compat_tools" { "%s" { "install_path" "." } } }' % PROTON).encode())
        add(PROTON + "/proton", b"#!/bin/sh\n")
        add(PROTON + "/link", type=tarfile.SYMTYPE, linkname="proton")
    spit("%s/%s.sha512sum" % (d, PROTON),
         "%s  %s.tar.gz\n" % (hashlib.sha512(slurp("%s/%s.tar.gz" % (d, PROTON), "rb")).hexdigest(), PROTON))


STUBS = {
    "sudo": '''if [ "$1" = -n ]; then [ -e "$T/needpw" ] && exit 1; exit 0; fi
[ -e "$T/sudofail" ] && exit 1
exec "$@"''',
    "systemctl": '''case "$*" in
"--user is-active --quiet steam-launcher.service") [ -e "$T/gaming" ]; exit ;;
"--user stop steam-launcher.service") rm -rf "$T/proc/100" ;;
"--user start steam-launcher.service") mkdir -p "$T/proc/100"; echo steam > "$T/proc/100/comm" ;;
esac
exit 0''',
    "curl": '''out=; while [ $# -gt 1 ]; do [ "$1" = -o ] && out=$2; shift; done
case $1 in
https://api.github.com/*) f=releases.json ;;
https://github.com/*/releases/download/*) f=${1#*/releases/download/} ;;
*) exit 2 ;;
esac
cp "$T/www/$f" "$out"''',
    "df": 'echo head; case "$2" in */var) a=${VAR_KB:-9000000} ;; *) a=${HOME_KB:-90000000} ;; esac; echo "x 1 1 $a 1% /"',
    "passwd": 'echo "deck ${PW_STATE:-P} 2026-01-01"',
}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory()
        cls.repo = build_releases(cls.shared.name + "/www")
        build_proton(cls.shared.name + "/www")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.repo, True)
        cls.shared.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.t = self.tmp.name
        self.prefix, self.home = t + "/root", t + "/home"
        shutil.copytree(self.shared.name + "/www", t + "/www")
        spit(self.prefix + "/etc/os-release", 'ID=steamos\nVERSION_ID="3.9.5"\n')
        os.makedirs(self.prefix + "/var/lib")
        self.steam = self.home + "/.local/share/Steam"
        self.vdf = self.steam + "/config/config.vdf"
        spit(self.vdf, VDF)
        os.makedirs(t + "/proc")
        os.makedirs(t + "/stub")
        for name, body in STUBS.items():
            spit("%s/stub/%s" % (t, name), '#!/bin/sh\n[ %s = df ] || echo "%s $*" | head -c 200 | head -n1 >> "$T/log"\n%s\n'
                 % (name, name, body), 0o755)
        spit(t + "/log", "")

    def tearDown(self):
        self.tmp.cleanup()

    def process(self, pid, comm):
        spit("%s/proc/%d/comm" % (self.t, pid), comm + "\n")
        spit("%s/proc/%d/cmdline" % (self.t, pid), comm + "\0")

    def run_script(self, *args, answers=None, text=None, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
        e.update(HOME=self.home, T=self.t, PATH=self.t + "/stub:" + e["PATH"], ROOT_PREFIX=self.prefix,
                 NORN_PROC=self.t + "/proc")
        if answers is not None:
            spit(self.t + "/answers", answers)
            e["NORN_TTY"] = self.t + "/answers"
        e.update(env)
        # as "curl ... | bash -s -- ARGS", and without a controlling terminal
        return subprocess.run(["bash", "-s", "--"] + list(args), input=slurp(SCRIPT) if text is None else text, env=e,
                              capture_output=True, text=True, timeout=60, start_new_session=True, cwd=self.t)

    def ok(self, *args, **kw):
        r = self.run_script(*args, **kw)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def log(self):
        return slurp(self.t + "/log")

    def state(self):
        return snapshot(self.prefix, self.home)

    def p(self, path):
        return self.prefix + path

    def h(self, path):
        return os.path.join(self.home, path)

    def answers_file(self):
        return slurp(self.h(".local/share/norn/deck-answers"))

    def conf(self):
        return slurp(self.p("/etc/norn.conf"))

    def assert_installed(self):
        for _s, dest, mode, _o in FILES:
            f = self.h(dest[2:]) if dest.startswith("~") else self.p(dest)
            self.assertEqual(os.stat(f).st_mode & 0o777, int(mode, 8), f)
        self.assertTrue(os.path.isfile(self.p("/var/lib/norn-app/deck-install.sh")))
        self.assertTrue(os.path.isfile(self.p("/var/lib/norn-app/installer/norn_proton.py")))
        self.assertEqual([f for f in snapshot(self.prefix, self.home) if f.endswith(".norn-new") or "/.stage" in f], [])

    def leftovers(self):
        cache = self.h(".cache")
        return (os.listdir(cache) if os.path.isdir(cache) else []) + \
               [f for f in os.listdir(self.steam) if f.startswith(".norn")]


class Install(Base):
    def test_fresh_rerun_and_uninstall_restore_everything(self):
        os.makedirs(self.h(".config/norn"))
        before = self.state()
        r = self.ok("--yes")
        self.assert_installed()
        uid = os.getuid()
        for call in ("enable norn@%d.service" % uid, "restart norn@%d.service" % uid, "enable norn-control.service",
                     "--user enable norn-watch.service"):
            self.assertIn("systemctl " + call, self.log())
        self.assertIn("SD_READAHEAD=on\nSD_WRITE_LIMIT=on\nSD_PRELOAD=off", self.conf())
        self.assertIn("# mine\nCORE_SPLIT=off", self.conf())
        self.assertEqual(os.readlink(self.steam + "/compatibilitytools.d/%s/link" % PROTON), "proton")
        self.assertIn(('"name"\t\t"%s"' % PROTON).encode(), slurp(self.vdf, "rb"))
        self.assertIn('Make %s Steam\'s default Proton? Recommended for most games. [Y/n]' % PROTON, r.stdout)
        self.assertEqual(self.leftovers(), [])
        config, again = slurp(self.vdf, "rb"), self.ok("--yes")
        self.assertNotIn("default Proton?", again.stdout)
        self.assertNotIn("SD card, for", again.stdout)
        self.assertEqual(slurp(self.vdf, "rb"), config)
        self.ok("--uninstall", "--yes")
        after = self.state()
        kept = {f for f in after if f not in before}
        self.assertEqual([f for f in kept if "/.local/share/norn/backups/" not in f], [])
        self.assertEqual(after[self.vdf], VDF)
        self.assertFalse(os.path.exists(self.p("/var/lib/norn-app")))

    def test_the_installed_copy_answers_proton_commands(self):
        self.ok("--yes", "--no-proton")
        copy = slurp(self.p("/var/lib/norn-app/deck-install.sh"))
        self.assertFalse(json.loads(self.ok("proton", "status", "--json", text=copy).stdout)["installed"])
        self.ok("proton", "install", text=copy)
        self.ok("proton", "default", "--yes", text=copy)
        s = json.loads(self.ok("proton", "status", "--json", text=copy).stdout)
        self.assertEqual((s["installed"], s["is_default"], s["set_by_norn"]), (True, True, True))
        self.ok("proton", "undo", "--yes", text=copy)
        self.assertEqual(slurp(self.vdf, "rb"), VDF)

    def test_dry_run_changes_nothing(self):
        before = self.state()
        r = self.ok("--dry-run")
        self.assertIn("would install %s" % self.p("/etc/norn.conf"), r.stdout)
        self.assertIn("would install %s" % self.h(".local/bin/norn-run"), r.stdout)
        self.assertIn("would download", r.stdout)
        self.assertEqual(self.state(), before)
        self.assertNotIn("sudo", self.log())
        self.ok("--yes")
        before = self.state()
        self.assertIn("would remove", self.ok("--uninstall", "--dry-run").stdout)
        self.assertEqual(self.state(), before)

    def test_every_interruption_point_is_repaired_by_a_rerun(self):
        for point in ("downloaded", "root-record", "root-file", "root-files", "root-conf", "root-done", "user-record",
                      "user-file", "user-files", "user-done", "proton-unpacked", "steam-stopped"):
            with self.subTest(point):
                if point != "downloaded":
                    self.tearDown()
                    self.setUp()
                self.process(100, "steam")
                spit(self.t + "/gaming", "")
                r = self.run_script("--yes", NORN_STOP_AT=point)
                self.assertNotEqual(r.returncode, 0, point)
                self.assertEqual(self.leftovers(), [], point)
                self.assertTrue(os.path.exists(self.t + "/proc/100"), "Steam left stopped after " + point)
                self.ok("--yes")
                self.assert_installed()
                self.assertIn(PROTON.encode(), slurp(self.vdf, "rb"))
                self.ok("--uninstall", "--yes")
                self.assertFalse(os.path.exists(self.p("/var/lib/norn-app")), point)
                self.assertFalse(os.path.exists(self.h(".local/bin/norn-run")), point)

    def test_interrupted_install_can_be_uninstalled(self):
        for point in ("root-file", "user-file"):
            self.run_script("--yes", "--no-proton", NORN_STOP_AT=point)
            self.ok("--uninstall", "--yes")
            self.assertEqual([f for f in self.state() if "norn" in f and "/.local/share/norn/" not in f], [], point)

    def test_update_takes_the_newest_release_and_keeps_answers(self):
        self.ok(answers="n\nn\ny\ny\ny\n")
        self.assertIn("SD_READAHEAD=off\nSD_WRITE_LIMIT=on\nSD_PRELOAD=on", self.conf())
        r = self.ok("update", "--yes")
        self.assertEqual(slurp(self.p("/var/lib/norn-app/norn")), "# %s\nv2\n" % MARK)
        self.assertIn('NORN_VERSION="%s"' % NEXT, slurp(self.p("/var/lib/norn-app/deck-install.sh")))
        self.assertNotIn("default Proton?", r.stdout)
        self.assertNotIn("SD card, for", r.stdout)
        self.assertIn("SD_READAHEAD=off\nSD_WRITE_LIMIT=on\nSD_PRELOAD=on", self.conf())
        self.assertEqual(slurp(self.vdf, "rb"), VDF)

    def test_a_new_question_is_asked_once(self):
        self.ok("--yes", "--no-proton")
        f = self.h(".local/share/norn/deck-answers")
        spit(f, slurp(f).replace("SD_PRELOAD=off\n", ""))
        r = self.ok("update", "--version", VERSION, answers="y\ny\n")
        self.assertIn("Preload SD card games", r.stderr)
        self.assertNotIn("Read further ahead", r.stderr)
        self.assertNotIn("default Proton", r.stderr)
        self.assertIn("SD_PRELOAD=on", self.conf())

    def test_a_hand_edited_conf_is_kept(self):
        self.ok("--yes", "--no-proton")
        conf = self.conf().replace("CORE_SPLIT=off", "CORE_SPLIT=on").replace("SD_READAHEAD=on", "SD_READAHEAD=off")
        spit(self.p("/etc/norn.conf"), conf)
        r = self.ok("update", "--yes")
        self.assertIn("kept your", r.stdout)
        self.assertEqual(self.conf(), conf)
        self.ok("--yes", "--no-sd", "--version", VERSION)
        self.assertEqual(self.conf(), conf.replace("=on", "=off").replace("CORE_SPLIT=off", "CORE_SPLIT=on"))
        self.ok("--uninstall", "--yes")
        self.assertIn("CORE_SPLIT=on", self.conf())

    def test_no_sd_and_answering_no_at_the_end(self):
        before = self.state()
        r = self.run_script(answers="y\ny\ny\ny\nn\n")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.state(), before)
        self.assertNotIn("sudo /bin/bash", self.log())
        self.ok("--yes", "--no-sd", "--no-proton")
        self.assertIn("SD_READAHEAD=off\nSD_WRITE_LIMIT=off\nSD_PRELOAD=off", self.conf())
        self.assertFalse(os.path.exists(self.steam + "/compatibilitytools.d"))
        self.assertIn("proton=skip", self.answers_file())

    def test_foreign_files_are_left_alone(self):
        for f in (self.h(".local/bin/norn-run"), self.p("/etc/norn.conf")):
            spit(f, "mine\n")
        os.makedirs(self.steam + "/compatibilitytools.d/" + PROTON)
        spit(self.steam + "/compatibilitytools.d/%s/compatibilitytool.vdf" % PROTON, "mine")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("was not written by Norn", r.stderr)
        self.assertIn("was not installed by Norn", r.stdout)
        self.run_script("--uninstall", "--yes")
        for f in (self.h(".local/bin/norn-run"), self.p("/etc/norn.conf")):
            self.assertEqual(slurp(f), "mine\n")
        self.assertEqual(slurp(self.steam + "/compatibilitytools.d/%s/compatibilitytool.vdf" % PROTON), "mine")

    def test_norn_run_stays_while_launch_options_name_it(self):
        self.ok("--yes", "--no-proton")
        spit(self.steam + "/userdata/1/config/localconfig.vdf", '"x" "norn-run %command%"')
        self.ok("--uninstall", "--yes")
        self.assertEqual(slurp(self.h(".local/bin/norn-run")), '#!/bin/sh\n# %s\nexec "$@"\n' % MARK)


class Refusals(Base):
    def refused(self, text, *args, **kw):
        before = self.state()
        r = self.run_script(*args, **kw)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(text, r.stderr)
        self.assertEqual(self.state(), before)
        self.assertNotIn("sudo /bin/bash", self.log())

    def test_truncated_script_does_nothing(self):
        text = slurp(SCRIPT)
        last = text.rindex("{ main")
        before = self.state()
        for cut in [len(text) // 9 * i for i in range(1, 9)] + [last + n for n in range(0, len('{ main "$@"; exit; '))]:
            self.run_script("--uninstall", "--yes", text=text[:cut])
        self.assertEqual((self.state(), self.log()), (before, ""))

    def test_no_terminal(self):
        self.refused(NO_SUCH)

    def test_no_password(self):
        spit(self.t + "/needpw", "")
        self.refused("passwd", "--yes", PW_STATE="NP")

    def test_low_space(self):
        self.refused("MB missing", "--yes", HOME_KB="2000000")
        self.refused("/var", "--yes", VAR_KB="1000")

    def test_wrong_system(self):
        for text, want in (('ID=arch\nVERSION_ID=3.9\n', "SteamOS only"), ('ID=steamos\nVERSION_ID=3.7.1\n', "3.9 or later")):
            spit(self.p("/etc/os-release"), text)
            self.refused(want, "--yes")

    def test_another_installation(self):
        spit(self.p("/usr/local/sbin/norn"), "x")
        self.refused("another Norn installation", "--yes")

    def test_bad_checksum(self):
        with open("%s/www/v%s/norn-deck-%s.tar.gz" % (self.t, VERSION, VERSION), "ab") as f:
            f.write(b"x")
        self.refused("checksum", "--yes")
        self.assertEqual(self.leftovers(), [])

    def test_bad_proton_checksum(self):
        with open("%s/www/%s/%s.tar.gz" % (self.t, PROTON, PROTON), "ab") as f:
            f.write(b"x")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("checksum", r.stderr)
        self.assertFalse(os.path.exists(self.steam + "/compatibilitytools.d/" + PROTON))
        self.assertEqual(slurp(self.vdf, "rb"), VDF)

    def release(self, members):
        d = "%s/www/v%s/" % (self.t, VERSION)
        name = "norn-deck-%s.tar.gz" % VERSION
        with tarfile.open(d + name, "w:gz") as t:
            for n, data, kind in members:
                m = tarfile.TarInfo(n)
                m.type, m.size, m.linkname = kind, len(data), "/etc/passwd"
                t.addfile(m, io.BytesIO(data))
        spit(d + "SHA256SUMS", "%s  %s\n" % (hashlib.sha256(slurp(d + name, "rb")).hexdigest(), name))

    def test_hostile_release_files(self):
        F = tarfile.REGTYPE
        base = [("src/" + m, b"# " + MARK.encode(), F) for m in ("norn_proton.py", "norn_steamopts.py", "norn_common.py")]
        base.append(("deck/deck-install.sh", b"# " + MARK.encode(), F))
        for entry in (("../evil", b"x", F), ("/etc/evil", b"x", F), ("link", b"", tarfile.SYMTYPE),
                      ("hard", b"", tarfile.LNKTYPE), ("dev", b"", tarfile.CHRTYPE)):
            with self.subTest(entry[0]):
                self.release(base + [("deck/MANIFEST", b"", F), entry])
                r = self.run_script("--yes", "--no-proton")
                self.assertIn("unsafe entry", r.stderr)
                self.assertFalse(os.path.exists(self.p("/var/lib/norn-app/installed")))
        for line in ("a\t/etc/passwd\t644\troot", "a\t/etc/systemd/system/norn/../sshd.service\t644\troot",
                     "a\t/var/lib/norn-app/x\t4755\troot", "a\t~/.bashrc\t644\tuser", "a\t~/.local/bin/norn-x\t755\troot"):
            with self.subTest(line):
                self.release(base + [("deck/MANIFEST", line.encode(), F), ("a", b"# " + MARK.encode(), F)])
                r = self.run_script("--yes", "--no-proton")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("not allowed", r.stderr)
                self.assertFalse(os.path.exists(self.p("/var/lib/norn-app/installed")))


class Proton(Base):
    def install(self, *args, **kw):
        self.ok("--yes", *args, **kw)

    def test_the_entry_is_made_when_absent_and_undo_removes_it(self):
        plain = VDF[:VDF.index(b'\t\t\t\t"CompatToolMapping"')] + VDF[VDF.index(b'\t\t\t\t"Other"'):]
        spit(self.vdf, plain)
        self.install()
        got = slurp(self.vdf, "rb")
        self.assertIn(b'"CompatToolMapping"\r\n', got)
        self.assertIn(b'"priority"\t\t"75"\r\n', got)
        self.ok("proton", "undo", "--yes")
        self.assertEqual(slurp(self.vdf, "rb"), plain)

    def test_a_default_the_user_changed_since_is_left(self):
        self.install()
        changed = slurp(self.vdf, "rb").replace(PROTON.encode(), b"proton_experimental")
        spit(self.vdf, changed)
        self.assertIn("changed since", self.ok("proton", "undo", "--yes").stdout)
        self.assertEqual(slurp(self.vdf, "rb"), changed)
        self.ok("--uninstall", "--yes")
        self.assertEqual(slurp(self.vdf, "rb"), changed)
        self.assertFalse(os.path.exists(self.steam + "/compatibilitytools.d/" + PROTON))

    def test_steam_in_gaming_mode_is_stopped_and_started(self):
        self.process(100, "steam")
        spit(self.t + "/gaming", "")
        r = self.ok(answers="y\nn\nn\nn\ny\n")
        self.assertIn("Steam is stopped and started again", r.stdout)
        log = self.log()
        self.assertLess(log.index("--user stop steam-launcher"), log.index("--user start steam-launcher"))
        self.assertIn(PROTON.encode(), slurp(self.vdf, "rb"))

    def test_steam_open_in_desktop_mode_is_not_touched(self):
        self.process(100, "steam")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Steam is still running", r.stderr)
        self.assertEqual(slurp(self.vdf, "rb"), VDF)
        self.assertNotIn("stop steam-launcher", self.log())

    def test_a_running_game_is_never_stopped(self):
        self.process(100, "steam")
        self.process(101, "reaper")
        spit(self.t + "/gaming", "")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a game is running", r.stderr)
        self.assertEqual(slurp(self.vdf, "rb"), VDF)
        self.assertNotIn("stop steam-launcher", self.log())
        self.assert_installed()


class Build(Base):
    def test_same_commit_same_bytes_and_missing_files_fail(self):
        a, b = self.t + "/a", self.t + "/b"
        for d in (a, b):
            os.makedirs(d)
            spit(d + "/SHA256SUMS", "00  other.deb\n")
            subprocess.run(["bash", self.repo + "/packaging/build-deck.sh", d], check=True, capture_output=True)
        self.assertEqual(len(snapshot(a)), 3)
        self.assertEqual(list(sorted(snapshot(a).values())), list(sorted(snapshot(b).values())))
        self.assertIn("other.deb", slurp(a + "/SHA256SUMS"))
        repo = self.t + "/repo"
        shutil.copytree(self.repo, repo)
        with open(repo + "/deck/MANIFEST", "a") as f:
            f.write("gone\t/var/lib/norn-app/gone\t644\troot\n")
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qam", "x"],
                       env=env, check=True)
        r = subprocess.run(["bash", repo + "/packaging/build-deck.sh", a], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("gone", r.stderr)

    def test_the_script_has_the_version(self):
        self.assertIn('\nNORN_VERSION="%s"\n' % VERSION, slurp(SCRIPT))
        self.assertIn("releases/download/v%s/deck-install.sh" % VERSION, slurp(os.path.join(_path.ROOT, "README.md")))


if __name__ == "__main__":
    unittest.main()
