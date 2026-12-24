"""Kit stages: doctor, identify, backup, verify-backup, copy, status, restore.

identify/backup/restore are the lab pipeline's proven stages (provision/flash/lib/provlib/stages.py,
2026-12-19), copied with the smallest changes needed for a fresh, factory-stock unit:
  - identify dumps the unit's own preloader from SRAM first when no preloader is known for it
    (the method that unlocked the first unit in June 2026), and records the hardware ids
    (HW subcode / HW Ver / SW Ver) next to the reference unit's;
  - a DA stage that hangs after the catch is reported as a probable preloader/DRAM mismatch;
  - backup writes KIT_INFO (kit commit, mtkclient pin, preloader used) next to BACKUP_INFO.
verify-backup, copy and status are new. The unit directory (~/clip_units/<unit>/) has exactly the
layout provision.sh uses, so the pipeline can take over from a kit backup without re-reading it.
"""
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time

from . import battery as batmod
from . import gpt as gptmod
from . import images, lp as lpmod, misctool, mtkscript, plan as planmod, progress, seccfg_v4 as sv4
from .common import (ADB, FLASH_ROOT, KNOWN_PRELOADER, MTKP, UNITS_ROOT, MiB, RunnerLock, StageError, confirm,
                     fmt_bytes, fmt_dur, makedirs_private, mtk_usb_ids, now_iso, read_json, sha256_file, ts_compact,
                     write_json_atomic)
from .session import Runner
from .unit import Unit, resolve

KIT_ROOT = FLASH_ROOT                       # common.FLASH_ROOT = two levels above lib/kitlib = the repo
EXCLUDE_BACKUP = {"userdata", "mrdump"}
DOUBLE_READ = {"seccfg", "misc", "gpt", "vbmeta_a", "vbmeta_b", "vbmeta_system_a", "vbmeta_system_b",
               "vbmeta_vendor_a", "vbmeta_vendor_b", "lk_a", "lk_b", "init_boot_a", "init_boot_b", "boot_a",
               "boot_b", "vendor_boot_a", "vendor_boot_b", "dtbo_a", "dtbo_b", "tee_a", "tee_b", "proinfo",
               "nvram", "nvdata", "nvcfg", "protect1", "protect2", "para"}
VBMETAS = ["vbmeta_a", "vbmeta_b", "vbmeta_system_a", "vbmeta_system_b", "vbmeta_vendor_a", "vbmeta_vendor_b"]
LOGOS = ["logo_a", "logo_b"]      # restore puts the stock boot logos back (a custom logo must never survive a relock)
RESTORE_DEFAULT = VBMETAS + ["lk_a", "lk_b", "boot_a", "boot_b", "vendor_boot_a", "vendor_boot_b", "dtbo_a",
                             "dtbo_b", "init_boot_a", "init_boot_b", "tee_a", "tee_b", "gz_a", "gz_b", "scp_a",
                             "scp_b", "sspm_a", "sspm_b", "spmfw_a", "spmfw_b", "md1img_a", "md1img_b"] + LOGOS + [
                             "super", "misc"]
CALIBRATION = {"nvram", "nvdata", "nvcfg", "protect1", "protect2", "proinfo"}
# Partitions the unit itself may rewrite between two sessions if it booted in between (boot logs, boot
# control, modem calibration and runtime data, FRP, metadata). verify-backup reports a difference
# there as a warning, not a failure.
VOLATILE = {"expdb", "misc", "para", "metadata", "nvdata", "nvcfg", "protect1", "protect2", "frp", "md_udc",
            "persist", "otp", "flashinfo"}
# Larger than the 64 MiB double-read limit of 'backup' but irreplaceable: verify-backup always re-reads them.
# (nvram is 65 MiB on the K1352: calibration and radio identity; md1img = the modem firmware.)
ALWAYS_VERIFY = {"nvram", "md1img_a", "md1img_b"}
READ_CHUNK = 256 * MiB
MODEL_LAYOUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_k1352_layout.json")
MBps = 10.0      # measured 2026-12-18: 1 GiB of super read in ~105 s including the DA upload
# The reference unit (k1352-6874bf4faf2b075c, identify 2026-12-18): not secret, model-level values.
REFERENCE_HW = {"cpu": "MT6768/MT6769(Helio P65/G85 k68v1)", "hw_code": "0x707", "hw_subcode": "0x8a00",
                "hw_ver": "0xca00", "sw_ver": "0x0", "var1": "0x25", "target_config_preloader": "0x0"}
HW_PATTERNS = {"cpu": r"CPU:\s*(.+)$", "hw_code": r"HW code:\s*(0x[0-9a-fA-F]+)",
               "hw_subcode": r"HW subcode:\s*(0x[0-9a-fA-F]+)", "hw_ver": r"HW Ver:\s*(0x[0-9a-fA-F]+)",
               "sw_ver": r"SW Ver:\s*(0x[0-9a-fA-F]+)", "var1": r"Var1:\s*(0x[0-9a-fA-F]+)",
               "target_config_preloader": r"Target config:\s*(0x[0-9a-fA-F]+)"}


def _run(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                           timeout=timeout)
        return r.returncode, r.stdout.decode(errors="replace").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def _which(x):
    return shutil.which(x) is not None


def adb_device(ctx, any_entry=False):
    """Serial of the single adb device in 'device' state, else None."""
    if (ctx.entry == "human" and not any_entry) or not _which(ADB):
        return None
    rc, out = _run([ADB, "devices"], 15)
    devs = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith("\tdevice") or l.split()[-1:] == ["device"]]
    return devs[0] if len(devs) == 1 else None


def preloader_for(ctx, unit=None):
    """An explicit --preloader always wins; else the one recorded for the unit (the preloader its
    identify session succeeded with); else the reference file if it exists here; else None."""
    if ctx.preloader:
        return ctx.preloader
    if unit:
        pl = unit.info().get("preloader")
        if pl and os.path.exists(pl):
            return pl
    return KNOWN_PRELOADER if KNOWN_PRELOADER and os.path.exists(KNOWN_PRELOADER) else None


def runner_for(ctx, unit, name, expect_unit=None, entry=None, preloader=None, **kw):
    sess = makedirs_private(os.path.join(unit.p("sessions") if unit else ctx.staging, name))
    serial = None
    if entry is None:
        serial = adb_device(ctx)
        entry = "adb" if serial else "human"
    if entry == "adb":
        serial = serial or adb_device(ctx)
        ctx.console.info("[runner] BROM entry: adb reboot (device %s)" % ("present" if serial else "?"))
    else:
        ctx.console.info("[runner] BROM entry: %s" % entry)
    pl = preloader or preloader_for(ctx, unit)
    if not pl and not ctx.dry_run:
        raise StageError("no preloader known for this unit. Run 'kit identify' first (it dumps the unit's own).")
    return Runner(ctx.console, sess, mtkp=ctx.mtkp, preloader=pl,
                  pkg_root=ctx.pkg_root, expect_unit=expect_unit, max_attempts=ctx.max_attempts,
                  wait_timeout=ctx.wait_timeout, entry=entry, adb_serial=serial, dry_run=ctx.dry_run,
                  yes=ctx.yes, unplug_grace=ctx.unplug_grace, brownout_window=ctx.brownout_window,
                  brownout_drops=ctx.brownout_drops, **kw)


def end_line(ctx, final=True, entry="human"):
    """Last script line. Read sessions always end with a clean power-off ('reset'); 'home'/'wdt' DA
    reboots are unreliable on the K1352 (2026-12-18/19). Restore uses --reboot-mode (default off)."""
    if final:
        return "da reboot %s" % ctx.reboot_mode if ctx.reboot_mode != "off" else "reset"
    return "reset"


def kit_commit():
    rc, out = _run(["git", "-C", KIT_ROOT, "rev-parse", "--short=12", "HEAD"])
    if rc != 0:
        return "unknown"
    rc2, dirty = _run(["git", "-C", KIT_ROOT, "status", "--porcelain", "--untracked-files=no"])
    return out + ("-dirty" if rc2 == 0 and dirty else "")


