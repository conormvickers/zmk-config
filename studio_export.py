"""Read the live keymap from the keyboard (via the ZMK Studio USB protocol)
and write it back into config/totem.keymap.

Usage (from repo root, with ZMK Studio web app CLOSED):
    .venv\\Scripts\\python studio_export.py            # auto-detect port, rewrite keymap
    .venv\\Scripts\\python studio_export.py --dry-run  # print the result, change nothing
    .venv\\Scripts\\python studio_export.py --port COM3

The keyboard must be unlocked for Studio (press your &studio_unlock key).
A raw JSON dump is always saved to build/studio_export.json.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import serial
from serial.tools import list_ports

ROOT = Path(__file__).resolve().parent
KEYMAP = ROOT / "config" / "totem.keymap"
PROTO_DIR = ROOT / "modules" / "msgs" / "zmk-studio-messages" / "proto"
GEN_DIR = ROOT / "build" / "studio_pb"
ZMK_INC = ROOT / "zmk" / "app" / "include"
ZMK_DTS = ROOT / "zmk" / "app" / "dts"
GCC = Path.home() / "zephyr-sdk-0.17.0" / "arm-zephyr-eabi" / "bin" / "arm-zephyr-eabi-gcc.exe"

SOF, ESC, EOF = 0xAB, 0xAC, 0xAD
ROW_SIZES = [10, 10, 12, 6]  # TOTEM layout
MODS = [(0x01, "LC"), (0x02, "LS"), (0x04, "LA"), (0x08, "LG"),
        (0x10, "RC"), (0x20, "RS"), (0x40, "RA"), (0x80, "RG")]


# ---------------------------------------------------------------- protobuf
def load_protos():
    GEN_DIR.mkdir(parents=True, exist_ok=True)
    if not (GEN_DIR / "studio_pb2.py").exists():
        from grpc_tools import protoc
        import grpc_tools
        protos = [p.as_posix() for p in (PROTO_DIR / "zmk").glob("*.proto")]
        inc = str(Path(grpc_tools.__file__).parent / "_proto")
        rc = protoc.main(["protoc", f"-I{(PROTO_DIR / 'zmk').as_posix()}", f"-I{inc}", f"--python_out={GEN_DIR}", *protos])
        if rc:
            sys.exit("protoc failed")
    sys.path.insert(0, str(GEN_DIR))
    import studio_pb2
    return studio_pb2


# ---------------------------------------------------------------- transport
class Studio:
    def __init__(self, port, pb):
        try:
            self.s = serial.Serial(port, 115200, timeout=0.5)
        except serial.SerialException as e:
            sys.exit(f"Can't open {port} ({e}).\n"
                     "Close/disconnect the ZMK Studio browser tab and try again.")
        self.pb = pb
        self.rid = 0
        self.buf = bytearray()

    def _frame(self, data):
        out = bytearray([SOF])
        for b in data:
            if b in (SOF, ESC, EOF):
                out.append(ESC)
            out.append(b)
        out.append(EOF)
        return bytes(out)

    def _read_frame(self, deadline):
        frame, in_frame, esc = bytearray(), False, False
        while time.time() < deadline:
            if not self.buf:
                self.buf.extend(self.s.read(256))
            while self.buf:
                b = self.buf.pop(0)
                if esc:
                    frame.append(b); esc = False
                elif b == SOF:
                    frame, in_frame = bytearray(), True
                elif not in_frame:
                    continue
                elif b == ESC:
                    esc = True
                elif b == EOF:
                    return bytes(frame)  # leftover bytes stay in self.buf
                else:
                    frame.append(b)
        raise TimeoutError("no response from keyboard (is ZMK Studio still open?)")

    def call(self, **subsystem):
        self.rid += 1
        req = self.pb.Request(request_id=self.rid, **subsystem)
        self.s.write(self._frame(req.SerializeToString()))
        deadline = time.time() + 5
        while True:
            resp = self.pb.Response()
            resp.ParseFromString(self._read_frame(deadline))
            if resp.WhichOneof("type") != "request_response":
                continue  # notification
            rr = resp.request_response
            if rr.request_id != self.rid:
                continue
            if rr.WhichOneof("subsystem") == "meta":
                raise RuntimeError(f"keyboard returned error: {rr.meta}")
            return rr


def find_port():
    for p in list_ports.comports():
        if p.vid == 0x1D50 and p.pid == 0x615E:
            return p.device
    sys.exit("Could not find a ZMK USB serial port. Is the dongle plugged in?")


# ---------------------------------------------------------------- name tables
def preamble():
    """The include/#define part of the user's keymap (so values like the
    custom pointing speeds resolve exactly as they did at build time)."""
    text = KEYMAP.read_text(encoding="utf-8")
    lines = [l for l in text.splitlines() if l.startswith("#") and ".dtsi" not in l]
    return "\n".join(lines) + "\n"


def value_names():
    """Map numeric value -> list of macro names, from ZMK dt-bindings headers."""
    hdr_dir = ZMK_INC / "dt-bindings" / "zmk"
    names = []
    for h in ["keys.h", "pointing.h", "bt.h", "outputs.h", "rgb.h", "ext_power.h", "backlight.h"]:
        p = hdr_dir / h
        if p.exists():
            for m in re.finditer(r"^#define\s+([A-Z][A-Z0-9_]*)\s+\S", p.read_text(), re.M):
                names.append((h, m.group(1)))
    src = preamble()
    for h in ["pointing.h", "bt.h", "outputs.h", "rgb.h", "ext_power.h", "backlight.h"]:
        src += f"#include <dt-bindings/zmk/{h}>\n"
    for i, (_, n) in enumerate(names):
        src += f"@@{i}@@ {n}\n"
    tmp = GEN_DIR / "names.c"
    tmp.write_text(src)
    out = subprocess.run([str(GCC), "-E", "-P", "-x", "c", f"-I{ZMK_INC}", f"-I{ZMK_DTS}", f"-I{ROOT / 'zephyr' / 'include'}", str(tmp)],
                         capture_output=True, text=True, check=True).stdout
    table = {}
    for m in re.finditer(r"@@(\d+)@@ (.*)", out):
        hdr, name = names[int(m.group(1))]
        expr = m.group(2).strip()
        if not expr or re.search(r"[A-Za-z_]", re.sub(r"0[xX][0-9a-fA-F]+", "", expr)):
            continue
        try:
            v = int(eval(expr, {"__builtins__": {}})) & 0xFFFFFFFF
        except Exception:
            continue
        table.setdefault(hdr, {}).setdefault(v, []).append(name)
    return table


def behavior_labels():
    """display-name (or node name) -> node label, from ZMK's behavior dtsi files."""
    labels = {}
    for f in list((ZMK_DTS / "behaviors").glob("*.dtsi")) + [KEYMAP]:
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r"(\w+)\s*:\s*([\w,-]+)\s*\{(.*?)\};", text, re.S):
            labels.setdefault(m.group(2), m.group(1))
            dn = re.search(r'display-name\s*=\s*"([^"]+)"', m.group(3))
            if dn:
                labels.setdefault(dn.group(1), m.group(1))
    return labels


