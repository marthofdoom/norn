# norn-managed-file
"""Loads the modules the tools share with Norn by path, so they also work under python3 -I."""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def load(name, folder):
    sys.dont_write_bytecode = True          # run with sudo: leave no root-owned files behind
    if os.path.join(ROOT, "src") not in sys.path:
        sys.path.append(os.path.join(ROOT, "src"))
    if folder == "tools" and name == "frame_kernel":
        load("norn_framelog", "src")
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, folder, name + ".py"))
        mod = sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return sys.modules[name]