def mtk_manifest(ctx):
    return read_json(os.path.join(ctx.pkg_root, "KIT_MTKCLIENT_MANIFEST.json"), {}) or {}


def hw_from_logs(paths):
    """Model-level hardware ids from mtkclient's preloader lines (the ME_ID/SOC_ID lines are redacted
    in these logs and are not parsed)."""
    got = {}
    for p in paths:
        try:
            text = open(p, errors="replace").read()
        except OSError:
            continue
        for line in text.splitlines():
            for k, pat in HW_PATTERNS.items():
                if k not in got:
                    m = re.search(pat, line)
                    if m:
                        got[k] = m.group(1).strip()
    return got


def _mtk_processes():
    """Other mtkclient processes (exact PIDs, never a pkill pattern)."""
    rc, out = _run(["ps", "-eo", "pid=,args="])
    me = os.getpid()
    hits = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit() or int(parts[0]) == me:
            continue
        # Only a process that RUNS mtkclient: the program or the script it interprets (first words of the
        # command line). A shell or editor that merely mentions the path in its arguments is not one
        # (2026-12-20: 'doctor' failed on the shell that was running a grep for this very string).
        head = parts[1].split()[:3]
        if any(w.endswith("mtkclient/mtk.py") or os.path.basename(w) == "mtk" for w in head):
            hits.append("%s %s" % (parts[0], parts[1][:100]))
    return hits


# ============================================================================== host differences
IS_MAC = sys.platform == "darwin"


def host_usb_ids():
    """idProducts of MediaTek (0e8d = 3725) USB devices present. Linux: the pipeline's sysfs reader
    (common.mtk_usb_ids). macOS has no sysfs: ask the I/O Registry (ioreg ships with the system)."""
    if not IS_MAC or os.environ.get("CLIP_USB_SYSFS"):      # the offline tests fake sysfs on every host
        return mtk_usb_ids()
    rc, out = _run(["ioreg", "-p", "IOUSB", "-l", "-w", "0"], 15)
    ids, vendor, product = set(), None, None
    for line in out.splitlines() + ["+-o end"]:
        if "+-o " in line:                                   # a new registry entry starts
            if vendor == 0x0e8d and product is not None:
                ids.add("%04x" % product)
            vendor = product = None
            continue
        m = re.search(r'"(idVendor|idProduct)"\s*=\s*(\d+)', line)
        if m:
            if m.group(1) == "idVendor":
                vendor = int(m.group(2))
            else:
                product = int(m.group(2))
    return ids


def _mac_volume_encrypted(path):
    """(True/False/None, detail): is the APFS volume holding path encrypted (FileVault)?"""
    rc, out = _run(["df", "-P", path], 15)                  # diskutil wants a device or a mount point
    dev = out.splitlines()[-1].split()[0] if rc == 0 and out else path
    rc, out = _run(["diskutil", "info", dev], 20)
    if rc != 0:
        return None, (out.splitlines()[-1][:120] if out else "diskutil failed")
    info = dict((k.strip(), v.strip()) for k, _, v in (l.partition(":") for l in out.splitlines()) if v)
    detail = "%s, FileVault: %s" % (info.get("Device Node", "?"), info.get("FileVault", "?"))
    fv = info.get("FileVault", "")
    return (True if fv.startswith("Yes") else (False if fv.startswith("No") else None)), detail


# ========================================================================================= doctor
UDEV_RULE = "/etc/udev/rules.d/70-clip-provision-mtk.rules"


def _udev_ok(user_groups):
    files = []
    for d in ("/etc/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d"):
        if os.path.isdir(d):
            files += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".rules")]
    hits, unreadable = [], []
    for f in files:
        try:
            for line in open(f, errors="replace"):
                if "0e8d" in line.lower() and not line.lstrip().startswith("#"):
                    hits.append((f, line.strip()))
        except PermissionError:
            unreadable.append(f)
        except OSError:
            pass
    if UDEV_RULE in unreadable:          # installed under umask 077: udevd (root) reads it, a user cannot
        return None, ("%s exists but is root-only (0600): udev still applies it; make it readable with "
                      "'sudo chmod 644 %s' so this check can see it" % (UDEV_RULE, UDEV_RULE))
    for f, l in hits:
        m = re.search(r'GROUP="([^"]+)"', l)
        if 'MODE="0666"' in l or (m and m.group(1) in user_groups):
            return True, "%s grants group/world access" % f
    if any("uaccess" in l for _, l in hits):
        return None, "only TAG+=\"uaccess\" rules (%s): access depends on an active local seat, not SSH" % (
            ", ".join(sorted({os.path.basename(f) for f, _ in hits})))
    return False, "no udev rule for idVendor 0e8d"