# which header (and name prefix) holds the parameter names for each behavior
PARAM_NAMES = {
    "mkp": ("pointing.h", "MB"), "mmv": ("pointing.h", "MOVE_"), "msc": ("pointing.h", "SCRL_"),
    "bt": ("bt.h", "BT_"), "out": ("outputs.h", "OUT_"), "rgb_ug": ("rgb.h", "RGB_"),
    "ext_power": ("ext_power.h", "EP_"), "bl": ("backlight.h", "BL_"),
}


# ---------------------------------------------------------------- formatting
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-json", action="store_true",
                    help="use build/studio_export.json instead of reading the keyboard")
    args = ap.parse_args()

    pb = load_protos()
    import core_pb2, keymap_pb2, behaviors_pb2
    from google.protobuf.json_format import MessageToDict, ParseDict

    if args.from_json:
        dump = json.loads((ROOT / "build" / "studio_export.json").read_text())
        km = ParseDict(dump["keymap"], keymap_pb2.Keymap())
        behaviors = {int(k): ParseDict(v, behaviors_pb2.GetBehaviorDetailsResponse())
                     for k, v in dump["behaviors"].items()}
        unsaved = dump.get("unsaved", False)
    else:
        km, behaviors, unsaved = read_keyboard(args, pb, core_pb2, keymap_pb2, behaviors_pb2)
    convert(km, behaviors, unsaved, args.dry_run)


