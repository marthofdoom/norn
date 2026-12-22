"""deck/deck-install.sh against a fake SteamOS root (ROOT_PREFIX), a temp HOME and stubbed sudo, systemctl, curl, df and
passwd on PATH; the release files come from packaging/build-deck.sh run on a small fixture repository."""
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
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
         ("root/norn.policy", "/etc/polkit-1/actions/io.github.marthofdoom.norn.policy", "644", "root"),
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


def build_proton(www, name=PROTON):
    d = "%s/%s" % (www, name)
    os.makedirs(d)
    PROTON_ = name
    with tarfile.open("%s/%s.tar.gz" % (d, name), "w:gz") as t:
        def add(name, data=b"", **kw):
            m = tarfile.TarInfo(name)
            m.size, m.mode = len(data), 0o755
            for k, v in kw.items():
                setattr(m, k, v)
            t.addfile(m, io.BytesIO(data))
        add(PROTON_, type=tarfile.DIRTYPE)
        add(PROTON_ + "/compatibilitytool.vdf",
            ('"compatibilitytools" { "compat_tools" { "%s" { "install_path" "." } } }' % PROTON_).encode())
        add(PROTON_ + "/proton", b"#!/bin/sh\n")
        add(PROTON_ + "/link", type=tarfile.SYMTYPE, linkname="proton")
    spit("%s/%s.sha512sum" % (d, PROTON_),
         "%s  %s.tar.gz\n" % (hashlib.sha512(slurp("%s/%s.tar.gz" % (d, PROTON_), "rb")).hexdigest(), PROTON_))


STUBS = {
    "sudo": """if [ "$1" = -n ]; then [ -e "$T/needpw" ] && exit 1; exit 0; fi
[ -e "$T/sudofail" ] && exit 1
exec "$@\"""",
    # Gaming Mode's Steam: active while $T/gaming and its process exist. The session "upholds" it: a stop without a mask
    # starts it again at once.
    "systemctl": """up() { mkdir -p "$T/proc/100" "$T/proc/999999000"; echo steam > "$T/proc/100/comm"
     echo "0::/user.slice/app.slice/steam-launcher.service" > "$T/proc/999999000/cgroup"; }
case "$*" in
"--user is-active --quiet gamescope-session.target") [ -e "$T/gaming" ]; exit ;;
*"-p ActiveState "*) if [ -e "$T/gaming" ] && [ -e "$T/proc/100" ]; then echo active; else echo inactive; fi ;;
*"-p ActiveEnterTimestampMonotonic "*) echo "${ENTER_US:-0}" ;;
*"-p MainPID "*) echo 999999000 ;;
"--user mask --runtime steam-launcher.service") : > "$T/masked" ;;
"--user unmask --runtime steam-launcher.service") rm -f "$T/masked"; [ ! -e "$T/signal" ] || kill -TERM $PPID ;;
"--user stop steam-launcher.service") rm -rf "$T/proc/100"; [ -e "$T/masked" ] || up ;;
"--user start steam-launcher.service") [ -e "$T/masked" ] || [ -e "$T/startfail" ] && exit 1; up ;;
esac
exit 0""",
    "curl": """out=; while [ $# -gt 1 ]; do [ "$1" = -o ] && out=$2; shift; done
case $1 in
https://api.github.com/*) f=releases.json ;;
https://github.com/*/releases/download/*) f=${1#*/releases/download/} ;;
*) exit 2 ;;
esac
if [ -n "$out" ]; then cp "$T/www/$f" "$out"; else cat "$T/www/$f"; fi || exit
[ -z "$out" ] || [ ! -e "$T/curlhook" ] || . "$T/curlhook\"""",
    "df": 'echo head; case "$2" in */var) a=${VAR_KB:-9000000} ;; *) a=${HOME_KB:-90000000} ;; esac; echo "x 1 1 $a 1% /"',
    "passwd": 'echo "deck ${PW_STATE:-P} 2023-11-17 0 99999 7 -1"',
    "sleep": ":",
    # Steam's own process (the child of the service's main one): TERM ends it
    "pgrep": 'echo 999999001',
    "kill": '[ "$*" != "-TERM 999999001" ] || [ -e "$T/deaf" ] || rm -rf "$T/proc/100"',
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
        os.makedirs(t + "/proc/999999000")
        spit(t + "/proc/999999000/cgroup", "0::/user.slice/app.slice/steam-launcher.service\n")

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
        self.assertIn('Make %s Steam\'s default Proton? Recommended for most games (about 500 MB download). [Y/n]' % PROTON, r.stdout)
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
                      "user-file", "user-files", "user-done", "proton-unpacked", "steam-masked", "steam-stopped"):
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
                self.assertFalse(os.path.exists(self.t + "/masked"), "Steam left masked after " + point)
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
            left = [os.path.relpath(f, self.t) for f in self.state()]
            self.assertEqual([f for f in left if "norn" in f and "/.local/share/norn/" not in f], [], point)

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
        self.assertLess(log.index("kill -TERM"), log.index("--user start steam-launcher"))
        self.assertIn(PROTON.encode(), slurp(self.vdf, "rb"))

    def test_steam_open_in_desktop_mode_is_not_touched(self):
        self.process(100, "steam")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Steam is still running", r.stderr)
        self.assertEqual(slurp(self.vdf, "rb"), VDF)
        self.assertNotIn("kill -TERM", self.log())

    def test_a_running_game_is_never_stopped(self):
        self.process(100, "steam")
        self.process(101, "reaper")
        spit(self.t + "/gaming", "")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a game is running", r.stderr)
        self.assertEqual(slurp(self.vdf, "rb"), VDF)
        self.assertNotIn("kill -TERM", self.log())
        self.assert_installed()