def stage_doctor(ctx):
    c = ctx.console
    c.step("doctor: Python, venv packages, patched mtkclient, %s, tools, disk, lock"
           % ("USB (libusb, no udev on macOS)" if IS_MAC else "udev, ModemManager/brltty"))
    me = pwd.getpwuid(os.getuid()).pw_name
    groups = {g.gr_name for g in grp.getgrall() if me in g.gr_mem} | {grp.getgrgid(os.getgid()).gr_name}
    checks, fixes = [], []

    def chk(name, ok, detail, fix=None):
        checks.append((name, ok, detail))
        if not ok and fix:
            fixes.append((name, fix))

    chk("python >= 3.9", sys.version_info >= (3, 9), "%s (%s)" % (sys.version.split()[0], sys.executable))
    rc, out = _run([sys.executable, "-c", "import usb.core, usb.backend.libusb1 as b, serial, Cryptodome, "
                    "colorama; print('ok' if b.get_backend() else 'no-libusb')"])
    chk("python packages + libusb (pyusb, pyserial, pycryptodomex, colorama)", out.endswith("ok"),
        out[-160:] if not out.endswith("ok") else "ok", None)
    v2 = os.path.join(ctx.pkg_root, "mtkclient", "mtk.py")
    if os.path.isfile(v2):
        rc, out = _run([sys.executable, os.path.join(KIT_ROOT, "mtkclient", "build_mtkclient.py"), "--verify-only",
                        "--dst", ctx.pkg_root], 120)
        chk("patched mtkclient (pinned + proven patches)", rc == 0, out.splitlines()[-1][:160] if out else "")
        tmp = os.path.join(ctx.staging, "doctor_parsecheck.mtks")
        with open(tmp, "w") as f:
            f.write("da expectunit k1352-0000000000000000\nda seccfgclean check --result /tmp/x.json\n"
                    "r seccfg /tmp/x.bin --length 0x200\nreset\n")
        ok, out = mtkscript.parsecheck(tmp, ctx.pkg_root)
        chk("mtkclient parser (imports + Clip extensions)", ok, out.splitlines()[-1] if out else "")
    else:
        chk("patched mtkclient (pinned + proven patches)", False, "missing: run ./kit setup")
    host_tools = ((("ioreg", True, "seeing USB modes 0e8d:2000/0003/2001 (part of macOS)"),
                   ("diskutil", None, "checking that the backup volume is encrypted (part of macOS)"))
                  if IS_MAC else
                  (("udevadm", True, "udev rule reload"),
                   ("lsusb", None, "seeing USB modes 0e8d:2000/0003/2001 by hand")))
    for t, must, why in (("adb", None, "adb BROM entry, battery reading, 'carrier --adb'"),) + host_tools + (
                         ("dump.erofs", None, "'carrier --backup': read the stock APN list (erofs-utils)"),
                         ("debugfs", None, "'carrier --backup' on ext4 images (e2fsprogs)"),
                         ("lz4", None, "the offline tests (fake init_boot) and lz4 ramdisk checks"),
                         ("git", None, "recording the kit commit in KIT_INFO")):
        chk("tool %s" % t, _which(t) or (False if must else None), shutil.which(t) or ("missing (%s)" % why))
    uv = os.path.join(KIT_ROOT, ".venv", "bin", "uv")
    chk("uv (in .venv)", os.access(uv, os.X_OK) or None,
        uv if os.access(uv, os.X_OK) else "missing (the front panel logo tool, docs/FRONT_LOGO.md): re-run ./kit setup")
    pl = preloader_for(ctx)
    chk("reference preloader (optional)", bool(pl) or None,
        pl or "none: identify will dump the unit's own preloader from SRAM (one extra plug-in)")
    if IS_MAC:
        # macOS: no udev, no ModemManager/brltty. A user process may open a USB device through libusb
        # unless a kernel driver holds its interface; the BROM and DA modes have no macOS driver.
        chk("USB access (macOS: no udev rule needed)", True,
            "libusb opens 0e8d devices as %s; MediaTek now: %s" % (me, ",".join(sorted(host_usb_ids())) or "none"))
        chk("BROM sessions on macOS", None,
            "identify, backup and verify-backup proven on a unit (2026-12-20, through lib/mtkp_darwin.py); "
            "restore has not run on macOS, nor end to end anywhere (docs/SETUP_MACOS.md)")
    else:
        ok, why = _udev_ok(groups)
        grp_name = "uucp" if "uucp" in groups else ("plugdev" if "plugdev" in groups else
                                                    ("dialout" if "dialout" in groups else None))
        rule = ('# Clip Total 3 provisioning (provision/flash and total3-backup-kit): MediaTek preloader/BROM/DA over USB\n'
                'SUBSYSTEM=="usb", ATTR{idVendor}=="0e8d", MODE="%s"%s, TAG+="uaccess"\n'
                'SUBSYSTEM=="tty", ATTRS{idVendor}=="0e8d", MODE="%s"%s, TAG+="uaccess"\n') % (
            "0660" if grp_name else "0666", (', GROUP="%s"' % grp_name) if grp_name else "",
            "0660" if grp_name else "0666", (', GROUP="%s"' % grp_name) if grp_name else "")
        chk("udev access to 0e8d for %s" % me, ok, why, ("udev", rule) if not ok else None)
        for svc in ("ModemManager", "brltty"):
            rc, out = _run(["systemctl", "is-active", svc])
            active = out.strip() == "active"
            chk("%s inactive" % svc, not active, out or "not installed",
                ["sudo", "systemctl", "disable", "--now", svc] if active else None)
        chk("user groups", bool(grp_name) or None, "%s in %s" % (me, ",".join(sorted(groups))))
    st = os.statvfs(makedirs_private(UNITS_ROOT))
    free = st.f_bavail * st.f_frsize
    chk("free space in %s >= 40 GiB" % UNITS_ROOT, free >= 40 << 30, fmt_bytes(free))
    mode = os.stat(UNITS_ROOT).st_mode & 0o777
    chk("%s is private (0700)" % UNITS_ROOT, mode == 0o700, oct(mode))
    if IS_MAC:
        enc, out = _mac_volume_encrypted(UNITS_ROOT)
    else:
        rc, out = _run(["findmnt", "-n", "-o", "SOURCE,FSTYPE", "--target", UNITS_ROOT])
        enc = rc == 0 and ("/dev/mapper/" in out or "crypt" in out or "gocryptfs" in out)
    chk("%s on an encrypted volume (recommended)" % UNITS_ROOT, enc or None, out or "unknown")
    hits = _mtk_processes()
    chk("no other mtkclient running", not hits, " | ".join(hits)[:200] or "none")
    try:
        with RunnerLock():
            pass
        chk("runner lock free (%s/.mtk-runner.lock)" % UNITS_ROOT, True, "free")
    except StageError as e:
        chk("runner lock free", False, str(e))
    width = max(len(n) for n, _, _ in checks)
    bad = 0
    for n, ok, d in checks:
        tag = "OK  " if ok else ("WARN" if ok is None else "FAIL")
        bad += ok is False
        c.info("  [%s] %-*s  %s" % (tag, width, n, d))
    for name, fix in fixes:
        if not ctx.fix:
            c.info("  fix for %s available: re-run 'kit doctor --fix'" % name)
            continue
        if isinstance(fix, tuple) and fix[0] == "udev":
            cmds = [["sudo", "tee", UDEV_RULE], ["sudo", "udevadm", "control", "--reload-rules"],
                    ["sudo", "udevadm", "trigger", "--subsystem-match=usb", "--attr-match=idVendor=0e8d"]]
            c.info("  fix for %s: install %s:\n%s" % (name, UDEV_RULE, fix[1]))
            if ctx.dry_run:
                c.info("  DRY-RUN: " + " ; ".join(" ".join(x) for x in cmds))
                continue
            if confirm(c, "Install the udev rule with sudo?", ctx.yes):
                p = subprocess.run(cmds[0], input=fix[1].encode(), stdout=subprocess.DEVNULL)
                subprocess.run(["sudo", "chmod", "0644", UDEV_RULE])    # the kit runs under umask 077
                for x in cmds[1:]:
                    subprocess.run(x)
                c.info("  installed (rc %d). Re-plug the unit if it is connected." % p.returncode)
                bad -= p.returncode == 0
        else:
            c.info("  fix for %s: %s" % (name, " ".join(fix)))
            if ctx.dry_run:
                continue
            if confirm(c, "Run it now?", ctx.yes):
                rc = subprocess.run(fix).returncode
                c.info("  rc %d" % rc)
                bad -= rc == 0
    if bad > 0:
        raise StageError("doctor: %d check(s) failed (see FAIL above)%s" % (bad, "" if ctx.fix else "; try 'kit doctor --fix'"))
    c.info("doctor OK")


# ======================================================================================= identify
class _DumpRunner(Runner):
    """The pipeline's Runner (human prompts, VCOM wait, catch/hwcode guards, redacted logs, timeouts,
    scrubbing of hwparam.json/.state) driving 'mtkp dumppreloader' instead of a script."""

    def __init__(self, *a, out=None, **kw):
        super().__init__(*a, **kw)
        self.out = out

    def command(self, script_path):
        return [self.mtkp, "dumppreloader", "--filename", self.out]


def dump_unit_preloader(ctx, stg):
    """mtkclient's BROM preloader dump (a kamakiri payload reads the preloader out of SRAM): how the first
    unit's preloader file was made in June 2026. One plug-in; nothing is written to the unit."""
    out = os.path.join(stg, "preloader_dumped.bin")
    ctx.console.step("dump the unit's own preloader from SRAM (one BROM session, read-only)")
    r = _DumpRunner(ctx.console, makedirs_private(os.path.join(stg, "dumppreloader")), mtkp=ctx.mtkp,
                    preloader=None, pkg_root=ctx.pkg_root, max_attempts=min(ctx.max_attempts, 3),
                    wait_timeout=ctx.wait_timeout, idle_timeout=ctx.idle_timeout, entry="human",
                    dry_run=ctx.dry_run, yes=ctx.yes, unplug_grace=ctx.unplug_grace,
                    brownout_window=ctx.brownout_window, brownout_drops=ctx.brownout_drops, out=out)
    r.preloader = None                  # Runner falls back to KNOWN_PRELOADER; a dump must not pass one

    def ok():
        try:
            d = open(out, "rb").read()
        except OSError:
            return False
        return len(d) >= 0x1000 and b"MTK_BLOADER_INFO" in d

    try:
        v = r.run("dumppreloader", lambda n: ["reset"] if not ok() else [],
                  lambda res: "done" if ok() else "retry")
    except StageError as e:
        raise StageError("preloader dump failed: %s Logs: %s. If it keeps failing, use the reference file: "
                         "kit identify --preloader FILE" % (e, r.dir))
    if v == "dry-run":
        return None
    if not ok():
        raise StageError("preloader dump failed: no file with an MTK_BLOADER_INFO (EMI) block at %s" % out)
    data = open(out, "rb").read()
    ctx.console.info("dumped preloader: %s (%s, %d bytes)" % (out, images.bloader_name(data), len(data)))
    return out