def read_keyboard(args, pb, core_pb2, keymap_pb2, behaviors_pb2):
    from google.protobuf.json_format import MessageToDict
    port = args.port or find_port()
    print(f"Connecting on {port}...")
    st = Studio(port, pb)
    info = st.call(core=core_pb2.Request(get_device_info=True)).core.get_device_info
    print(f"Device: {info.name}")
    lock = st.call(core=core_pb2.Request(get_lock_state=True)).core.get_lock_state
    if lock != core_pb2.ZMK_STUDIO_CORE_LOCK_STATE_UNLOCKED:
        print("Keyboard is LOCKED. Press your &studio_unlock key now (waiting 120s)...")
        deadline = time.time() + 120
        while time.time() < deadline:
            time.sleep(1)
            lock = st.call(core=core_pb2.Request(get_lock_state=True)).core.get_lock_state
            if lock == core_pb2.ZMK_STUDIO_CORE_LOCK_STATE_UNLOCKED:
                break
        else:
            sys.exit("Still locked; giving up.")
    print("Unlocked. Reading keymap...")

    km = st.call(keymap=keymap_pb2.Request(get_keymap=True)).keymap.get_keymap
    unsaved = st.call(keymap=keymap_pb2.Request(check_unsaved_changes=True)).keymap.check_unsaved_changes
    ids = st.call(behaviors=behaviors_pb2.Request(list_all_behaviors=True)).behaviors.list_all_behaviors.behaviors
    behaviors = {}
    for bid in ids:
        d = st.call(behaviors=behaviors_pb2.Request(
            get_behavior_details=behaviors_pb2.GetBehaviorDetailsRequest(behavior_id=bid))).behaviors.get_behavior_details
        behaviors[bid] = d

    dump = {"device": info.name, "unsaved": unsaved, "keymap": MessageToDict(km),
            "behaviors": {k: MessageToDict(v) for k, v in behaviors.items()}}
    (ROOT / "build").mkdir(exist_ok=True)
    (ROOT / "build" / "studio_export.json").write_text(json.dumps(dump, indent=2))
    return km, behaviors, unsaved


