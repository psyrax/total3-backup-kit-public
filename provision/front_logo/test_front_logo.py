# /// script
# dependencies = ["pillow==12.0.0"]
# ///
"""Offline tests, no device: .venv/bin/uv run --script provision/front_logo/test_front_logo.py"""
import os
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True
import front_logo as fl  # noqa: E402

# Fake adb: runs the remote command locally with the partition node replaced by a file.
FAKE = r'''#!/usr/bin/env python3
import hashlib, os, re, shutil, sys
part, tmp, mode = os.environ["F_PART"], os.environ["F_TMP"], os.environ.get("F_MODE", "")
verb, args = sys.argv[3], sys.argv[4:]
loc = lambda p: part if p.startswith("/dev/block") else tmp
if verb == "push":
    shutil.copy(args[0], tmp); sys.exit()
cmd = re.fullmatch(r"su 0 sh -c '(.*)'", args[0]).group(1)
w = cmd.split()
if cmd == "id -u": print(2000 if mode == "noroot" else 0)
elif w[0] == "blockdev": print(os.path.getsize(part))
elif w[0] == "cat": sys.stdout.buffer.write(open(part, "rb").read())
elif w[0] == "sha256sum": print(hashlib.sha256(open(loc(w[1]), "rb").read()).hexdigest() + "  " + w[1])
elif w[0] == "dd":
    kv = dict(x.split("=", 1) for x in w[1:] if "=" in x)
    data = open(loc(kv["if"]), "rb").read()
    with open(loc(kv["of"]), "r+b") as f:
        f.seek(int(kv["bs"]) * int(kv["seek"])); f.write(data[:5000] if mode == "short" else data)
elif w[0] == "sync;": pass
else: sys.exit("fake adb: " + cmd)
'''


class T(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.d = self.td.name
        self.part, self.rec = self.p("part"), self.p("r.bin")
        with open(self.part, "wb") as f:
            f.write(b"LK" + bytes(fl.PART_SIZE - 2))
        with open(self.p("adb"), "w") as f:
            f.write(FAKE)
        os.chmod(self.p("adb"), 0o755)

    def p(self, n):
        return os.path.join(self.d, n)

    def read(self, p):
        with open(p, "rb") as f:
            return f.read()

    def cli(self, *a, ok=True, mode=""):
        env = dict(os.environ, ADB=self.p("adb"), F_PART=self.part, F_TMP=self.p("tmp"), F_MODE=mode)
        r = subprocess.run([sys.executable, os.path.join(HERE, "front_logo.py")] + list(a), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.assertEqual(r.returncode == 0, ok, r.stdout)
        return r.stdout

    def install(self, *a, **k):
        return self.cli("install", self.rec, "--serial", "FAKE", "--backup-dir", self.p("bak"), *a, **k)

    def test_record_layout(self):
        self.cli("make", self.rec, "--text", "DANIELA")
        r = self.read(self.rec)
        self.assertEqual((len(r), r[:8]), (130040, bytes.fromhex("92000000f0fb0100")))
        self.assertIn(b"\xff\xff", r[8:])

    def test_orientation_and_byte_order(self):
        import PIL.Image
        img = PIL.Image.new("RGB", (378, 172))
        img.putpixel((0, 0), (255, 0, 0))           # landscape top left = last panel row, first column
        img.putpixel((377, 171), (0, 0, 255))       # bottom right = first row, last column
        f = fl.pack(img)
        self.assertEqual(f[2 * 377 * 172:][:2], b"\xf8\x00")
        self.assertEqual(f[2 * 171:][:2], b"\x00\x1f")
        self.assertEqual(fl.unpack(f).tobytes(), img.tobytes())

    def test_configurable(self):
        self.cli("make", self.rec, "--text", r"A\nB", "--fg", "#ff0000", "--bg", "#0000ff", "--size", "30")
        r = self.read(self.rec)
        self.assertEqual(r[8:10], b"\x00\x1f")
        self.assertIn(b"\xf8\x00", r)
        self.cli("make", self.p("i.bin"), "--image", self.p("r.png"))
        self.assertEqual(self.read(self.p("i.bin")), r)   # its own preview, taken as an image

    def test_bad_input(self):
        self.cli("make", self.rec, "--text", "TOO WIDE", "--size", "200", ok=False)
        self.cli("make", self.rec, "--text", " ", ok=False)
        with open(self.rec, "wb") as f:
            f.write(struct.pack("<II", 0x91, fl.FRAME) + bytes(fl.FRAME))
        self.cli("show", self.rec, ok=False)
        self.install("--write", ok=False)

    def test_install_and_back_to_stock(self):
        before = self.read(self.part)
        self.cli("make", self.rec, "--text", "DANIELA")
        r = self.read(self.rec)
        self.assertIn("NOTHING WRITTEN", self.install())
        self.assertEqual(self.read(self.part), before)
        self.install("--write")
        self.assertEqual(self.read(self.part), before[:fl.OFFSET] + r + before[fl.OFFSET + len(r):])
        self.assertIn("already installed", self.install("--write"))
        self.cli("make", self.rec, "--stock")
        self.install("--write")
        self.assertEqual(self.read(self.part), before)
        self.assertIn(before, [self.read(os.path.join(self.p("bak"), n)) for n in os.listdir(self.p("bak"))])

    def test_refusals(self):
        self.cli("make", self.rec, "--text", "X")
        before = self.read(self.part)
        self.assertIn("no root", self.install("--write", ok=False, mode="noroot"))
        self.assertEqual(self.read(self.part), before)
        self.assertIn("VERIFY FAILED", self.install("--write", ok=False, mode="short"))
        with open(self.part, "wb") as f:
            f.write(bytes(4096))
        self.assertIn("not the known layout", self.install("--write", ok=False))


if __name__ == "__main__":
    unittest.main()
