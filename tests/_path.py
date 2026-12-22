import atexit
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

# Tests never read or write the real cache settings or profiles, and never start a cache process by accident:
# the settings say "off" unless a test of the cache itself says otherwise.
_iso = tempfile.mkdtemp(prefix="norn-test-")
atexit.register(shutil.rmtree, _iso, True)
with open(_iso + "/cache.json", "w") as _f:
    json.dump({"enabled": False}, _f)
os.environ["NORN_CACHE_CONFIG"] = _iso + "/cache.json"
os.environ["NORN_CACHE_DIR"] = _iso + "/cache"
os.environ["NORN_FRAMES_STATE"] = _iso + "/frames"
os.environ["NORN_WINE_FPS_DIR"] = _iso + "/wine-fps"
os.environ["NORN_TUNE_STATE"] = _iso + "/tune"
os.environ["NORN_TUNE_MODE"] = "off"       # a game in a watcher test is not tuned, whatever this PC has set
# never the real frame-time directory, and never the user's own launch settings
os.environ["PROTON_FRAMETIME_DIR"] = _iso + "/frametime"
os.environ["NORN_LAUNCH_CONFIG"] = _iso + "/launch.json"
os.environ["XDG_RUNTIME_DIR"] = _iso + "/run"