def convert(km, behaviors, unsaved, dry_run):
    names = value_names()
    keys = names.get("keys.h", {})
    labels = behavior_labels()
    layer_index = {l.id: i for i, l in enumerate(km.layers)}
    used = set(re.findall(r"[A-Z][A-Z0-9_]+", KEYMAP.read_text(encoding="utf-8")))
    problems = []

    def pick(cands):
        for c in cands:
            if c in used:
                return c
        return cands[0]

    def hid(v):
        mods, base = v >> 24, v & 0xFFFFFF
        if base not in keys:
            problems.append(f"unknown key code 0x{v:08x}")
            return f"0x{v:x}"
        s = pick(keys[base])
        for bit, fn in MODS:
            if mods & bit:
                s = f"{fn}({s})"
        return s

    def fmt_param(desc_list, v, label):
        if not desc_list:
            return None
        kinds = {d.WhichOneof("value_type") for d in desc_list}
        if kinds == {"nil"}:
            return None
        if "hid_usage" in kinds:
            return hid(v)
        if "layer_id" in kinds:
            return str(layer_index.get(v, v))
        return const_name(label, v, desc_list)

    def const_name(label, v, desc_list=()):
        hdr, prefix = PARAM_NAMES.get(label, (None, None))
        if hdr:
            cands = [n for n in names.get(hdr, {}).get(v, []) if n.startswith(prefix)]
            if cands:
                return pick(cands)
        for d in desc_list:  # names the keyboard reported itself, e.g. MB1
            if d.WhichOneof("value_type") == "constant" and d.constant == v and re.fullmatch(r"[A-Z_][A-Z0-9_]*", d.name):
                return d.name
        if hdr:
            problems.append(f"no name for &{label} value 0x{v:x}")
        return str(v)

    def fmt_binding(b):
        d = behaviors.get(b.behavior_id)
        if d is None:
            problems.append(f"unknown behavior id {b.behavior_id}")
            return "&none"
        label = labels.get(d.display_name)
        if not label:
            problems.append(f"no label for behavior '{d.display_name}'")
            label = re.sub(r"\W+", "_", d.display_name.lower())
        parts = [f"&{label}"]
        meta = list(d.metadata)
        if meta:
            # choose the parameter set whose param1 constant matches, else the first
            chosen = meta[0]
            for m in meta:
                consts = [p.constant for p in m.param1 if p.WhichOneof("value_type") == "constant"]
                if b.param1 in consts:
                    chosen = m
                    break
            p1 = fmt_param(list(chosen.param1), b.param1, label)
            if p1 is not None:
                parts.append(p1)
                p2 = fmt_param(list(chosen.param2), b.param2, label)
                if p2 is not None:
                    parts.append(p2)
        elif label in PARAM_NAMES:  # no metadata reported (e.g. mouse move/scroll)
            parts.append(const_name(label, b.param1))
            if b.param2:
                parts.append(const_name(label, b.param2))
        return " ".join(parts)

    # build layer blocks
    blocks = []
    for i, layer in enumerate(km.layers):
        cells = [fmt_binding(b) for b in layer.bindings]
        disp = layer.name or f"Layer{i}"
        node = re.sub(r"[^A-Za-z0-9_]", "_", disp) or f"layer_{i}"
        if not node[0].isalpha():
            node = "L" + node
        rows, k = [], 0
        sizes = ROW_SIZES if sum(ROW_SIZES) == len(cells) else [len(cells)]
        widths = [max(len(c) for c in cells)]
        w = min(widths[0], 16)
        for n in sizes:
            row = cells[k:k + n]; k += n
            pad = "" if n == 12 else " " * (w + 1)
            if n == 6:
                pad = " " * ((w + 1) * 3)
            rows.append("            " + pad + " ".join(c.ljust(w) for c in row).rstrip())
        blocks.append(
            f"        {node} {{\n"
            f"            display-name = \"{disp}\";\n"
            f"            bindings = <\n" + "\n".join(rows) + "\n            >;\n        };")

    text = KEYMAP.read_text(encoding="utf-8")
    m = re.search(r"(keymap\s*\{\s*compatible\s*=\s*\"zmk,keymap\";\s*\n)(.*?)(\n    \};\n\};\s*)$", text, re.S)
    if not m:
        sys.exit("Couldn't find the keymap { ... } block in totem.keymap; not rewriting.")
    new = text[:m.start(2)] + "\n" + "\n\n".join(blocks) + text[m.start(3):]

    # keep the layer-index #defines in sync with layer order
    new = re.sub(r"(#define\s+\w+\s+\d+\s*\n)+",
                 lambda mm: mm.group(0) if "Base" not in mm.group(0) else
                 "".join(f"#define {re.sub(r'[^A-Za-z0-9_]', '', l.name or f'Layer{i}')}"
                         f"{' ' * max(1, 12 - len(re.sub(r'[^A-Za-z0-9_]', '', l.name or f'Layer{i}')))}{i}\n"
                         for i, l in enumerate(km.layers)),
                 new, count=1)

    print(f"\n{len(km.layers)} layers read ({'UNSAVED changes on device!' if unsaved else 'all changes saved'}).")
    for p in sorted(set(problems)):
        print("  WARNING:", p)
    if dry_run:
        print(new[m.start(1):])
    else:
        KEYMAP.write_text(new, encoding="utf-8")
        print(f"Wrote {KEYMAP.relative_to(ROOT)}  (raw dump: build/studio_export.json)")
        print("Review with:  git diff config/totem.keymap")


if __name__ == "__main__":
    main()