def stage_identify(ctx):
    c = ctx.console
    serial = adb_device(ctx)
    entry = "adb" if serial else "human"
    stg = makedirs_private(os.path.join(UNITS_ROOT, ".staging", "identify-" + ts_compact()))
    ctx.staging = stg
    files = {"gpt": os.path.join(stg, "gpt.bin"), "seccfg": os.path.join(stg, "seccfg_head.bin"),
             "misc": os.path.join(stg, "misc.bin"), "boot1": os.path.join(stg, "boot1.bin")}
    lines = [mtkscript.line_read("gpt", files["gpt"]),
             mtkscript.line_read("seccfg", files["seccfg"], length=0x400),
             mtkscript.line_read("misc", files["misc"]),
             "da seccfgclean check --result %s" % os.path.join(stg, "seccfg_check.json"),
             mtkscript.line_read("boot1", files["boot1"], parttype="boot1"),
             end_line(ctx, final=False, entry=entry)]
    batmod.gate(ctx, serial, "identify (read-only)", enforce=False)
    dumped = None
    want_dump = ctx.dump_preloader or (ctx.dump_preloader is None and not ctx.preloader)
    if want_dump:
        dumped = dump_unit_preloader(ctx, stg)
        if dumped:
            ctx.preloader = dumped
        entry = "human"              # the dump session powers the unit off: the next catch is a plug-in
        serial = None
    used_pl = preloader_for(ctx)
    if not used_pl and not ctx.dry_run:
        raise StageError("no preloader: pass --preloader FILE or let identify dump the unit's own (default)")
    r = Runner(c, stg, mtkp=ctx.mtkp, preloader=used_pl, pkg_root=ctx.pkg_root,
               max_attempts=ctx.max_attempts, wait_timeout=ctx.wait_timeout, idle_timeout=ctx.idle_timeout,
               entry=entry, adb_serial=serial, dry_run=ctx.dry_run,
               yes=ctx.yes, unplug_grace=ctx.unplug_grace, brownout_window=ctx.brownout_window,
               brownout_drops=ctx.brownout_drops)

    def ok_files():
        return (os.path.exists(files["gpt"]) and os.path.getsize(files["gpt"]) >= 34 * 512
                and os.path.exists(files["seccfg"]) and os.path.getsize(files["seccfg"]) == 0x400
                and os.path.exists(files["misc"]) and os.path.getsize(files["misc"]) >= 0x8040)

    def on_result(res):
        if res.dram_fail:
            return ("abort:DRAM setup failed with preloader %s. Re-run 'kit identify --dump-preloader' "
                    "(or pass --preloader with this unit's own dump)." % used_pl)
        if res.caught and not res.da_ready and res.timeout == "stalled":
            return ("abort:the DA stalled after the catch (no stage 2): the usual sign of a preloader whose DRAM "
                    "settings do not fit this unit. Re-run 'kit identify --dump-preloader'.")
        return "done" if ok_files() and res.unit_seen else "retry"

    v = r.run("identify", lambda n: lines if n == 1 or not ok_files() else [], on_result)
    if v == "dry-run":
        return None
    uid = r.observed_unit
    if not uid:
        raise StageError("identify: the session never reported the ME_ID")
    unit = Unit(uid).ensure()
    files["check"] = os.path.join(stg, "seccfg_check.json")
    for k, f in files.items():
        if os.path.exists(f):
            shutil.move(f, unit.p("identify", os.path.basename(f)))
    if dumped and os.path.exists(dumped):
        keep = unit.p("preloader", "preloader_sram_dump.bin")
        shutil.move(dumped, keep)
        if used_pl == dumped:
            used_pl = keep
        dumped = keep
    chk = read_json(unit.p("identify", "seccfg_check.json"), {}) or {}
    sess_dir = unit.p("sessions", os.path.basename(stg))
    shutil.move(stg, sess_dir)
    logs = sorted(os.path.join(sess_dir, f) for f in os.listdir(sess_dir) if f.endswith(".log"))
    hw = hw_from_logs(logs)
    hw_diff = {k: (hw.get(k), v) for k, v in REFERENCE_HW.items() if hw.get(k) and hw.get(k) != v}
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    sec = sv4.SeccfgV4(open(unit.p("identify", "seccfg_head.bin"), "rb").read())
    misc = misctool.decode(open(unit.p("identify", "misc.bin"), "rb").read())
    model = gptmod.load_layout_json(MODEL_LAYOUT)
    info = {"hwcode": "0x707", "identified": now_iso(), "layout_matches_model": gptmod.same_layout(g, model),
            "partitions": len(g.parts), "seccfg": sec.summary(), "seccfg_store": sv4.store_info(
                open(unit.p("identify", "seccfg_head.bin"), "rb").read() + bytes(0x200)),
            "misc_active_slot": misctool.active_slot(misc), "misc_bcb_command": misc["bcb"]["command"],
            "seccfg_check": {k: chk.get(k) for k in ("status", "hwtype", "reproduce_ok", "action", "reason")},
            "hardware": hw, "hardware_differs_from_reference": hw_diff, "identified_by": "total3-backup-kit " + kit_commit()}
    info["preloader"] = used_pl          # this session's DRAM setup worked with it: every later session uses it
    pls = {}
    for label, path in (("used", used_pl), ("sram_dump", dumped), ("reference", KNOWN_PRELOADER)):
        if path and os.path.exists(path):
            d = open(path, "rb").read()
            b = re.findall(rb"20\d{6}-\d{6}", d)
            pls[label] = {"path": path, "sha256": hashlib.sha256(d).hexdigest(), "name": images.bloader_name(d),
                          "build": b[0].decode() if b else None}
    b1 = unit.p("identify", "boot1.bin")
    if os.path.exists(b1):
        pl = images.preloader_from_boot1(open(b1, "rb").read())
        if pl is not None:
            build = re.findall(rb"20\d{6}-\d{6}", pl)
            path = unit.p("preloader", "preloader_boot1.bin")
            with open(path, "wb") as f:
                f.write(pl)
            pls["boot1"] = {"path": path, "sha256": hashlib.sha256(pl).hexdigest(), "name": images.bloader_name(pl),
                            "build": build[0].decode() if build else None}
    info["preloaders"] = pls
    unit.update_info(**info)
    unit.remember()
    unit.stage_done("identify", unit_id=uid)
    c.info("identify: unit %s  hwcode 0x707  seccfg lock_state=%s +0x10=%s  active slot %s  BCB '%s'"
           % (uid, sec.lock_state, sec.crit, info["misc_active_slot"], info["misc_bcb_command"]))
    c.info("identify: DRAM setup worked with %s; every later session uses it" % used_pl)
    for label in ("sram_dump", "boot1", "reference"):
        if label in pls:
            c.info("  preloader %-9s build %-16s sha256 %s%s" % (
                label, pls[label]["build"] or "?", pls[label]["sha256"][:16],
                "  (= used)" if pls[label]["sha256"] == pls.get("used", {}).get("sha256") else ""))
    if hw_diff:
        c.warn("hardware ids differ from the reference unit: %s. The method may still work; read every "
               "warning before 'backup'." % ", ".join("%s %s (ref %s)" % (k, a, b) for k, (a, b) in hw_diff.items()))
    else:
        c.info("identify: hardware ids match the reference unit (%s)" % ", ".join(sorted(hw)) if hw else
               "identify: hardware ids not found in the log")
    if chk.get("status") == "CHECKED":
        c.info("identify: seccfg hash path proven on the device: hwtype %s, hash reproduced byte for byte"
               % chk.get("hwtype"))
    else:
        c.warn("identify: seccfg check %s: %s (only matters for a later unlock by provision.sh)"
               % (chk.get("status", "missing"), chk.get("reason", "")))
    if not info["layout_matches_model"]:
        c.warn("GPT layout differs from the reference K1352 layout: the backup uses this unit's own GPT.")
    if sec.lock_state == 1:
        c.info("identify: seccfg is LOCKED (1): a factory-stock unit. Good: back it up before anything else.")
    c.info("Next: kit backup")
    return unit


