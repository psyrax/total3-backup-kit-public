#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["pillow==12.0.0"]
# ///
"""Front (customer) panel boot logo: replace the built-in "TOTAL 3" picture. See docs/FRONT_LOGO.md.

  front_logo.py make OUT.bin (--text "HELLO" | --image FILE | --stock) [--fg C] [--bg C] [--size N] [--font TTF]
  front_logo.py show RECORD.bin [--preview PNG]
  front_logo.py install RECORD.bin --serial S --backup-dir DIR [--write]     (without --write: checks only)

Record, at the middle of the 24 MiB logo_ext partition: LE32 0x92, LE32 130032, then one panel frame
(172x378 portrait, RGB565 big-endian). Read from lcm-spi.ko (get_subscreen_logo_data) and the OEM's
fill_logo_ext. The first half of logo_ext belongs to LK's own logo record and is never written.
"""
import argparse
import hashlib
import os
import struct
import subprocess
import sys

PW, PH = 172, 378                       # panel buffer (portrait); content is drawn PH x PW landscape
FRAME = PW * PH * 2
MARKER = 0x92
RECORD = 8 + FRAME
PART_SIZE = 25165824
OFFSET = PART_SIZE // 2
BS = 4096                               # OFFSET is a multiple of it
NODE = "/dev/block/by-name/logo_ext"
REMOTE = "/data/local/tmp/front_logo.bin"


class Error(Exception):
    pass


def sha(b):
    return hashlib.sha256(b).hexdigest()


def pillow():
    try:
        import PIL.Image
        import PIL.ImageColor
        import PIL.ImageDraw
        import PIL.ImageFont
        return PIL
    except ImportError:
        raise Error("this step needs Pillow: run it with '.venv/bin/uv run --script %s ...'" % sys.argv[0])


def draw_text(text, fg, bg, size, font_path):
    P = pillow()
    text = text.replace("\\n", "\n")
    if not text.strip():
        raise Error("--text is empty")
    img = P.Image.new("RGB", (PH, PW), P.ImageColor.getrgb(bg)[:3])
    d = P.ImageDraw.Draw(img)

    def layout(n):
        f = P.ImageFont.truetype(font_path, n) if font_path else P.ImageFont.load_default(n)
        x0, y0, x1, y1 = d.multiline_textbbox((0, 0), text, font=f, align="center")
        return f, x0, y0, x1 - x0, y1 - y0
    if size:
        f, x0, y0, w, h = layout(size)
        if w > PH or h > PW:
            raise Error("text is %dx%d pixels at size %d; the panel is %dx%d" % (w, h, size, PH, PW))
    else:                               # largest size that leaves a margin
        for n in range(96, 7, -1):
            f, x0, y0, w, h = layout(n)
            if w <= PH - 40 and h <= PW - 40:
                break
        else:
            raise Error("the text does not fit, even at size 8")
    d.multiline_text(((PH - w) / 2 - x0, (PW - h) / 2 - y0), text, font=f, align="center",
                     fill=P.ImageColor.getrgb(fg)[:3])
    return img


