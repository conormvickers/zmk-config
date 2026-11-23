"""Build ZMK firmware locally for every target in build.yaml.

Usage (from repo root):
    .\build.cmd                 # build all targets
    .\build.cmd left dongle     # build targets whose shield contains these words
    .\build.cmd -p              # pristine (clean) rebuild
    .\build.cmd -l              # list targets

Output .uf2 files are copied to ./firmware/
"""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
SDK = Path.home() / "zephyr-sdk-0.17.0"


def targets():
    with open(ROOT / "build.yaml") as f:
        data = yaml.safe_load(f) or {}
    out = []
    for t in data.get("include", []):
        board, shield = t["board"], t.get("shield", "")
        name = "-".join(x for x in [shield.replace(" ", "-"), board] if x)
        if t.get("artifact-name"):
            name = t["artifact-name"]
        out.append({**t, "name": name})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("filters", nargs="*", help="only build targets matching these words")
    ap.add_argument("-p", "--pristine", action="store_true", help="clean rebuild")
    ap.add_argument("-l", "--list", action="store_true", help="list targets and exit")
    args = ap.parse_args()

    ts = targets()
    if args.filters:
        ts = [t for t in ts if any(f in t["name"] for f in args.filters)]
    if args.list or not ts:
        for t in targets():
            print(t["name"])
        return 0 if args.list else 1

    env = os.environ.copy()
    env["ZEPHYR_TOOLCHAIN_VARIANT"] = "zephyr"
    env["ZEPHYR_SDK_INSTALL_DIR"] = str(SDK)
    env["PATH"] = str(ROOT / ".venv" / "Scripts") + os.pathsep + env["PATH"]

    fw = ROOT / "firmware"
    fw.mkdir(exist_ok=True)
    results = []
    for t in ts:
        print(f"\n=== Building {t['name']} ===", flush=True)
        cmd = ["west", "build", "-s", "zmk/app", "-b", t["board"], "-d", f"build/{t['name']}"]
        if args.pristine:
            cmd.append("-p")
        if t.get("snippet"):
            cmd += ["-S", t["snippet"]]
        cmd += ["--", f"-DZMK_CONFIG={(ROOT / 'config').as_posix()}"]
        if t.get("shield"):
            cmd.append(f"-DSHIELD={t['shield']}")
        if t.get("cmake-args"):
            cmd += t["cmake-args"].split()
        rc = subprocess.call(cmd, cwd=ROOT, env=env, shell=(os.name == "nt"))
        out = ROOT / "build" / t["name"] / "zephyr"
        img = next((out / n for n in ("zmk.uf2", "zmk.bin", "zmk.hex") if (out / n).exists()), None)
        if rc == 0 and img:
            dest = fw / f"{t['name']}{img.suffix}"
            shutil.copy2(img, dest)
            results.append((t["name"], f"OK -> {dest.relative_to(ROOT)}"))
        else:
            results.append((t["name"], "FAILED"))

    print("\n=== Summary ===")
    for name, status in results:
        print(f"  {name:40s} {status}")
    return 0 if all(s != "FAILED" for _, s in results) else 1


if __name__ == "__main__":
    sys.exit(main())