# ========================================================================================= backup
def backup_plan(ctx, unit, g):
    bk = unit.backup
    ops = [{"tag": "gpt", "kind": "read", "line": mtkscript.line_read("gpt", os.path.join(bk, "gpt.bin")),
            "out": os.path.join(bk, "gpt.bin"), "size": 0x16000}]
    alt = g.header["alt_lba"]
    ops.append({"tag": "gpt_backup", "kind": "read", "out": os.path.join(bk, "gpt_backup.bin"), "size": 33 * 512,
                "line": mtkscript.line_ro((alt - 32) * 512, 33 * 512, os.path.join(bk, "gpt_backup.bin"))})
    for p in g.parts:
        if p.name in EXCLUDE_BACKUP:
            continue
        out = os.path.join(bk, p.name + ".bin")
        if p.size <= 64 * MiB:
            ops.append({"tag": p.name, "kind": "read", "line": mtkscript.line_read(p.name, out), "out": out,
                        "size": p.size, "part": p.name})
            if p.name in DOUBLE_READ or ctx.verify_reads:
                v = os.path.join(bk, ".verify", p.name + ".bin")
                ops.append({"tag": p.name + "@verify", "kind": "read", "line": mtkscript.line_read(p.name, v),
                            "out": v, "size": p.size, "verify_of": out})
        else:
            for i, off in enumerate(range(0, p.size, READ_CHUNK)):
                ln = min(READ_CHUNK, p.size - off)
                o = os.path.join(bk, ".chunks", "%s.%04d" % (p.name, i))
                ops.append({"tag": "%s#%04d" % (p.name, i), "kind": "read", "out": o, "size": ln,
                            "assemble": p.name, "assembled": out, "assembled_size": p.size,
                            "line": mtkscript.line_read(p.name, o, offset=off, length=ln)})
    for b in ("boot1", "boot2"):
        o = os.path.join(bk, b + ".bin")
        ops.append({"tag": b, "kind": "read", "out": o, "size": None, "optional": True,
                    "line": mtkscript.line_read(b, o, parttype=b)})
    return ops


def _read_done(op):
    if not os.path.exists(op["out"]):
        return False
    sz = os.path.getsize(op["out"])
    return sz > 0 if op["size"] is None else sz == op["size"]


def _joined(op):
    """A chunk read whose partition is already joined into <part>.bin at full size."""
    p = op.get("assembled")
    return bool(p) and os.path.isfile(p) and os.path.getsize(p) == op["assembled_size"]


def _finalize_pending(bk, ops):
    """True when an earlier 'finalize' got past the double-read compare and then stopped (e.g. at the sanity
    check): finalize joins the chunked partitions only after the double reads matched, and it deletes the
    chunks and the second reads as it goes, so a re-run must finish from what is on disk instead of reading
    super again. Recognised by: no SHA256SUMS yet, and a joined partition at full size."""
    return not os.path.exists(os.path.join(bk, "SHA256SUMS")) and any(_joined(o) for o in ops)


def _stage_clear(unit, name):
    st = unit.stages()
    if name in st:
        st.pop(name)
        write_json_atomic(unit.p("stages.json"), st)


def _missing_from_sums(bk):
    """Files that SHA256SUMS lists but that are not on disk."""
    p = os.path.join(bk, "SHA256SUMS")
    if not os.path.exists(p):
        return []
    names = [l.split()[1] for l in open(p) if len(l.split()) == 2]
    return [n for n in names if not os.path.exists(os.path.join(bk, n))]


def _all_zero(path, block=4 * MiB):
    with open(path, "rb") as f:
        while True:
            b = f.read(block)
            if not b:
                return True
            if b.count(0) != len(b):
                return False