def draw_image(path, bg):
    P = pillow()
    src = P.Image.open(path).convert("RGBA")
    k = min(PH / src.width, PW / src.height)
    src = src.resize((max(1, round(src.width * k)), max(1, round(src.height * k))), P.Image.LANCZOS)
    img = P.Image.new("RGB", (PH, PW), P.ImageColor.getrgb(bg)[:3])
    img.paste(src, ((PH - src.width) // 2, (PW - src.height) // 2), src)
    return img


def pack(img):
    """Landscape RGB image -> portrait panel frame: landscape (x, y) is panel column y, row PH-1-x."""
    rgb, out = img.tobytes(), bytearray(FRAME)
    for y in range(PW):
        for x in range(PH):
            r, g, b = rgb[(y * PH + x) * 3:(y * PH + x) * 3 + 3]
            struct.pack_into(">H", out, 2 * ((PH - 1 - x) * PW + y), (r & 0xF8) << 8 | (g & 0xFC) << 3 | b >> 3)
    return bytes(out)


def unpack(frame):
    P = pillow()
    out = bytearray(PH * PW * 3)
    for y in range(PW):
        for x in range(PH):
            v = struct.unpack_from(">H", frame, 2 * ((PH - 1 - x) * PW + y))[0]
            o = (y * PH + x) * 3
            out[o:o + 3] = bytes(((v >> 11) * 255 // 31, (v >> 5 & 63) * 255 // 63, (v & 31) * 255 // 31))
    return P.Image.frombytes("RGB", (PH, PW), bytes(out))


def classify(rec):
    """'stock' (all zero: the driver shows its built-in TOTAL 3) or 'custom'; anything else is an error."""
    if len(rec) != RECORD:
        raise Error("a record is %d bytes, this is %d" % (RECORD, len(rec)))
    if not any(rec):
        return "stock"
    if struct.unpack_from("<II", rec) != (MARKER, FRAME):
        raise Error("not a front-logo record (marker/length %08x %d)" % struct.unpack_from("<II", rec))
    return "custom"


def read_record(path):
    with open(path, "rb") as f:
        rec = f.read()
    return rec, classify(rec)


def cmd_make(a):
    if a.stock:
        rec = bytes(RECORD)
    else:
        img = draw_image(a.image, a.bg) if a.image else draw_text(a.text, a.fg, a.bg, a.size, a.font)
        rec = struct.pack("<II", MARKER, FRAME) + pack(img)
    classify(rec)
    with open(a.out, "wb") as f:
        f.write(rec)
    print("%s  %d bytes  sha256 %s" % (a.out, len(rec), sha(rec)))
    if not a.stock:                     # decoded back from the record, so it shows what the panel gets
        png = os.path.splitext(a.out)[0] + ".png"
        unpack(rec[8:]).save(png)
        print("preview: %s" % png)


def cmd_show(a):
    rec, kind = read_record(a.record)
    print("%s record, sha256 %s" % (kind, sha(rec)))
    if a.preview and kind == "custom":
        unpack(rec[8:]).save(a.preview)


class Adb:
    def __init__(self, serial):
        self.base = [os.environ.get("ADB", "adb"), "-s", serial]

    def run(self, *args, timeout=60):
        try:
            r = subprocess.run(self.base + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Error("adb: %s" % e)
        if r.returncode:
            raise Error("adb %s: %s" % (args[0], (r.stderr or r.stdout).decode("utf-8", "replace").strip()))
        return r.stdout

    def root(self, cmd, **kw):          # one quoted string: adb joins its arguments unescaped
        return self.run("shell", "su 0 sh -c '%s'" % cmd, **kw).decode("utf-8", "replace").strip()


def cmd_install(a):
    rec, kind = read_record(a.record)
    adb = Adb(a.serial)
    if adb.root("id -u") != "0":
        raise Error("no root shell: this needs a lab image")
    size = adb.root("blockdev --getsize64 " + NODE)
    if size != str(PART_SIZE):
        raise Error("logo_ext is %s bytes, expected %d: not the known layout" % (size, PART_SIZE))

    old = adb.run("exec-out", "su 0 sh -c 'cat %s 2>/dev/null'" % NODE, timeout=120)
    if len(old) != PART_SIZE or sha(old) != adb.root("sha256sum " + NODE).split(" ")[0]:
        raise Error("could not read logo_ext reliably; nothing written")
    was = classify(old[OFFSET:OFFSET + RECORD])
    print("on the unit: %s; new record: %s" % (was, kind))
    os.makedirs(a.backup_dir, exist_ok=True)
    bak = os.path.join(a.backup_dir, "logo_ext-%s.bin" % sha(old)[:16])
    if os.path.exists(bak):             # named by content: an earlier copy is reused, never overwritten
        with open(bak, "rb") as f:
            if f.read() != old:
                raise Error("%s exists and is damaged; move it away. Nothing written" % bak)
    else:
        with open(bak, "xb") as f:
            f.write(old)
    print("backup: %s" % bak)
    if old[OFFSET:OFFSET + RECORD] == rec:
        print("already installed, nothing to write")
        return
    if not a.write:
        print("checks passed; NOTHING WRITTEN (add --write to install)")
        return

    adb.run("push", a.record, REMOTE)
    if adb.root("sha256sum " + REMOTE).split(" ")[0] != sha(rec):
        raise Error("the pushed record differs; nothing written")
    adb.root("dd if=%s of=%s bs=%d seek=%d conv=notrunc,fsync 2>/dev/null" % (REMOTE, NODE, BS, OFFSET // BS))
    adb.root("sync; echo 3 > /proc/sys/vm/drop_caches; rm -f " + REMOTE)
    want = old[:OFFSET] + rec + old[OFFSET + RECORD:]
    if adb.root("sha256sum " + NODE).split(" ")[0] != sha(want):
        raise Error("VERIFY FAILED: logo_ext is not what was written. The copy from before is %s" % bak)
    print("written and verified (whole partition). Reboot to see it.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("make")
    p.add_argument("out")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", help=r"\n starts a new line")
    g.add_argument("--image", help="any picture; scaled to fit 378x172")
    g.add_argument("--stock", action="store_true", help="an empty record: back to the built-in TOTAL 3")
    p.add_argument("--fg", default="#ffffff")
    p.add_argument("--bg", default="#000000")
    p.add_argument("--size", type=int, help="font size in pixels (default: the largest that fits)")
    p.add_argument("--font", help="a .ttf/.otf file (default: Pillow's built-in Aileron)")
    p.set_defaults(fn=cmd_make)
    p = sub.add_parser("show")
    p.add_argument("record")
    p.add_argument("--preview")
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser("install")
    p.add_argument("record")
    p.add_argument("--serial", required=True)
    p.add_argument("--backup-dir", required=True)
    p.add_argument("--write", action="store_true")
    p.set_defaults(fn=cmd_install)
    a = ap.parse_args()
    try:
        a.fn(a)
    except (Error, OSError, ValueError) as e:
        sys.exit("front_logo: %s" % e)


if __name__ == "__main__":
    main()