REAL_DESTINATIONS = [
    "/var/lib/norn-app/norn", "/var/lib/norn-app/norn-watch.py", "/var/lib/norn-app/norn_cli.py",
    "/etc/systemd/system/norn@.service", "/etc/systemd/system/norn-control.service",
    "/etc/dbus-1/system.d/io.github.marthofdoom.norn.Control.conf",
    "/etc/dbus-1/system-services/io.github.marthofdoom.norn.Control.service",
    "/etc/polkit-1/actions/io.github.marthofdoom.norn.policy", "/etc/polkit-1/rules.d/io.github.marthofdoom.norn.rules",
    "/etc/norn.conf", "/etc/atomic-update.conf.d/norn.conf", "~/.config/systemd/user/norn-watch.service",
    "~/.local/bin/norn", "~/.local/bin/norn-run"]


class Review(Base):
    def craft(self, lines, ver=VERSION):
        """A release with these (destination, contents) files."""
        d = "%s/www/v%s/" % (self.t, ver)
        name = "norn-deck-%s.tar.gz" % ver
        files = {"src/" + m: "# " + MARK for m in ("norn_common.py", "norn_steamopts.py", "norn_proton.py")}
        for m in ("norn_common.py", "norn_steamopts.py", "norn_proton.py"):
            files["src/" + m] = slurp(os.path.join(_path.ROOT, "src", m))
        files["deck/deck-install.sh"] = slurp(SCRIPT)
        manifest = ""
        for i, dest in enumerate(lines):
            files["f%d" % i] = "# %s\n" % MARK
            manifest += "f%d\t%s\t0644\t%s\n" % (i, dest, "user" if dest.startswith("~") else "root")
        files["deck/MANIFEST"] = manifest
        with tarfile.open(d + name, "w:gz") as t:
            for n, text in files.items():
                m = tarfile.TarInfo(n)
                data = text.encode()
                m.size = len(data)
                t.addfile(m, io.BytesIO(data))
        spit(d + "SHA256SUMS", "%s  %s\n" % (hashlib.sha256(slurp(d + name, "rb")).hexdigest(), name))

    def test_the_real_destinations_are_accepted(self):
        dests = list(REAL_DESTINATIONS)
        real = os.path.join(_path.ROOT, "deck", "MANIFEST")
        if os.path.exists(real):
            dests += [x.split("\t")[1] for x in slurp(real).splitlines() if x.count("\t") == 3 and x[0] != "#"]
        self.craft(sorted(set(dests)))
        self.ok("--yes", "--no-proton")

    def test_other_names_in_shared_folders_are_refused(self):
        for dest in ("/etc/dbus-1/system.d/evil.conf", "/etc/dbus-1/system-services/org.x.service",
                     "/etc/polkit-1/rules.d/00-all.rules", "/etc/polkit-1/localauthority/io.github.marthofdoom.norn.pkla"):
            with self.subTest(dest):
                self.craft([dest])
                self.assertIn("not allowed", self.run_script("--yes", "--no-proton").stderr)

    def test_made_folders_are_removed_and_existing_ones_keep_their_mode(self):
        os.makedirs(self.p("/etc/dbus-1"))
        os.chmod(self.p("/etc/dbus-1"), 0o700)
        self.ok("--yes", "--no-proton")
        for d in ("/etc/polkit-1", "/etc/polkit-1/actions", "/etc/dbus-1/system.d"):
            self.assertEqual(os.stat(self.p(d)).st_mode & 0o7777, 0o755, d)
        self.ok("--uninstall", "--yes")
        self.assertFalse(os.path.exists(self.p("/etc/polkit-1")))
        self.assertFalse(os.path.exists(self.p("/etc/dbus-1/system.d")))
        self.assertEqual(os.stat(self.p("/etc/dbus-1")).st_mode & 0o7777, 0o700)

    def test_steam_stays_stopped_until_the_change_is_made(self):
        self.process(100, "steam")
        spit(self.t + "/gaming", "")
        self.ok("--yes", ENTER_US=str(int((time.monotonic() - 10) * 1e6)))     # started 10 s ago
        log = self.log()
        self.assertRegex(log, r"sleep 5[0-5]\n")
        order = [log.index("sleep 5"), log.index("--user mask --runtime"), log.index("kill -TERM 999999001"),
                 log.index("--user unmask --runtime"), log.index("--user start steam")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(log.count("kill -TERM"), 1)
        self.assertNotIn("--user stop steam", log)
        self.assertIn(PROTON.encode(), slurp(self.vdf, "rb"))
        self.assertFalse(os.path.exists(self.t + "/masked"))

    def test_the_unit_is_stopped_only_when_steam_does_not_exit(self):
        self.process(100, "steam")
        spit(self.t + "/gaming", "")
        spit(self.t + "/deaf", "")
        self.ok("--yes")
        log = self.log()
        self.assertLess(log.index("kill -TERM 999999001"), log.index("--user stop steam-launcher"))
        self.assertEqual(log.count("sleep 1\n"), 60)

    def test_a_signal_during_the_restart_does_not_leave_steam_stopped(self):
        self.process(100, "steam")
        spit(self.t + "/gaming", "")
        spit(self.t + "/signal", "")
        self.run_script("--yes")
        self.assertTrue(os.path.exists(self.t + "/proc/100"))
        self.assertIn("--user start steam-launcher", self.log())

    def test_update_runs_the_text_it_checked_not_a_file(self):
        self.ok("--yes", "--no-proton")
        spit(self.t + "/stub/sha256sum", '#!/bin/sh\nPATH=/usr/bin:/bin sha256sum "$@" || exit\n'
             'case $1 in */deck-install.sh) echo "echo CHANGED; exit 0" > "$1" ;; esac\n', 0o755)
        r = self.ok("update", "--yes")
        self.assertNotIn("CHANGED", r.stdout)
        self.assertIn("Norn %s is installed" % NEXT, r.stdout)
        with open("%s/www/v%s/deck-install.sh" % (self.t, NEXT), "a") as f:
            f.write("\n")
        self.assertIn("checksum of deck-install.sh", self.run_script("update", "--yes").stderr)
        self.assertLess(os.path.getsize(SCRIPT), 120000)          # it has to fit in one argument of bash -c

    def test_a_kept_conf_is_not_a_leftover(self):
        self.ok("--yes", "--no-proton")
        spit(self.p("/etc/norn.conf"), self.conf() + "# edited\n")
        self.ok("--uninstall", "--yes")
        spit(self.t + "/log", "")
        r = self.ok("--uninstall", "--yes")
        self.assertNotIn("is gone", r.stderr)
        self.assertNotIn("sudo /bin/bash", self.log())

    def test_a_locked_marker_belongs_to_a_run_at_work(self):
        marker = self.h(".local/share/norn/deck-steam-masked")
        spit(marker, "")
        spit(self.t + "/masked", "")
        with open(marker) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.run_script("proton", "status")
        self.assertTrue(os.path.exists(self.t + "/masked"))

    def test_a_leftover_mask_is_cleared_though_its_process_number_is_in_use(self):
        spit(self.h(".local/share/norn/deck-steam-masked"), "%d\n" % os.getpid())
        spit(self.t + "/masked", "")
        self.run_script("proton", "status")
        self.assertFalse(os.path.exists(self.t + "/masked"))

    def test_a_leftover_mask_is_cleared(self):
        spit(self.h(".local/share/norn/deck-steam-masked"), "999999999\n")
        spit(self.t + "/masked", "")
        spit(self.t + "/gaming", "")
        self.run_script("proton", "status")
        self.assertFalse(os.path.exists(self.t + "/masked"))
        self.assertIn("--user start steam-launcher", self.log())

    def test_a_failed_start_is_not_called_success(self):
        self.process(100, "steam")
        spit(self.t + "/gaming", "")
        spit(self.t + "/startfail", "")
        r = self.run_script("--yes")
        self.assertEqual(r.returncode, 1)
        self.assertIn("could NOT be started", r.stderr)
        self.assertNotIn("Steam was started again", r.stdout)

    def test_config_is_not_written_while_the_service_runs(self):
        import norn_proton as np
        spit(self.steam + "/compatibilitytools.d/T/compatibilitytool.vdf", "")
        p = np.Proton(self.home, proc=self.t + "/proc")
        real = np.unit_state
        self.addCleanup(setattr, np, "unit_state", real)
        for states in (["active"], ["inactive", "activating"]):       # at the start; just before the rename
            answers = list(states)
            np.unit_state = lambda: answers.pop(0) if len(answers) > 1 else answers[0]
            with self.assertRaises(np.so.Refused):
                p.set_default("T")
            self.assertEqual(slurp(self.vdf, "rb"), VDF)

    def test_desktop_steam_is_asked_for_before_install_now_and_never_with_yes(self):
        self.process(100, "steam")
        r = self.ok(answers="y\nn\nn\nn\ns\ny\n")
        self.assertLess(r.stderr.index("Quit Steam"), r.stderr.index("Install now?"))
        self.assertEqual(r.stderr.count("Quit Steam"), 1)
        r = self.run_script("--yes", "--version", VERSION, answers="\n\n")
        self.assertNotIn("Quit Steam", r.stderr)

    def test_yes_in_desktop_mode_finishes_without_prompting(self):
        self.process(100, "steam")
        r = self.run_script("--yes", answers="s\n")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Quit Steam", r.stderr)
        self.assertIn("proton default", r.stderr)
        self.assert_installed()

    def test_a_checksum_file_changed_on_disk_is_not_believed(self):
        evil = "%s/evil.tar.gz" % self.t
        spit(evil, b"not the release")
        spit(self.t + "/curlhook", 'case $out in *norn-deck-*) cp "$T/evil.tar.gz" "$out"; '
             '(cd "$(dirname "$out")" && sha256sum "$(basename "$out")" > SHA256SUMS) ;; esac\n')
        r = self.run_script("--yes", "--no-proton")
        self.assertIn("checksum", r.stderr)
        self.assertNotIn("sudo /bin/bash", self.log())

    def test_a_download_that_is_a_link_is_refused(self):
        spit(self.t + "/curlhook", 'case $out in *norn-deck-*) mv "$out" "$T/real"; ln -s "$T/real" "$out" ;; esac\n')
        r = self.run_script("--yes", "--no-proton")
        self.assertIn("not a regular file", r.stderr)
        self.assertNotIn("sudo /bin/bash", self.log())

    def test_uninstall_without_the_list_of_files(self):
        self.ok("--yes", "--no-proton")
        shutil.rmtree(self.p("/var/lib/norn-app"))
        spit(self.t + "/log", "")
        r = self.ok("--uninstall", "--yes")
        self.assertIn("is gone", r.stderr)
        for d in ("/etc/systemd/system/norn@.service", "/etc/systemd/system/norn-control.service",
                  "/etc/polkit-1/actions/io.github.marthofdoom.norn.policy"):
            self.assertFalse(os.path.exists(self.p(d)), d)
        self.assertTrue(os.path.exists(self.p("/etc/norn.conf")))
        self.assertIn("systemctl disable --now norn@%d.service" % os.getuid(), self.log())
        self.assertIn("systemctl disable --now norn-control.service", self.log())

    def test_units_no_longer_shipped_are_disabled_first(self):
        self.ok("--yes", "--no-proton")
        spit(self.p("/etc/systemd/system/multi-user.target.wants/norn@1234.service"), "")
        spit(self.t + "/log", "")
        self.craft(["/var/lib/norn-app/norn"])
        self.run_script("--yes", "--no-proton")        # exits 1: this release has no norn@ unit to start
        for call in ("systemctl disable --now norn-control.service", "systemctl disable --now norn@1234.service",
                     "systemctl --user disable --now norn-watch.service"):
            self.assertIn(call, self.log())
        self.assertFalse(os.path.exists(self.p("/etc/systemd/system/norn-control.service")))

    def test_uninstall_says_when_proton_stays(self):
        self.ok("--yes")
        r = self.ok("--uninstall", "--yes", "--no-proton")
        self.assertIn("Proton stays (--no-proton)", r.stdout)
        self.assertIn(PROTON, r.stdout)
        r = self.ok("--uninstall", "--yes")
        self.assertIn("so Proton stays", r.stderr)

    def test_answering_no_downloads_no_proton_and_update_does_not_either(self):
        r = self.ok(answers="n\nn\nn\nn\ny\n")
        self.assertIn("(about 500 MB download). [Y/n]", r.stderr)
        self.assertIn("norn proton install", r.stdout)
        self.ok("update", "--yes")
        self.assertFalse(os.path.exists(self.steam + "/compatibilitytools.d"))
        self.assertNotIn(PROTON + ".tar.gz", self.log())

    def test_an_update_removes_older_unused_builds(self):
        self.ok("--yes")
        tools = self.steam + "/compatibilitytools.d/"
        for name in ("old-used", "old-unused"):
            spit(tools + name + "/." + MARK, MARK)
        spit(self.vdf, slurp(self.vdf, "rb").replace(b"proton_8", b"old-used"))
        build_proton(self.t + "/www", "NEW-1")
        newer = slurp(SCRIPT).replace('PROTON_NAME="%s"' % PROTON, 'PROTON_NAME="NEW-1"')
        self.ok("--yes", text=newer)
        self.assertIn(b"NEW-1", slurp(self.vdf, "rb"))
        self.assertEqual(sorted(os.listdir(tools)), ["NEW-1", "old-used"])

    def test_curl_limits_and_progress(self):
        self.ok("--yes")
        calls = [x for x in self.log().splitlines() if x.startswith("curl ")]
        for c in calls:
            self.assertIn("--connect-timeout 20 --speed-limit 1000 --speed-time 60", c)
        self.assertEqual(sum("--progress-bar" in c for c in calls), 1)


class OwnProton(Base):
    """Installed games that do not follow the default are listed, never changed."""

    def games(self):
        spit(self.steam + "/steamapps/appmanifest_10.acf", '"AppState"\n{\n "appid" "10"\n "name" "Ten"\n}\n')
        entries = b""
        for app, tool in (("20", "proton_7"), ("3000000001", "proton_9"), ("3000000002", ""), ("30", "")):
            entries += ('\t\t\t\t\t"%s"\r\n\t\t\t\t\t{\r\n\t\t\t\t\t\t"name"\t\t"%s"\r\n\t\t\t\t\t}\r\n'
                        % (app, tool)).encode()
        end = b'\t\t\t\t}\r\n\t\t\t\t"Other"'
        spit(self.vdf, VDF.replace(end, entries + end))
        return slurp(self.vdf, "rb")

    def test_in_the_summary_and_in_proton_status(self):
        self.games()
        r = self.ok("--yes")
        self.assertIn("which do not follow the default (not changed):\n  Ten: proton_8\n"
                      "Non-Steam entries with their own Proton setting: 1\n", r.stdout)
        self.assertNotIn("proton_7", r.stdout)                  # not installed
        self.assertIn(b"proton_8", slurp(self.vdf, "rb"))
        copy = slurp(self.p("/var/lib/norn-app/deck-install.sh"))
        self.assertIn("Ten: proton_8", self.ok("proton", "status", text=copy).stdout)
        s = json.loads(self.ok("proton", "status", "--json", text=copy).stdout)
        self.assertEqual((s["own_games"], s["own_non_steam"]),
                         ([{"appid": "10", "name": "Ten", "proton": "proton_8"}], 1))

    def test_a_long_list_is_shortened_and_cleaned(self):
        import norn_proton as np
        games = [{"appid": str(n), "name": "G%d" % n, "proton": "p"} for n in range(20)]
        lines = np.own_lines(games, 0)
        self.assertEqual((len(lines), lines[-1].split(" (")[0]), (17, "  and 5 more"))
        self.games()
        spit(self.steam + "/steamapps/appmanifest_10.acf",
             '"AppState"\n{\n "appid" "10"\n "name" "T\x1b[31me\x07n\u202e"\n}\n')
        self.assertEqual(np.Proton(self.home).own_choices()[0][0]["name"], "T[31men")

    def test_nothing_to_list(self):
        r = self.ok("--yes")
        self.assertNotIn("own Proton", r.stdout)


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