def stage_backup(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    unit.ensure()
    gfile = unit.p("identify", "gpt.bin")
    if not os.path.exists(gfile):
        raise StageError("no identify/gpt.bin for %s: run 'kit identify' first" % unit.id)
    g = gptmod.load_gpt(gfile)
    has_sums = os.path.exists(os.path.join(unit.backup, "SHA256SUMS"))
    missing = _missing_from_sums(unit.backup)
    if unit.is_done("backup") and not ctx.force and not missing:
        c.info("backup: already complete for %s (use --force to redo). Next: kit verify-backup" % unit.id)
        return unit
    if ctx.force and os.path.isdir(unit.backup) and os.listdir(unit.backup) and not ctx.dry_run:
        # a real redo: never mix reads of two sessions, never delete the old backup (2026-12-20)
        prev = "%s.prev-%s" % (unit.backup, ts_compact())
        os.rename(unit.backup, prev)
        makedirs_private(unit.backup)
        c.info("backup: --force: the previous backup is kept at %s (delete it yourself once the new one is "
               "verified); reading everything again" % prev)
        has_sums, missing = False, []
    # a backup that has its SHA256SUMS is repaired in place: only missing files are read again (both reads in
    # this session); every other file, and its double-read check, stays from the original backup
    repair = has_sums and not ctx.force
    if repair and not ctx.dry_run:
        for d in (".chunks", ".verify"):                  # scratch of a failed run: stale, never compared
            shutil.rmtree(os.path.join(unit.backup, d), ignore_errors=True)
        c.warn("backup: %d file(s) listed in SHA256SUMS are missing%s: re-reading only those, in one short "
               "session" % (len(missing), (" (%s)" % ", ".join(missing)) if missing else ""))
    if not ctx.dry_run:
        _stage_clear(unit, "backup")                      # not complete until finalize succeeds
    for d in (".chunks", ".verify"):
        makedirs_private(os.path.join(unit.backup, d))
    ops = backup_plan(ctx, unit, g)
    pending = (repair or _finalize_pending(unit.backup, ops)) and not ctx.force
    if pending and not repair:
        c.info("[backup] the last run read everything and stopped while finishing (after the double reads "
               "matched): finishing from the files on disk, no re-read")
    had_first = {o["verify_of"] for o in ops if o.get("verify_of") and os.path.exists(o["verify_of"])}
    ran = {"sessions": 0}

    def is_read(o):
        return _read_done(o) or (pending and (_joined(o) or o.get("verify_of") in had_first))
    total = sum(o["size"] or 4 * MiB for o in ops)
    c.step("backup %s: %d reads, %s (about %s at %.0f MB/s), excluded: %s" % (
        unit.id, len(ops), fmt_bytes(total), fmt_dur(total / (MBps * 1e6)), MBps, ", ".join(sorted(EXCLUDE_BACKUP))))
    entry = "adb" if adb_device(ctx) else "human"
    batmod.gate(ctx, adb_device(ctx, any_entry=True), "backup (read-only, ~20 min)", enforce=False)
    r = runner_for(ctx, unit, "backup", expect_unit=unit.id, entry=entry, preloader=preloader_for(ctx, unit),
                   extra_scrub={unit.backup, os.path.join(unit.backup, ".chunks"), os.path.join(unit.backup, ".verify")})

    def make_lines(n):
        todo = [o for o in ops if not is_read(o)]
        if not todo or all(o.get("optional") for o in todo) and n > 1:
            return []
        ran["sessions"] += 1
        return [o["line"] for o in todo] + [end_line(ctx, final=False, entry=entry)]

    def on_result(res):
        todo = [o for o in ops if not is_read(o) and not o.get("optional")]
        done = len(ops) - len(todo)
        c.info("[backup] %d/%d reads complete" % (done, len(ops)))
        return "done" if not todo else "retry"

    prog = progress.start(ctx, "backup", ops, is_done=is_read)
    try:
        v = r.run("backup", make_lines, on_result)
    finally:
        prog.stop()
    if v == "dry-run":
        return unit
    finalize_backup(ctx, unit, g, ops, pending=pending,
                    note=("repaired %s (re-read %s; every other file from the original backup)"
                          % (",".join(missing), now_iso())) if repair and missing else None)
    if ran["sessions"]:
        c.human("UNPLUG the USB cable. The unit is off.")
    c.info("Next: kit verify-backup  (a second session re-reads the small partitions and compares)")
    return unit


def finalize_backup(ctx, unit, g, ops, method="brom-da", date=None, pending=False, note=None):
    c = ctx.console
    bk = unit.backup
    for o in ops:                                                     # double reads must match
        if o.get("verify_of"):
            if pending and not os.path.exists(o["out"]):
                continue                                              # compared by the earlier finalize
            if sha256_file(o["out"]) != sha256_file(o["verify_of"]):
                n = os.path.basename(o["verify_of"])
                keep = makedirs_private(os.path.join(bk, ".mismatch", ts_compact()))
                os.replace(o["verify_of"], os.path.join(keep, "first-" + n))   # kept for inspection, never deleted
                os.replace(o["out"], os.path.join(keep, "second-" + n))
                raise StageError("backup: %s differs between its two reads; both kept in %s. Re-run 'kit backup': "
                                 "it reads that partition again (twice, in one session)" % (n, keep))
    for name in sorted({o["assemble"] for o in ops if o.get("assemble")}):   # assemble chunked partitions
        parts = sorted([o for o in ops if o.get("assemble") == name], key=lambda o: o["tag"])
        out = os.path.join(bk, name + ".bin")
        if pending and _joined(parts[0]) and not all(os.path.exists(o["out"]) for o in parts):
            continue                                                  # joined by the earlier finalize
        with open(out + ".tmp", "wb") as w:
            for o in parts:
                with open(o["out"], "rb") as f:
                    shutil.copyfileobj(f, w, 16 * MiB)
        os.replace(out + ".tmp", out)
        if os.path.getsize(out) != g.get(name).size:
            raise StageError("backup: assembled %s has the wrong size" % name)
        for o in parts:
            os.remove(o["out"])
    shutil.rmtree(os.path.join(bk, ".chunks"), ignore_errors=True)
    shutil.rmtree(os.path.join(bk, ".verify"), ignore_errors=True)
    for n in (".state", "hwparam.json"):
        p = os.path.join(bk, n)
        if os.path.isfile(p) and not os.path.islink(p):
            os.remove(p)
    problems = []                                  # sanity: seccfg, gpt, vbmeta, super are non-zero and parse
    try:
        bg = gptmod.load_gpt(os.path.join(bk, "gpt.bin"))
        if not gptmod.same_layout(bg, g):
            problems.append("backup gpt.bin layout differs from identify/gpt.bin")
    except gptmod.GptError as e:
        problems.append("gpt.bin: %s" % e)
    sec = open(os.path.join(bk, "seccfg.bin"), "rb").read(0x400)
    if sec.count(0) == len(sec) or sec[:4] != b"MMMM":
        problems.append("seccfg.bin is zero or has no MMMM magic")
    # vbmeta: the active slot's three must be valid. The other slot may be valid, or entirely zero: a unit
    # that has only ever used one slot (no OTA yet) has an erased other slot (unit 2, 2026-12-20: slot _b).
    active = misctool.active_slot(misctool.decode(open(os.path.join(bk, "misc.bin"), "rb").read()))
    vb_state = {}
    for s in ("a", "b"):
        names = [v for v in VBMETAS if v.endswith("_" + s)]
        heads = {}
        for v in names:
            with open(os.path.join(bk, v + ".bin"), "rb") as f:
                heads[v] = f.read(4)
        if all(h == b"AVB0" for h in heads.values()):
            vb_state[s] = "valid"
        elif all(_all_zero(os.path.join(bk, v + ".bin")) for v in names):
            vb_state[s] = "empty"
        else:
            vb_state[s] = "bad"
            problems += ["%s.bin has no AVB0 magic (and is not empty)" % v for v, h in heads.items() if h != b"AVB0"]
    if active and vb_state.get(active) == "empty":
        problems.append("the active slot _%s has empty vbmeta partitions" % active)
    if "valid" not in vb_state.values():
        problems.append("no slot has valid vbmeta partitions")
    empty_slots = ["_" + s for s, st in sorted(vb_state.items()) if st == "empty"]
    sup = os.path.join(bk, "super.bin")
    try:
        lpmod.parse_lp(sup)
    except lpmod.LpError as e:
        problems.append("super.bin: %s" % e)
    if problems:
        raise StageError("backup sanity check failed:\n  " + "\n  ".join(problems))
    for es in empty_slots:
        c.info("[backup] slot %s is empty (its vbmeta partitions are all zeros): normal for a unit that has "
               "only ever used slot _%s. Kept as is; a restore writes the zeros back." % (es, active or "?"))
    c.info("[backup] hashing %d files ..." % len([f for f in os.listdir(bk) if f.endswith(".bin")]))
    sums = []
    for f in sorted(os.listdir(bk)):
        if f.endswith(".bin"):
            sums.append("%s  %s" % (sha256_file(os.path.join(bk, f)), f))
    with open(os.path.join(bk, "SHA256SUMS"), "w") as f:
        f.write("\n".join(sums) + "\n")
    m = misctool.decode(open(os.path.join(bk, "misc.bin"), "rb").read())
    slot = misctool.active_slot(m)
    with open(os.path.join(bk, "BACKUP_INFO"), "w") as f:
        f.write("# per-unit: never commit\nformat_version=1\ndate_utc=%s\nmethod=%s\n"
                "tool=mtkclient-patched (total3-backup-kit)\nstorage=emmc\nsector_size=512\n"
                "current_slot=%s\nsuper_partial=0\nsuper_bytes=%d\nunit_id=%s\n"
                % (date or now_iso(), "brom-da" if method == "brom-da" else "other", ("_" + slot) if slot else "",
                   os.path.getsize(sup), unit.id))
    s = sv4.SeccfgV4(sec)
    man = mtk_manifest(ctx)
    pl = unit.info().get("preloader")
    with open(os.path.join(bk, "KIT_INFO"), "w") as f:
        f.write("# What made this backup (per-unit directory: never commit). How to restore: docs/RESTORE.md\n"
                "kit=total3-backup-kit %s\nmtkclient=%s %s (patched tree %s)\npreloader=%s sha256=%s\n"
                "seccfg_at_backup=lock_state=%d +0x10=%d\nfiles=%d\nempty_slot=%s\n%s" % (
                    kit_commit(), man.get("tag", "?"), man.get("commit", "?")[:12],
                    man.get("patched_tree_sha256", "?")[:16], os.path.basename(pl or "?"),
                    sha256_file(pl) if pl and os.path.exists(pl) else "?", s.lock_state, s.crit, len(sums),
                    ",".join(empty_slots) or "-", ("note=%s\n" % note) if note else ""))
    unit.stage_done("backup", files=len(sums), super_bytes=os.path.getsize(sup), method=method,
                    seccfg="lock_state=%d +0x10=%d" % (s.lock_state, s.crit), by="total3-backup-kit",
                    empty_slots=empty_slots)
    c.info("backup complete: %s (%d files, SHA256SUMS + BACKUP_INFO + KIT_INFO written)" % (bk, len(sums)))


# ================================================================================== verify-backup
def check_sums(c, bk):
    """Re-hash every file listed in SHA256SUMS. Returns (ok_count, bad_list, missing_list)."""
    sums = os.path.join(bk, "SHA256SUMS")
    if not os.path.exists(sums):
        raise StageError("%s has no SHA256SUMS" % bk)
    ok, bad, missing = 0, [], []
    rows = [l.split() for l in open(sums) if l.strip()]
    for i, (h, n) in enumerate(rows, 1):
        p = os.path.join(bk, n)
        if not os.path.exists(p):
            missing.append(n)
        elif sha256_file(p) != h:
            bad.append(n)
        else:
            ok += 1
        if i % 10 == 0 or i == len(rows):
            c.info("  hashed %d/%d" % (i, len(rows)))
    return ok, bad, missing


def stage_verify_backup(ctx, unit=None):
    c = ctx.console
    if ctx.backup_dir:                       # offline check of any copy (an external drive, a restore source)
        bk = os.path.abspath(os.path.expanduser(ctx.backup_dir))
        c.step("verify-backup (offline): re-hash every file of %s against its SHA256SUMS" % bk)
        ok, bad, missing = check_sums(c, bk)
        if bad or missing:
            raise StageError("%s: %d ok, %d MISMATCH %s, %d missing %s" % (bk, ok, len(bad), bad[:8], len(missing),
                                                                         missing[:8]))
        c.info("verify-backup: %s: all %d files match SHA256SUMS" % (bk, ok))
        return None
    unit = unit or resolve(ctx.unit)
    if not unit.is_done("backup"):
        raise StageError("no complete backup for %s: run 'kit backup' first" % unit.id)
    bk = unit.backup
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    sums = dict(reversed(l.split()) for l in open(os.path.join(bk, "SHA256SUMS")) if l.strip())
    if ctx.offline:
        c.step("verify-backup %s (offline): re-hash the backup files" % unit.id)
        ok, bad, missing = check_sums(c, bk)
        if bad or missing:
            raise StageError("backup files changed on disk: %d MISMATCH %s, %d missing %s" % (
                len(bad), bad[:8], len(missing), missing[:8]))
        c.info("verify-backup: all %d files match SHA256SUMS" % ok)
        return unit
    tag = ts_compact()
    vdir = makedirs_private(unit.p("verify", tag))
    ops = []
    for p in g.parts:
        if p.name in EXCLUDE_BACKUP or p.name + ".bin" not in sums:
            continue
        if p.size <= 64 * MiB or ctx.full or p.name in ALWAYS_VERIFY:
            for i, off in enumerate(range(0, p.size, READ_CHUNK)):
                ln = min(READ_CHUNK, p.size - off)
                o = os.path.join(vdir, "%s.%04d" % (p.name, i))
                ops.append({"part": p.name, "out": o, "off": off, "size": ln,
                            "line": mtkscript.line_read(p.name, o, offset=off if p.size > READ_CHUNK else None,
                                                        length=ln if p.size > READ_CHUNK else None)})
        elif p.name == "super":                   # LP metadata and the first stock extents
            o = os.path.join(vdir, "super.head")
            ops.append({"part": "super", "out": o, "off": 0, "size": 64 * MiB,
                        "line": mtkscript.line_read("super", o, offset=0, length=64 * MiB)})
    ops.append({"part": "gpt", "out": os.path.join(vdir, "gpt.0000"), "off": 0, "size": 0x16000,
                "line": mtkscript.line_read("gpt", os.path.join(vdir, "gpt.0000"))})
    total = sum(o["size"] for o in ops)
    c.step("verify-backup %s: second BROM session, %d reads, %s (about %s); compares with the backup" % (
        unit.id, len(ops), fmt_bytes(total), fmt_dur(total / (MBps * 1e6))))
    batmod.gate(ctx, adb_device(ctx, any_entry=True), "verify-backup (read-only)", enforce=False)
    r = runner_for(ctx, unit, "verify-" + tag, expect_unit=unit.id, preloader=preloader_for(ctx, unit),
                   extra_scrub={vdir})

    def make_lines(n):
        todo = [o for o in ops if not _read_done(o)]
        return [o["line"] for o in todo] + [end_line(ctx, final=False)] if todo else []

    def on_result(res):
        todo = [o for o in ops if not _read_done(o)]
        c.info("[verify-backup] %d/%d reads complete" % (len(ops) - len(todo), len(ops)))
        return "done" if not todo else "retry"

    prog = progress.start(ctx, "verify-backup", ops)
    try:
        v = r.run("verify-backup", make_lines, on_result)
    finally:
        prog.stop()
    if v == "dry-run":
        return unit
    results = {"same": [], "volatile_changed": [], "MISMATCH": []}
    for o in ops:
        src = os.path.join(bk, o["part"] + ".bin")
        a = sha256_file(o["out"])
        b = sha256_file(src, offset=o["off"], length=o["size"])
        key = "%s@0x%x+0x%x" % (o["part"], o["off"], o["size"])
        if a == b:
            results["same"].append(key)
        elif o["part"] in VOLATILE:
            results["volatile_changed"].append(key)
        else:
            results["MISMATCH"].append(key)
    report = {"time": now_iso(), "full": bool(ctx.full), "reads": len(ops), "bytes": total,
              "same": len(results["same"]), "volatile_changed": results["volatile_changed"],
              "mismatch": results["MISMATCH"], "kit": kit_commit()}
    write_json_atomic(os.path.join(vdir, "report.json"), report)
    if not ctx.keep:
        for o in ops:                               # the re-reads are copies of per-unit secrets: drop them
            try:
                os.remove(o["out"])
            except OSError:
                pass
    c.info("verify-backup: %d identical, %d volatile changed %s, %d MISMATCH %s" % (
        len(results["same"]), len(results["volatile_changed"]), results["volatile_changed"][:6],
        len(results["MISMATCH"]), results["MISMATCH"][:6]))
    if results["MISMATCH"]:
        raise StageError("verify-backup: the device differs from the backup in non-volatile partitions %s. "
                         "Do NOT modify the unit. Re-run 'kit backup --force' and verify again." % results["MISMATCH"][:8])
    if results["volatile_changed"]:
        c.warn("volatile partitions changed (expected only if the unit booted since the backup): %s"
               % results["volatile_changed"])
    unit.stage_done("verify-backup", report=os.path.join(vdir, "report.json"), same=len(results["same"]),
                    volatile_changed=len(results["volatile_changed"]), full=bool(ctx.full))
    c.human("UNPLUG the USB cable. The unit is off.")
    c.info("Next: kit copy --to /path/on/another/drive  (a verified second copy), then 'kit status'")
    return unit


# =========================================================================================== copy
def stage_copy(ctx, unit=None):
    """Copy the unit's backup to another path (a backup of the backup), verify every file against SHA256SUMS,
    and record the copy in unit.json. Any directory outside the unit's own folder will do, on the same disk
    or not (user, 2026-12-20, K15). Never overwrites an existing different file."""
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    if not unit.is_done("backup"):
        raise StageError("no complete backup for %s" % unit.id)
    if not ctx.to:
        raise StageError("copy needs --to DIR (any directory outside %s)" % unit.dir)
    bk = unit.backup
    dst = os.path.join(os.path.abspath(os.path.expanduser(ctx.to)), unit.id)
    if os.path.realpath(dst).startswith(os.path.realpath(unit.dir) + os.sep):
        raise StageError("refusing: the copy must live outside %s" % unit.dir)
    names = [l.split()[1] for l in open(os.path.join(bk, "SHA256SUMS")) if l.strip()]
    extra = ["SHA256SUMS", "BACKUP_INFO", "KIT_INFO"]
    size = sum(os.path.getsize(os.path.join(bk, n)) for n in names)
    c.step("copy %s: %d files, %s -> %s" % (unit.id, len(names), fmt_bytes(size), os.path.join(dst, "backup")))
    if ctx.dry_run:
        return unit
    probe = os.path.dirname(dst)                     # a destination that does not exist yet: ask its nearest
    while not os.path.exists(probe):                 # existing parent for the free space
        probe = os.path.dirname(probe)
    st = os.statvfs(probe)
    if st.f_bavail * st.f_frsize < size + (1 << 30):
        raise StageError("not enough free space at %s (%s needed)" % (ctx.to, fmt_bytes(size)))
    out = makedirs_private(os.path.join(dst, "backup"))
    for sub in ("identify", "preloader"):            # what a restore needs besides the images
        if os.path.isdir(unit.p(sub)):
            shutil.copytree(unit.p(sub), os.path.join(dst, sub), dirs_exist_ok=True)
    for f in ("unit.json", "stages.json"):
        if os.path.exists(unit.p(f)):
            shutil.copy2(unit.p(f), os.path.join(dst, f))
    for i, n in enumerate(names + [x for x in extra if os.path.exists(os.path.join(bk, x))], 1):
        s, d = os.path.join(bk, n), os.path.join(out, n)
        if os.path.exists(d) and os.path.getsize(d) == os.path.getsize(s) and n not in extra:
            continue                                  # resumed copy: hashed below anyway
        shutil.copyfile(s, d + ".tmp")
        with open(d + ".tmp", "rb") as fh:
            os.fsync(fh.fileno())
        os.chmod(d + ".tmp", 0o600)
        os.replace(d + ".tmp", d)
        if i % 10 == 0:
            c.info("  copied %d/%d" % (i, len(names)))
    c.info("[copy] verifying the copy against SHA256SUMS ...")
    ok, bad, missing = check_sums(c, out)
    if bad or missing:
        raise StageError("copy at %s does not verify: %d MISMATCH %s, %d missing %s" % (
            out, len(bad), bad[:8], len(missing), missing[:8]))
    copies = [x for x in unit.info().get("copies", []) if x.get("path") != out]
    copies.append({"path": out, "verified": now_iso(), "files": ok, "bytes": size})
    unit.update_info(copies=copies)
    c.info("copy verified: %s (%d files)" % (out, ok))
    return unit


# ========================================================================================= status
def stage_status(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    info, st = unit.info(), unit.stages()
    sec = info.get("seccfg", {})
    c.info("unit %s  (dir %s)" % (unit.id, unit.dir))
    c.info("  identified  %s   seccfg lock_state=%s +0x10=%s   active slot %s" % (
        st.get("identify", {}).get("done", "-"), sec.get("lock_state"), sec.get("dmverity_flag_0x10"),
        info.get("misc_active_slot")))
    c.info("  hardware    %s%s" % (info.get("hardware", {}), "  DIFFERS from reference: %s" % info["hardware_differs_from_reference"]
                                  if info.get("hardware_differs_from_reference") else ""))
    c.info("  preloader   %s" % info.get("preloader"))
    for k in ("backup", "verify-backup"):
        c.info("  %-11s %s" % (k, json.dumps(st.get(k)) if st.get(k) else "-"))
    copies = info.get("copies", [])
    for x in copies:
        c.info("  copy        %s  verified %s" % (x["path"], x["verified"]))
    car = read_json(unit.p("carrier.json"))
    c.info("  carrier     %s" % (("%s %s apn=%s (%s)" % (car.get("name"), "/".join(car.get("sim_numeric", [])),
                                                         car.get("apn", {}).get("apn"), car.get("status")))
                                 if car else "- (kit carrier)"))
    gate = {"backup": unit.is_done("backup"), "verified on the device": unit.is_done("verify-backup"),
            "second copy (kit copy --to DIR)": bool(copies)}
    missing = [k for k, v in gate.items() if not v]
    if missing:
        c.info("SAFE TO MODIFY THIS UNIT: NO. Missing: %s" % ", ".join(missing))
    else:
        c.info("SAFE TO MODIFY THIS UNIT: yes (backup, device-verified, %d verified copy/copies). provision.sh can "
               "take over from this unit directory." % len(copies))
    return unit


# ======================================================================================== restore
POWER_PROMPT = "press POWER 2-3 s; if the screen stays dark or USB shows 0e8d:2001, hold POWER ~10 s"
DA_HINT = ("USB shows 0e8d:2001: the unit is stuck in MediaTek DA mode. Hold POWER ~10 s until it is off, "
           "then press POWER 2-3 s to boot.")


def power_on_prompt(ctx, what="the final step"):
    c = ctx.console
    if ctx.reboot_mode == "off":
        c.info("%s powered the unit OFF cleanly (stock 'reset')." % what)
    else:
        c.info("%s sent 'da reboot %s' (UNRELIABLE on K1352: it may power off or stay in DA mode 0e8d:2001)."
               % (what, ctx.reboot_mode))
    c.human(POWER_PROMPT)
    if "2001" in host_usb_ids():
        c.human(DA_HINT)


def stage_restore(ctx, unit=None):
    """The pipeline's restore (provlib/stages.py stage_restore, 2026-12-19), unchanged in substance:
    boot chain + super + misc (compare before write), metadata/userdata head wipe, seccfg LAST (relock),
    only after 'da seccfgclean verifyfile' proves the backup seccfg validates with this unit's key."""
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    bk = unit.backup
    if not unit.is_done("backup") and not ctx.dry_run:
        raise StageError("no complete backup for %s" % unit.id)
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    if not ctx.dry_run:
        c.info("[restore] verifying backup SHA256SUMS (super included) ...")
        for line in open(os.path.join(bk, "SHA256SUMS")):
            h, n = line.split()
            if sha256_file(os.path.join(bk, n)) != h:
                raise StageError("backup file %s does not match SHA256SUMS: refusing to restore" % n)
    names = [n for n in RESTORE_DEFAULT if n in g.by_name]
    if ctx.full:
        names += [p.name for p in g.parts if p.name not in names and p.name not in mtkscript.NEVER_WRITE
                  and p.name not in ("seccfg", "userdata", "metadata", "gpt") and
                  (ctx.with_calibration or p.name not in CALIBRATION)]
    sl = ctx.slice_mib * MiB
    ops = []
    for n in names:
        f = os.path.join(bk, n + ".bin")
        if not os.path.exists(f):
            raise StageError("backup has no %s.bin" % n)
        o, _ = planmod.plan_image(n, g.get(n).size, f, sl, "r_" + n)
        for x in o:
            x["cmpfirst"] = True
        ops += o
    ops += [planmod.plan_wipe(p, g.get(p).size, ctx.wipe_mib * MiB, "wipe_" + p) for p in ("metadata", "userdata")]
    relock = not ctx.keep_unlocked
    if relock:
        o, _ = planmod.plan_image("seccfg", g.get("seccfg").size, os.path.join(bk, "seccfg.bin"), sl, "r_seccfg")
        ops += o                                    # LAST: only after every other partition is stock
    s = sv4.SeccfgV4(open(os.path.join(bk, "seccfg.bin"), "rb").read(0x200))
    c.step("restore %s from %s: %d partitions%s, %s; seccfg %s" % (
        unit.id, bk, len(names), " (+calibration)" if ctx.with_calibration else "",
        fmt_bytes(sum(x["length"] for x in ops)),
        ("restored LAST (lock_state=%d +0x10=%d)" % (s.lock_state, s.crit)) if relock else "kept (unlocked)"))
    batmod.gate(ctx, adb_device(ctx, any_entry=True), "restore")
    if not ctx.dry_run and not confirm(c, "DESTRUCTIVE: restore stock partitions on unit %s%s?" % (
            unit.id, " and RELOCK seccfg" if relock and s.lock_state == 1 else ""), ctx.yes):
        raise StageError("not confirmed")
    sess = makedirs_private(unit.p("sessions", "restore"))
    st = planmod.OpState(os.path.join(sess, "state.json"), ops)
    journal = os.path.join(sess, "journal.jsonl")
    writable = mtkscript.FLASH_WRITABLE | mtkscript.RESTORE_EXTRA
    r = runner_for(ctx, unit, "restore", expect_unit=unit.id, preloader=preloader_for(ctx, unit),
                   validate_kw={"writable": writable})
    flags = {"final": False}

    def make_lines(n):
        pend = st.pending()
        if not pend and flags["final"]:
            return []
        lines = ["da expectunit %s" % unit.id]
        if relock and any(o["part"] == "seccfg" for o in pend):
            lines.append("da seccfgclean verifyfile --file %s --result %s" % (
                os.path.join(bk, "seccfg.bin"), os.path.join(sess, "seccfg_verifyfile_%02d.json" % n)))
        return lines + [mtkscript.line_wslice(o, journal) for o in pend] + [end_line(ctx)]

    def on_result(res):
        st.merge_journal(journal)
        if any(l.startswith("CLIP-SECCFG REFUSED") for l in res.clip):
            return "abort:the backup seccfg.bin does not validate on this unit; not relocking (use --keep-unlocked)"
        flags["final"] = flags["final"] or any(l.startswith("CLIP-REBOOT") for l in res.clip)
        st.save()
        done, tot, k, m = st.progress()
        c.info("[restore] verified %d/%d ops" % (k, m))
        if st.exhausted():
            return "abort:op(s) failed verification repeatedly"
        return "done" if not st.pending() and flags["final"] else "retry"

    v = r.run("restore", make_lines, on_result)
    if v != "dry-run":
        unit.stage_done("restore", relocked=relock)
        power_on_prompt(ctx, "restore")
        c.info("Stock firmware: the first boot formats /data (factory reset).")
    return unit
