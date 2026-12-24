"""Pipeline stages: deps, identify, backup, build, flash, verify, restore, all."""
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
from . import delta as deltamod
from . import gpt as gptmod
from . import images, lp as lpmod, misctool, mtkscript, plan as planmod, seccfg_v4 as sv4
from .common import (ADB, FACTORY_BUILD, FASTBOOT, FLASH_ROOT, KNOWN_PRELOADER, MTK_PKG_ROOT, PROV_ROOT, UNITS_ROOT, POLL_SECS,
                     mtk_usb_ids,
                     MiB, StageError, confirm, fmt_bytes, fmt_dur, makedirs_private, now_iso, read_json,
                     sha256_file, ts_compact, write_json_atomic)
from .session import Runner
from .sparse import open_image
from .unit import Unit, resolve

EXCLUDE_BACKUP = {"userdata", "mrdump"}
DOUBLE_READ = {"seccfg", "misc", "gpt", "vbmeta_a", "vbmeta_b", "vbmeta_system_a", "vbmeta_system_b",
               "vbmeta_vendor_a", "vbmeta_vendor_b", "lk_a", "lk_b", "init_boot_a", "init_boot_b", "boot_a",
               "boot_b", "vendor_boot_a", "vendor_boot_b", "dtbo_a", "dtbo_b", "tee_a", "tee_b", "proinfo",
               "nvram", "nvdata", "nvcfg", "protect1", "protect2", "para"}
VBMETAS = ["vbmeta_a", "vbmeta_b", "vbmeta_system_a", "vbmeta_system_b", "vbmeta_vendor_a", "vbmeta_vendor_b"]
LOGOS = ["logo_a", "logo_b"]      # LK boot logo: written only when the build has them (build --logo)
# restore: logo_a/logo_b too, so a custom logo (signature no longer valid) is never left behind a relock
RESTORE_DEFAULT = VBMETAS + ["lk_a", "lk_b", "boot_a", "boot_b", "vendor_boot_a", "vendor_boot_b", "dtbo_a",
                             "dtbo_b", "init_boot_a", "init_boot_b", "tee_a", "tee_b", "gz_a", "gz_b", "scp_a",
                             "scp_b", "sspm_a", "sspm_b", "spmfw_a", "spmfw_b", "md1img_a", "md1img_b"] + LOGOS + [
                             "super", "misc"]
CALIBRATION = {"nvram", "nvdata", "nvcfg", "protect1", "protect2", "proinfo"}
READ_CHUNK = 256 * MiB
MODEL_LAYOUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_k1352_layout.json")
MBps = 10.0      # measured 2026-12-18: 1 GiB of super read in ~105 s including the DA upload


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


def _all_zero(path, block=4 * MiB):
    """True for a partition dump that is entirely zero bytes (a slot the unit has never used)."""
    try:
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(block), b""):
                if b.count(0) != len(b):
                    return False
        return True
    except OSError:
        return False


def ensure_slot(ctx, unit):
    """--slot defaults to the unit's own active slot (its backup's BACKUP_INFO, else identify's misc)."""
    if getattr(ctx, "slot", None):
        return ctx.slot
    slot, why = None, ""
    try:
        for line in open(os.path.join(unit.backup, "BACKUP_INFO")):
            k, _, v = line.strip().partition("=")
            if k == "current_slot" and v.lstrip("_") in ("a", "b"):
                slot, why = v.lstrip("_"), "BACKUP_INFO current_slot"
    except OSError:
        pass
    if not slot:
        s = (unit.info() or {}).get("misc_active_slot")
        if s in ("a", "b"):
            slot, why = s, "identify (misc)"
    if not slot:
        raise StageError("cannot tell %s's active slot (no BACKUP_INFO / identify): pass --slot a|b" % unit.id)
    ctx.slot = slot
    ctx.console.info("slot _%s: the unit's active slot (from %s; --slot overrides)" % (slot, why))
    return slot


def preloader_for(ctx, unit=None):
    """An explicit --preloader always wins; else the one recorded for the unit (the preloader its
    identify session succeeded with); else the known r2351 file."""
    if ctx.preloader:
        return ctx.preloader
    return unit.preloader(KNOWN_PRELOADER) if unit else KNOWN_PRELOADER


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
    return Runner(ctx.console, sess, mtkp=ctx.mtkp, preloader=preloader or preloader_for(ctx, unit),
                  pkg_root=ctx.pkg_root, expect_unit=expect_unit, max_attempts=ctx.max_attempts,
                  wait_timeout=ctx.wait_timeout, entry=entry, adb_serial=serial, dry_run=ctx.dry_run,
                  yes=ctx.yes, unplug_grace=ctx.unplug_grace, brownout_window=ctx.brownout_window,
                  brownout_drops=ctx.brownout_drops, **kw)


def end_line(ctx, final=True, entry="human"):
    """Last script line. Final flash/restore sessions use --reboot-mode (default 'off' = stock 'reset', a
    clean power-off, then the human presses POWER). Intermediate sessions (identify, backup) always power
    off, so the next session starts with the plug-in ritual."""
    if final:
        return "da reboot %s" % ctx.reboot_mode if ctx.reboot_mode != "off" else "reset"
    return "reset"           # home/wdt are unreliable on K1352 (2026-12-18/19): a clean power-off is predictable


# =========================================================================================== deps
UDEV_RULE = "/etc/udev/rules.d/70-clip-provision-mtk.rules"


def _udev_ok(user_groups):
    files = []
    for d in ("/etc/udev/rules.d", "/usr/lib/udev/rules.d", "/lib/udev/rules.d"):
        if os.path.isdir(d):
            files += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".rules")]
    hits = []
    for f in files:
        try:
            for line in open(f, errors="replace"):
                if "0e8d" in line.lower() and not line.lstrip().startswith("#"):
                    hits.append((f, line.strip()))
        except OSError:
            pass
    for f, l in hits:
        m = re.search(r'GROUP="([^"]+)"', l)
        if 'MODE="0666"' in l or (m and m.group(1) in user_groups):
            return True, "%s grants group/world access" % f
    if any("uaccess" in l for _, l in hits):
        return None, "only TAG+=\"uaccess\" rules (%s): access depends on an active local seat, not SSH" % (
            ", ".join(sorted({os.path.basename(f) for f, _ in hits})))
    return False, "no udev rule for idVendor 0e8d"


def stage_deps(ctx):
    c = ctx.console
    c.step("deps: host tools, udev, ModemManager, groups, Python deps, mtkclient v2")
    me = pwd.getpwuid(os.getuid()).pw_name
    groups = {g.gr_name for g in grp.getgrall() if me in g.gr_mem} | {grp.getgrgid(os.getgid()).gr_name}
    checks, fixes = [], []

    def chk(name, ok, detail, fix=None):
        checks.append((name, ok, detail))
        if not ok and fix:
            fixes.append((name, fix))

    chk("python3>=3.9", sys.version_info >= (3, 9), sys.version.split()[0])
    for t, must in (("adb", True), ("fastboot", True), ("lsusb", False), ("udevadm", True), ("sha256sum", True),
                    ("lz4", False), ("timeout", True)):
        chk("tool " + t, _which(t) or (None if not must else False), shutil.which(t) or "missing")
    rc, out = _run([sys.executable, "-c", "import usb.core, serial, Cryptodome; print('ok')"])
    chk("python deps (pyusb, pyserial, pycryptodomex)", rc == 0 and out.endswith("ok"), out[-120:])
    v2 = os.path.join(ctx.pkg_root, "mtkclient", "mtk.py")
    chk("patched mtkclient (the repo's pinned build)", os.path.isfile(v2), ctx.pkg_root,
        [sys.executable, os.path.join(PROV_ROOT, "..", "mtkclient", "build_mtkclient.py")])
    if os.path.isfile(v2):
        tmp = os.path.join(ctx.staging, "deps_parsecheck.mtks")
        with open(tmp, "w") as f:
            f.write("da expectunit k1352-0000000000000000\nda seccfgclean check --result /tmp/x.json\n"
                    "r seccfg /tmp/x.bin --length 0x200\nda reboot home\n")
        ok, out = mtkscript.parsecheck(tmp, ctx.pkg_root)
        chk("mtkclient v2 parser (imports + extensions)", ok, out.splitlines()[-1] if out else "")
    chk("reference preloader (optional: each unit's own is used)", os.path.isfile(preloader_for(ctx)) or None,
        preloader_for(ctx) or "-")
    ok, why = _udev_ok(groups)
    grp_name = "uucp" if "uucp" in groups else ("plugdev" if "plugdev" in groups else
                                                ("dialout" if "dialout" in groups else None))
    rule = ('# Clip Total 3 provisioning (provision/flash): MediaTek preloader/BROM/DA over USB\n'
            'SUBSYSTEM=="usb", ATTR{idVendor}=="0e8d", MODE="%s"%s, TAG+="uaccess"\n'
            'SUBSYSTEM=="tty", ATTRS{idVendor}=="0e8d", MODE="%s"%s, TAG+="uaccess"\n') % (
        "0660" if grp_name else "0666", (', GROUP="%s"' % grp_name) if grp_name else "",
        "0660" if grp_name else "0666", (', GROUP="%s"' % grp_name) if grp_name else "")
    chk("udev access to 0e8d (%s)" % me, ok, why,
        ("udev", rule) if not ok else None)
    rc, out = _run(["systemctl", "is-active", "ModemManager"])
    mm_active = out.strip() == "active"
    chk("ModemManager inactive", not mm_active, out or "not installed",
        ["sudo", "systemctl", "stop", "ModemManager"] if mm_active else None)
    rc, out = _run(["systemctl", "is-active", "brltty"])
    chk("brltty inactive", out.strip() != "active", out or "not installed",
        ["sudo", "systemctl", "stop", "brltty"] if out.strip() == "active" else None)
    chk("user groups", bool(grp_name) or None, "%s in %s" % (me, ",".join(sorted(groups))))
    st = os.statvfs(makedirs_private(UNITS_ROOT))
    free = st.f_bavail * st.f_frsize
    chk("free space in %s >= 40 GiB" % UNITS_ROOT, free >= 40 << 30, fmt_bytes(free))
    rc, out = _run(["pgrep", "-af", "mtkclient/mtk.py"])
    chk("no other mtkclient running", rc != 0, out.replace("\n", " | ")[:200] or "none")
    fl = os.path.join(PROV_ROOT, "..", "setup", "check_flasher.sh")       # image factory: tools, cache, builds
    if os.path.isfile(fl):
        rc, out = _run(["bash", fl], timeout=120)
        chk("flasher toolchain (setup/check_flasher.sh)", rc == 0,
            "OK" if rc == 0 else "; ".join(l.strip() for l in out.splitlines() if "[FAIL]" in l)[:400])
    width = max(len(n) for n, _, _ in checks)
    bad = 0
    for n, ok, d in checks:
        tag = "OK  " if ok else ("WARN" if ok is None else "FAIL")
        bad += ok is False
        c.info("  [%s] %-*s  %s" % (tag, width, n, d))
    for name, fix in fixes:
        if isinstance(fix, tuple) and fix[0] == "udev":
            cmds = [["sudo", "tee", UDEV_RULE], ["sudo", "udevadm", "control", "--reload-rules"],
                    ["sudo", "udevadm", "trigger", "--subsystem-match=usb", "--attr-match=idVendor=0e8d"]]
            c.info("  fix for %s: install %s:\n%s" % (name, UDEV_RULE, fix[1]))
            if ctx.dry_run:
                c.info("  DRY-RUN: " + " ; ".join(" ".join(x) for x in cmds))
                continue
            if confirm(c, "Install the udev rule with sudo?", ctx.yes):
                p = subprocess.run(cmds[0], input=fix[1].encode(), stdout=subprocess.DEVNULL)
                for x in cmds[1:]:
                    subprocess.run(x)
                c.info("  installed (rc %d). Re-plug the unit if it is connected." % p.returncode)
                bad -= 1
        else:
            c.info("  fix for %s: %s" % (name, " ".join(fix)))
            if ctx.dry_run:
                continue
            if confirm(c, "Run it now?", ctx.yes):
                rc = subprocess.run(fix).returncode
                c.info("  rc %d" % rc)
                bad -= rc == 0
    if bad > 0:
        raise StageError("deps: %d check(s) failed (see FAIL above)" % bad)
    c.info("deps OK")


# ======================================================================================= identify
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
    used_pl = preloader_for(ctx)
    r = Runner(c, stg, mtkp=ctx.mtkp, preloader=used_pl, pkg_root=ctx.pkg_root,
               max_attempts=ctx.max_attempts, wait_timeout=ctx.wait_timeout,
               entry=entry, adb_serial=serial, dry_run=ctx.dry_run,
               yes=ctx.yes, unplug_grace=ctx.unplug_grace, brownout_window=ctx.brownout_window,
               brownout_drops=ctx.brownout_drops)
    batmod.gate(ctx, serial, "identify (read-only)", enforce=False)

    def ok_files():
        return (os.path.exists(files["gpt"]) and os.path.getsize(files["gpt"]) >= 34 * 512
                and os.path.exists(files["seccfg"]) and os.path.getsize(files["seccfg"]) == 0x400
                and os.path.exists(files["misc"]) and os.path.getsize(files["misc"]) >= 0x8040)

    def on_result(res):
        if res.dram_fail:
            return ("abort:DRAM setup failed with preloader %s. This unit may need its own preloader: "
                    "run 'provision.sh identify --dump-preloader'." % used_pl)
        return "done" if ok_files() and res.unit_seen else "retry"

    if ctx.dump_preloader:
        dump_unit_preloader(ctx, stg)
        used_pl = r.preloader = ctx.preloader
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
    chk = read_json(unit.p("identify", "seccfg_check.json"), {}) or {}
    shutil.move(stg, unit.p("sessions", os.path.basename(stg)))
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    sec = sv4.SeccfgV4(open(unit.p("identify", "seccfg_head.bin"), "rb").read())
    misc = misctool.decode(open(unit.p("identify", "misc.bin"), "rb").read())
    model = gptmod.load_layout_json(MODEL_LAYOUT)
    info = {"hwcode": "0x707", "identified": now_iso(), "layout_matches_model": gptmod.same_layout(g, model),
            "partitions": len(g.parts), "seccfg": sec.summary(), "seccfg_store": sv4.store_info(
                open(unit.p("identify", "seccfg_head.bin"), "rb").read() + bytes(0x200)),
            "misc_active_slot": misctool.active_slot(misc), "misc_bcb_command": misc["bcb"]["command"],
            "seccfg_check": {k: chk.get(k) for k in ("status", "hwtype", "reproduce_ok", "action", "reason")}}
    # This session's DRAM setup worked with used_pl, so used_pl IS compatible: keep it for every later
    # session. The unit's own boot1 preloader is saved as a fallback only (pass it with --preloader).
    info["preloader"] = used_pl
    pl_note = "sessions use %s (proven by this session)" % os.path.basename(used_pl)
    b1 = unit.p("identify", "boot1.bin")
    if os.path.exists(b1):
        pl = images.preloader_from_boot1(open(b1, "rb").read())
        used = open(used_pl, "rb").read() if os.path.exists(used_pl) else b""
        if pl is not None:
            build = re.findall(rb"20\d{6}-\d{6}", pl)
            info["unit_preloader"] = {"name": images.bloader_name(pl), "sha256": hashlib.sha256(pl).hexdigest(),
                                      "build": build[0].decode() if build else None, "same_as_used": pl == used}
            if pl != used:
                path = unit.p("preloader", "preloader_unit.bin")
                with open(path, "wb") as f:
                    f.write(pl)
                info["unit_preloader"]["saved"] = path
                pl_note += "; boot1 holds a different build (%s), saved as a fallback" % (
                    info["unit_preloader"]["build"] or "?")
    unit.update_info(**info)
    unit.remember()
    unit.stage_done("identify", unit_id=uid)
    c.info("identify: unit %s  hwcode 0x707  seccfg lock_state=%s +0x10=%s  active slot %s  BCB '%s'  (%s)"
           % (uid, sec.lock_state, sec.crit, info["misc_active_slot"], info["misc_bcb_command"], pl_note))
    if chk.get("status") == "CHECKED":
        c.info("identify: seccfg hash path proven on the device: hwtype %s, hash reproduced byte for byte; "
               "clean unlock would %s" % (chk.get("hwtype"), chk.get("action")))
    else:
        c.warn("identify: seccfg check %s: %s -> 'flash' will refuse the clean unlock"
               % (chk.get("status", "missing"), chk.get("reason", "")))
    if not info["layout_matches_model"]:
        c.warn("GPT layout differs from the reference K1352 layout: plans use this unit's own GPT.")
    if sec.crit == 1:
        c.warn("seccfg +0x10 = 1 on this unit: LK will show the dm-verity screen; the flash stage's clean "
               "unlock clears it.")
    return unit


def dump_unit_preloader(ctx, stg):
    """Fallback when the known preloader's DRAM setup fails: mtkclient's own BROM preloader dump."""
    out = os.path.join(stg, "preloader_dumped.bin")
    cmd = [ctx.mtkp, "dumppreloader", "--filename", out]
    ctx.console.step("dump the unit's preloader from RAM (one BROM session)")
    if ctx.dry_run:
        ctx.console.info("DRY-RUN: MTK_FORCE_BYPASS=1 " + " ".join(cmd))
        return
    ctx.console.human("Unit OFF and UNPLUGGED; PLUG IN when told (no buttons).")
    p = subprocess.run(cmd, cwd=stg, env=dict(os.environ, MTK_FORCE_BYPASS="1"), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=ctx.wait_timeout)
    for n in (".state", "hwparam.json"):
        try:
            os.remove(os.path.join(stg, n))
        except OSError:
            pass
    if p.returncode != 0 or not os.path.exists(out):
        raise StageError("preloader dump failed (rc %d)" % p.returncode)
    ctx.preloader = out
    ctx.console.info("using the dumped preloader %s (%s)" % (out, images.bloader_name(open(out, "rb").read())))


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
                            "assemble": p.name, "line": mtkscript.line_read(p.name, o, offset=off, length=ln)})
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


def import_backup(ctx, unit, src):
    """Use an existing full dump of THIS unit as its backup (copied by default, hashed on both sides;
    --import-mode symlink links instead, but the image factory sizes files without following links).
    The source is never written.
    Refuses if the dump's ME_ID-derived unit id (hwparam.json, read but never printed) differs, or if
    its GPT layout differs from what 'identify' read from the device today."""
    c = ctx.console
    src = os.path.abspath(os.path.expanduser(src))
    bk = unit.backup
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    sg = gptmod.load_gpt(os.path.join(src, "gpt.bin"))
    if not gptmod.same_layout(g, sg):
        raise StageError("%s/gpt.bin layout differs from this unit's GPT (identify): not this model/unit" % src)
    hp = read_json(os.path.join(src, "hwparam.json"), {}) or {}
    if hp.get("meid"):
        from .redact import unit_id_from_meid
        if unit_id_from_meid(bytes.fromhex(hp["meid"])) != unit.id:
            raise StageError("%s was taken from a DIFFERENT unit (ME_ID hash mismatch): refusing" % src)
        c.info("[import] %s belongs to %s (ME_ID hash matches; raw ID not printed)" % (src, unit.id))
    elif not ctx.force:
        raise StageError("%s has no hwparam.json to prove which unit it came from; --force to accept" % src)
    missing = []
    for p in g.parts:
        f = os.path.join(src, p.name + ".bin")
        if p.name in EXCLUDE_BACKUP:
            continue
        if not os.path.exists(f):
            missing.append(p.name)
        elif os.path.getsize(f) != p.size:
            raise StageError("%s is %d bytes, GPT says %d" % (f, os.path.getsize(f), p.size))
    if missing:
        raise StageError("%s lacks %s" % (src, ", ".join(missing)))
    makedirs_private(bk)
    names = sorted(f for f in os.listdir(src) if f.endswith(".bin"))
    src_sha = {}
    for f in names:
        dst = os.path.join(bk, f)
        if os.path.lexists(dst):
            os.remove(dst)
        if ctx.import_mode == "symlink":
            os.symlink(os.path.join(src, f), dst)
            continue
        h = hashlib.sha256()
        with open(os.path.join(src, f), "rb") as r, open(dst + ".tmp", "wb") as w:
            while True:
                b = r.read(16 * MiB)
                if not b:
                    break
                h.update(b)
                w.write(b)
            w.flush()
            os.fsync(w.fileno())
        os.chmod(dst + ".tmp", 0o600)
        os.replace(dst + ".tmp", dst)
        src_sha[f] = h.hexdigest()
    c.info("[import] %s %d files from %s into %s; hashing (super included) ..." % (
        "linked" if ctx.import_mode == "symlink" else "copied", len(names), src, bk))
    ops = []
    finalize_backup(ctx, unit, g, ops, method="import of %s (%s)" % (src, ctx.import_mode),
                    date=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.path.getmtime(os.path.join(src, "seccfg.bin")))))
    if src_sha:
        got = dict(reversed(l.split()) for l in open(os.path.join(bk, "SHA256SUMS")) if l.strip())
        bad = [f for f, h in src_sha.items() if got.get(f) != h]
        if bad:
            unit_st = unit.stages()
            unit_st.pop("backup", None)
            write_json_atomic(unit.p("stages.json"), unit_st)
            raise StageError("copied files differ from the source: %s" % ", ".join(bad))
        c.info("[import] every copy matches its source sha256 (%d files)" % len(src_sha))
    return unit


def stage_backup(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    unit.ensure()
    if ctx.import_backup:
        c.step("backup %s: import %s (offline, no device)" % (unit.id, ctx.import_backup))
        if ctx.dry_run:
            c.info("DRY-RUN: would symlink %s/*.bin into %s, write SHA256SUMS + BACKUP_INFO" % (
                ctx.import_backup, unit.backup))
            return unit
        return import_backup(ctx, unit, ctx.import_backup)
    gfile = unit.p("identify", "gpt.bin")
    if not os.path.exists(gfile):
        raise StageError("no identify/gpt.bin for %s: run 'identify' first" % unit.id)
    g = gptmod.load_gpt(gfile)
    if unit.is_done("backup") and not ctx.force:
        c.info("backup: already complete for %s (use --force to redo)" % unit.id)
        return unit
    for d in (".chunks", ".verify"):
        makedirs_private(os.path.join(unit.backup, d))
    ops = backup_plan(ctx, unit, g)
    total = sum(o["size"] or 4 * MiB for o in ops)
    c.step("backup %s: %d reads, %s (about %s at %.0f MB/s), excluded: %s" % (
        unit.id, len(ops), fmt_bytes(total), fmt_dur(total / (MBps * 1e6)), MBps, ", ".join(sorted(EXCLUDE_BACKUP))))
    entry = "adb" if adb_device(ctx) else "human"
    batmod.gate(ctx, adb_device(ctx, any_entry=True), "backup (read-only, ~20 min)", enforce=False)
    r = runner_for(ctx, unit, "backup", expect_unit=unit.id, entry=entry, preloader=preloader_for(ctx, unit),
                   extra_scrub={unit.backup, os.path.join(unit.backup, ".chunks"), os.path.join(unit.backup, ".verify")})

    def make_lines(n):
        todo = [o for o in ops if not _read_done(o)]
        if not todo or all(o.get("optional") for o in todo) and n > 1:
            return []
        return [o["line"] for o in todo] + [end_line(ctx, final=False, entry=entry)]

    def on_result(res):
        todo = [o for o in ops if not _read_done(o) and not o.get("optional")]
        done = len(ops) - len(todo)
        c.info("[backup] %d/%d reads complete" % (done, len(ops)))
        return "done" if not todo else "retry"

    v = r.run("backup", make_lines, on_result)
    if v == "dry-run":
        return unit
    finalize_backup(ctx, unit, g, ops)
    return unit


def finalize_backup(ctx, unit, g, ops, method="brom-da", date=None):
    c = ctx.console
    bk = unit.backup
    # double reads must match
    for o in ops:
        if o.get("verify_of"):
            if sha256_file(o["out"]) != sha256_file(o["verify_of"]):
                for f in (o["out"], o["verify_of"]):
                    os.remove(f)
                raise StageError("backup: %s differs between two reads; both deleted, re-run 'backup'"
                                 % os.path.basename(o["verify_of"]))
    # assemble chunked partitions
    for name in sorted({o["assemble"] for o in ops if o.get("assemble")}):
        parts = sorted([o for o in ops if o.get("assemble") == name], key=lambda o: o["tag"])
        out = os.path.join(bk, name + ".bin")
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
    # sanity: seccfg, gpt, vbmeta, super are non-zero and parse
    problems = []
    try:
        bg = gptmod.load_gpt(os.path.join(bk, "gpt.bin"))
        if not gptmod.same_layout(bg, g):
            problems.append("backup gpt.bin layout differs from identify/gpt.bin")
    except gptmod.GptError as e:
        problems.append("gpt.bin: %s" % e)
    sec = open(os.path.join(bk, "seccfg.bin"), "rb").read(0x400)
    if sec.count(0) == len(sec) or sec[:4] != b"MMMM":
        problems.append("seccfg.bin is zero or has no MMMM magic")
    active = misctool.active_slot(misctool.decode(open(os.path.join(bk, "misc.bin"), "rb").read()))
    for v in VBMETAS:
        with open(os.path.join(bk, v + ".bin"), "rb") as f:
            if f.read(4) == b"AVB0":
                continue
        if v.endswith("_" + (active or "?")) or not _all_zero(os.path.join(bk, v + ".bin")):
            problems.append("%s.bin has no AVB0 magic" % v)       # an unused slot may be all zeros
    sup = os.path.join(bk, "super.bin")
    try:
        lpmod.parse_lp(sup)
    except lpmod.LpError as e:
        problems.append("super.bin: %s" % e)
    if problems:
        raise StageError("backup sanity check failed:\n  " + "\n  ".join(problems))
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
                "tool=mtkclient-patched (provision/flash mtkp2)\nstorage=emmc\nsector_size=512\n"
                "current_slot=%s\nsuper_partial=0\nsuper_bytes=%d\nunit_id=%s\n"
                % (date or now_iso(), "brom-da" if method == "brom-da" else "other", ("_" + slot) if slot else "",
                   os.path.getsize(sup), unit.id))
        if method != "brom-da":
            f.write("notes=%s\n" % method)
    s = sv4.SeccfgV4(sec)
    unit.stage_done("backup", files=len(sums), super_bytes=os.path.getsize(sup), method=method,
                    seccfg="lock_state=%d +0x10=%d" % (s.lock_state, s.crit))
    c.info("backup complete: %s (%d files, SHA256SUMS + BACKUP_INFO written)" % (bk, len(sums)))


# ========================================================================================== build
def stage_build(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    ensure_slot(ctx, unit)
    if not unit.is_done("backup") and not ctx.dry_run:
        raise StageError("no complete backup for %s: run 'backup' first" % unit.id)
    out = ctx.artifacts or unit.artifacts
    cmd = ["bash", FACTORY_BUILD, "--unit-dir", unit.dir, "--backup", unit.backup, "--out", out,
           "--slot", ctx.slot, "--profile", ctx.profile]
    for k in ctx.lab_adbkey or []:
        cmd += ["--lab-adbkey", k]
    fargs = []
    for a in ctx.factory_arg or []:
        fargs += a.split("=", 1) if a.startswith("--") and "=" in a else [a]
    # No default carrier (K37): the image gets exactly the APN of the unit's carrier.json, or no build.
    carrier = ctx.carrier
    if "--carrier" in fargs:
        i = fargs.index("--carrier")
        if carrier or i + 1 >= len(fargs):
            raise StageError("give the carrier once: --carrier FILE")
        carrier = fargs.pop(i + 1)
        fargs.pop(i)
    own = os.path.join(unit.dir, "carrier.json")
    if not carrier:
        raise StageError("build needs the unit's carrier file: --carrier %s (%s). There is no default carrier."
                         % (own, "it exists" if os.path.isfile(own) else "not there yet: run './kit carrier --unit %s' first" % unit.id))
    carrier = os.path.abspath(os.path.expanduser(carrier))
    if not os.path.isfile(carrier):
        raise StageError("--carrier %s: no such file (run './kit carrier --unit %s' first)" % (carrier, unit.id))
    if carrier != os.path.abspath(own):
        c.info("NOTE: --carrier %s is not this unit's own %s" % (carrier, own))
    cmd += ["--carrier", carrier] + fargs
    if ctx.microg and "--microg" not in cmd:
        cmd.append("--microg")
    if ctx.logo:
        if ctx.logo != "stock":
            ctx.logo = os.path.abspath(os.path.expanduser(ctx.logo))
            if not os.path.isfile(ctx.logo):
                raise StageError("--logo %s: no such file" % ctx.logo)
        cmd += ["--logo", ctx.logo]
        if ctx.logo_bg != "auto":
            cmd += ["--logo-bg", ctx.logo_bg]
    elif ctx.logo_bg != "auto":
        raise StageError("--logo-bg needs --logo")
    c.step("build: image factory -> %s%s" % (out, "" if not ctx.logo else " (boot logo: %s)" % (
        "the unit's own stock logos" if ctx.logo == "stock" else ctx.logo)))
    c.info("build: carrier %s" % carrier)
    if ctx.dry_run:
        c.info("DRY-RUN: " + " ".join(cmd))
        return unit
    if not os.path.isfile(FACTORY_BUILD):
        raise StageError("the image factory entry point %s does not exist yet. Build the artifacts with the "
                         "factory workstream, put them in %s (see flash/FACTORY_INTERFACE.md) and run 'flash'."
                         % (FACTORY_BUILD, out))
    makedirs_private(out)
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise StageError("factory build failed (rc %d)" % p.returncode)
    arts = load_artifacts(ctx, unit, out)
    unit.stage_done("build", artifacts=out, files=sorted(arts["images"]), carrier=carrier)
    c.info("build OK: %s" % ", ".join(sorted(arts["images"])))
    return unit


def load_artifacts(ctx, unit, adir=None):
    """artifacts.json (FACTORY_INTERFACE.md) or, failing that, the conventional file names."""
    adir = adir or ctx.artifacts or unit.artifacts
    if os.path.exists(os.path.join(adir, "artifacts", "artifacts.json")):
        adir = os.path.join(adir, "artifacts")        # the factory's canonical output dir
    man = read_json(os.path.join(adir, "artifacts.json"))
    res = {"dir": adir, "images": {}, "fastbootd": [], "slot": ctx.slot, "super_write_bytes": None,
           "write_order": None, "verify_rows": []}
    if man:
        res["super_write_bytes"] = man.get("super_write_bytes")
        res["write_order"] = man.get("write_order")
        mf = os.path.join(adir, man.get("manifest") or "artifacts.manifest")
        if os.path.exists(mf):
            for line in open(mf):
                f = line.rstrip("\n").split("\t")
                if len(f) >= 6 and f[0] == "verify":
                    res["verify_rows"].append({"part": f[2], "bytes": int(f[3]), "sha256": f[4]})
        if man.get("unit_id") and man["unit_id"] != unit.id:
            raise StageError("artifacts.json is for unit %s, not %s" % (man["unit_id"], unit.id))
        if man.get("slot") and man["slot"] != ctx.slot:
            raise StageError("artifacts are built for slot %s; pass --slot %s or rebuild" % (man["slot"], man["slot"]))
        for name, e in man.get("images", {}).items():
            res["images"][name] = (os.path.join(adir, e["file"]), e.get("sha256"))
        for e in man.get("fastbootd", {}).get("logical", []):
            res["fastbootd"].append((e["name"], os.path.join(adir, e["file"]), e.get("sha256")))
    else:
        sums = {}
        sp = os.path.join(adir, "SHA256SUMS")
        if os.path.exists(sp):
            for line in open(sp):
                if len(line.split()) == 2:
                    h, n = line.split()
                    sums[n.lstrip("*")] = h
        for name in ["super"] + VBMETAS + ["misc"] + LOGOS:
            f = os.path.join(adir, name + ".img")
            if os.path.exists(f):
                res["images"][name] = (f, sums.get(name + ".img"))
        for f in ("init_boot_%s.img" % ctx.slot, "init_boot.img"):
            if os.path.exists(os.path.join(adir, f)):
                res["images"]["init_boot"] = (os.path.join(adir, f), sums.get(f))
                break
        for f in ("system.img", "system.sparse.img"):
            if os.path.exists(os.path.join(adir, f)):
                res["fastbootd"].append(("system", os.path.join(adir, f), sums.get(f)))
                break
    for name, (path, want) in list(res["images"].items()):
        if not os.path.exists(path):
            raise StageError("artifact %s missing: %s" % (name, path))
        if want and not ctx.dry_run:
            got = sha256_file(path)
            if got != want:
                raise StageError("artifact %s sha256 mismatch (%s != %s)" % (name, got[:16], want[:16]))
    return res


# ========================================================================================== flash
def _prepare_flash(ctx, unit):
    """All offline checks and the op plan. Returns (opsA, opsB_or_None, fastboot_list, summary)."""
    c = ctx.console
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    bk = unit.backup
    arts = load_artifacts(ctx, unit)
    imgs = arts["images"]
    work = makedirs_private(unit.p("work"))
    probs = []
    vb_write = []                          # vbmetas to write: an unused slot's (all zeros in the backup) stay as they are
    for v in VBMETAS:
        if v not in imgs:
            if _all_zero(os.path.join(bk, v + ".bin")):
                c.info("[plan] %s: not written (all zeros in the backup: that slot was never used)" % v)
            else:
                probs.append("missing artifact %s" % v)
            continue
        vb_write.append(v)
        chk = images.vbmeta_check(imgs[v][0])
        if not chk["ok"]:
            probs.append("%s: %s" % (v, chk["why"]))
    # init_boot: stock for the chosen slot, never Magisk
    ib = (ctx.init_boot or (imgs.get("init_boot") or imgs.get("init_boot_" + ctx.slot) or (None,))[0]
          or os.path.join(bk, "init_boot_%s.bin" % ctx.slot))
    ibc = images.initboot_check(ib)
    if not ibc["ok"]:
        probs.append("init_boot %s: %s (pass --init-boot with the unit's stock image)" % (ib, ibc["why"]))
    stock_ib = os.path.join(bk, "init_boot_%s.bin" % ctx.slot)
    ib_is_backup = os.path.exists(stock_ib) and sha256_file(stock_ib) == ibc["sha256"]
    # misc
    bmisc = open(os.path.join(bk, "misc.bin"), "rb").read()
    if "misc" in imgs:
        misc_img = open(imgs["misc"][0], "rb").read()
        src = "factory misc.img"
    else:
        misc_img = misctool.build_normal(bmisc, ctx.slot)
        src = "built from backup misc.bin"
    for p in misctool.check_flashable(misc_img, bmisc, ctx.slot, "normal"):
        probs.append("misc (%s): %s" % (src, p))
    # boot logo (optional): only the boot-logo entries may differ from the unit's own backup
    logos = [n for n in LOGOS if n in imgs]
    logo_info = {}
    for n in logos:
        lc = images.logo_check(imgs[n][0], os.path.join(bk, n + ".bin"), g.get(n).size)
        if not lc["ok"]:
            probs.append("%s: %s" % (n, lc["why"]))
        else:
            logo_info[n] = "stock (the unit's own)" if lc["stock"] else "custom (entries %s replaced)" % (
                ",".join(map(str, lc["changed"])))
    misc_path = os.path.join(work, "misc_normal_%s.img" % ctx.slot)
    with open(misc_path, "wb") as f:
        f.write(misc_img)
    fb_misc_path = None
    if ctx.super_mode == "fastbootd":
        fb = misctool.with_fastbootd_bcb(misc_img)
        for p in misctool.check_flashable(fb, bmisc, ctx.slot, "fastbootd"):
            probs.append("misc fastbootd variant: %s" % p)
        fb_misc_path = os.path.join(work, "misc_fastbootd_%s.img" % ctx.slot)
        with open(fb_misc_path, "wb") as f:
            f.write(fb)
        if not arts["fastbootd"]:
            probs.append("--super-mode fastbootd needs fastbootd logical images (artifacts.json 'fastbootd')")
    # super
    sup_path = coverage = None
    if ctx.super_mode == "brom":
        if "super" not in imgs:
            probs.append("missing artifact super")
        else:
            si = open_image(imgs["super"][0])
            chk = images.super_check(si, g.get("super").size)
            if not chk["ok"]:
                probs.append("super: %s" % chk["why"])
            else:
                if not any(n == "system_" + ctx.slot for n in chk["partitions"]):
                    probs.append("super has no populated system_%s" % ctx.slot)
                sup_path = imgs["super"][0]
                if si.kind == "sparse":
                    sup_path = os.path.join(work, "super.raw.img")
                    _unsparse(si, sup_path, c)
                swb = arts.get("super_write_bytes")
                if ctx.super_coverage == "auto" and swb:
                    if swb != si.size:
                        probs.append("super_write_bytes %d != super image size %d" % (swb, si.size))
                    coverage = None                     # factory contract: write the whole prefix
                elif ctx.super_coverage in ("auto", "lp"):
                    coverage = lpmod.live_ranges(chk["lp"], si.size)
    if probs:
        raise StageError("pre-flash checks failed:\n  " + "\n  ".join(probs))
    order = arts.get("write_order") or (vb_write + ["super"] + logos + ["misc", "init_boot"])
    want = set(vb_write + ["super", "misc", "init_boot"] + logos)
    if set(order) != want or len(order) != len(want):
        raise StageError("artifacts write_order %r must name exactly %s" % (order, sorted(want)))
    sl = ctx.slice_mib * MiB
    groups = {}
    for v in vb_write:
        groups[v], _ = planmod.plan_image(v, g.get(v).size, imgs[v][0], sl, v)
    if ctx.super_mode == "brom":
        c.info("[plan] hashing super slices (%s, %s) ..." % (
            fmt_bytes(os.path.getsize(sup_path)), "whole prefix" if coverage is None else "LP-live ranges"))
        groups["super"], _ = planmod.plan_image("super", g.get("super").size, sup_path, sl, "super", coverage,
                                                metadata_last=True)
    ibp = "init_boot_" + ctx.slot
    groups["init_boot"], _ = planmod.plan_image(ibp, g.get(ibp).size, ib, sl, ibp)
    misc_ops, _ = planmod.plan_image("misc", g.get("misc").size, misc_path, sl, "misc")
    groups["misc"] = misc_ops
    for n in logos:
        groups[n], _ = planmod.plan_image(n, g.get(n).size, imgs[n][0], sl, n)
    opsA = []
    opsB = None
    wipes = [planmod.plan_wipe(p, g.get(p).size, ctx.wipe_mib * MiB, "wipe_" + p) for p in ("metadata", "userdata")]
    if ctx.super_mode == "brom":
        for name in order:                            # the factory's write order (misc last), then wipes
            opsA += groups[name]
        opsA += wipes
    else:
        fb_ops, _ = planmod.plan_image("misc", g.get("misc").size, fb_misc_path, sl, "misc_fastbootd")
        for name in order:
            if name not in ("super", "misc"):
                opsA += groups[name]
        opsA += fb_ops                                # session A ends by rebooting into fastbootd
        opsB = misc_ops + wipes                       # session B (after fastbootd) restores the normal BCB
    summ = {"slot": ctx.slot, "super_mode": ctx.super_mode, "init_boot": ib, "init_boot_is_backup": ib_is_backup,
            "misc_source": src, "coverage": "prefix" if (ctx.super_mode == "brom" and coverage is None) else
            ctx.super_coverage, "order": order, "verify_rows": [] if ctx.skip_verify_rows else arts["verify_rows"],
            "bytes": sum(x["length"] for x in opsA + (opsB or [])), "arts": arts, "slice_bytes": sl, "gpt": g,
            "logos": logo_info}
    return opsA, opsB, arts["fastbootd"], summ


def _unsparse(si, out, c):
    if os.path.exists(out) and os.path.getsize(out) == si.size and os.path.getmtime(out) >= os.path.getmtime(si.path):
        return
    c.info("[plan] expanding sparse super to %s" % out)
    with open(out + ".tmp", "wb") as f:
        f.truncate(si.size)
        for a, n in si.covered():
            for o in range(a, a + n, 64 * MiB):
                k = min(64 * MiB, a + n - o)
                f.seek(o)
                f.write(si.read(o, k))
    os.replace(out + ".tmp", out)


def _brom_write_session(ctx, unit, name, ops, entry=None, seccfg=True, final=True, checks=(),
                        writable=mtkscript.FLASH_WRITABLE):
    """Run (and resume) one write session: expectunit, [seccfgclean], pending wslices, [final line]."""
    c = ctx.console
    sess = makedirs_private(unit.p("sessions", name))
    st = planmod.OpState(os.path.join(sess, "state.json"), ops)
    journal = os.path.join(sess, "journal.jsonl")
    if not st.fresh:
        # The same plan as last time, but another stage may have rewritten a range since (flash, logo, flash):
        # what this state calls verified is then no longer on the unit. Start the plan over.
        model = deltamod.device_model(unit)
        if any(st.status(o["tag"]) == "ok" and not deltamod.same(model, o) for o in ops):
            c.info("[%s] a later session rewrote part of this plan: starting it over" % name)
            os.remove(st.path)
            st = planmod.OpState(st.path, ops)
    if st.fresh and os.path.exists(journal):
        # A new plan must not be resumed from an older plan's journal lines (a slice hash written by an
        # older build may since have been overwritten). The old journal stays for the device model.
        os.replace(journal, os.path.join(sess, "journal.%s.%s.jsonl" % (
            st.st.get("previous_plan_id") or "old", ts_compact())))
    st.merge_journal(journal)
    st.save()
    flags = {"seccfg_ok": False, "final_sent": False}
    if st.st.get("seccfg_ok"):
        flags["seccfg_ok"] = True
    r = runner_for(ctx, unit, name, expect_unit=unit.id, entry=entry, preloader=preloader_for(ctx, unit),
                   validate_kw={"writable": writable})
    last = {"n": 0}

    def make_lines(n):
        last["n"] = n
        pend = st.pending()
        if not pend and flags["final_sent"]:
            return []
        lines = ["da expectunit %s" % unit.id]
        if pend:      # read-only pre-flight: the untouched boot chain must be what the factory assumed
            lines += ["da checkpart %s 0x%x %s%s" % (r["part"], r["bytes"], r["sha256"],
                                                     (" --at 0x%x" % r["at"]) if r.get("at") else "") for r in checks]
        if seccfg:
            lines.append("da seccfgclean unlock --result %s%s" % (
                os.path.join(sess, "seccfg_result_%02d.json" % n), " --zero-avb-record" if ctx.zero_avb_record else ""))
        lines += [mtkscript.line_wslice(o, journal) for o in pend]
        if final:
            lines.append(end_line(ctx))
        return lines

    def on_result(res):
        n = last["n"]
        bad = [l for l in res.clip if l.startswith("CLIP-CHECKPART MISMATCH")]
        if bad and "part=seccfg " in bad[0]:
            return ("abort:%s: seccfg is not this unit's clean unlocked state (3,0), so the unit is locked or was "
                    "changed. Nothing was written. Only a unit unlocked by 'flash' can show a custom logo." % bad[0])
        if bad:
            return ("abort:%s: the unit's boot chain differs from what the image factory verified against. "
                    "Nothing was written." % bad[0])
        if seccfg:
            sr = read_json(os.path.join(sess, "seccfg_result_%02d.json" % n))
            if sr:
                c.info("[seccfg] %s: lock_state=%s +0x10=%s hwtype=%s %s" % (
                    sr.get("status"), sr.get("lock_state"), sr.get("dmverity_flag_0x10"), sr.get("hwtype"),
                    sr.get("reason", "")))
                if sr.get("status") in ("WROTE-VERIFIED", "NOOP"):
                    flags["seccfg_ok"] = True
                    st.st["seccfg_ok"] = sr.get("status")
                elif sr.get("status") == "REFUSED":
                    return ("abort:seccfg clean unlock REFUSED (%s). Nothing else was written in this session."
                            % sr.get("reason"))
                elif sr.get("status") == "FAILED":
                    return ("abort:seccfg write did NOT verify (%s). Stop here and get help: the unit is still "
                            "on stock images, re-run 'flash' only after checking seccfg with a BROM read."
                            % sr.get("reason"))
        newly = st.merge_journal(journal)
        flags["final_sent"] = flags["final_sent"] or any(l.startswith("CLIP-REBOOT") for l in res.clip)
        st.add_attempt(dict(res.summary(), verified_now=newly))
        st.save()
        done, tot, k, m = st.progress()
        c.info("[%s] verified %d/%d ops, %s/%s" % (name, k, m, fmt_bytes(done), fmt_bytes(tot)))
        c.status(progress="%s %d/%d ops" % (name, k, m))
        ex = st.exhausted()
        if ex:
            return "abort:op(s) %s failed verification %d times; flash media or image problem" % (
                ",".join(ex[:5]), st.max_fails)
        if seccfg and not flags["seccfg_ok"]:
            return "retry"
        if not st.pending() and (flags["final_sent"] or not final):
            return "done"
        return "retry"

    return r.run(name, make_lines, on_result)


def explicit_base(ctx, unit, path, g, sl):
    """--delta-from PATH: an artifacts dir / artifacts.json (every image) or a single super image."""
    path = os.path.abspath(os.path.expanduser(path))
    ops = []
    if os.path.isdir(path) or path.endswith(".json"):
        arts_b = load_artifacts(ctx, unit, path if os.path.isdir(path) else os.path.dirname(path))
        for name, (p, _sha) in arts_b["images"].items():
            if name == "misc":
                continue
            part = "init_boot_" + ctx.slot if name == "init_boot" else name
            src = p
            img = open_image(p)
            if img.kind == "sparse":
                src = os.path.join(unit.p("work"), "base_%s.raw.img" % part)
                _unsparse(img, src, ctx.console)
            o, _ = planmod.plan_image(part, g.get(part).size, src, sl, "base_" + part)
            ops += o
        desc = "artifacts %s" % arts_b["dir"]
    else:
        img = open_image(path)
        src = path
        if img.kind == "sparse":
            src = os.path.join(unit.p("work"), "base_super.raw.img")
            _unsparse(img, src, ctx.console)
        ops, _ = planmod.plan_image("super", g.get("super").size, src, sl, "base_super")
        desc = "super image %s" % path
    return deltamod.base_from_ops(ops), desc


def record_only(ctx, unit, full_ops, arts):
    """Record which build is on the unit without touching it: proven from the session journals."""
    c = ctx.console
    model = deltamod.device_model(unit)
    total, bad = deltamod.match_report(full_ops, model)
    c.step("record-only: %d of %d slices of %s equal the journal-proven device content" % (
        total - len(bad), total, arts["dir"]))
    for o in bad[:10]:
        m = model.get(o["part"], {}).get(o["part_off"])
        c.info("  differs: %s @0x%x len 0x%x (device: %s)" % (o["part"], o["part_off"], o["length"],
                                                            ("%s.. from %s" % (m[1][:12], m[2])) if m else "unknown"))
    if ctx.dry_run:
        return unit
    if bad and not ctx.force:
        raise StageError("not recorded: %d slices of this build are not proven on the unit (re-flash, use --delta, or "
                         "--force to ASSERT it)" % len(bad))
    if bad:
        sess = makedirs_private(unit.p("sessions", "record"))
        deltamod.assume_skipped(os.path.join(sess, "journal.jsonl"), bad, "record-only --force", time.time())
        c.warn("asserted %d unproven slices (--force); they are marked 'assumed' in sessions/record/journal.jsonl" % len(bad))
    rec, bad2 = deltamod.write_flashed_build(unit, "record-only", arts, full_ops, ctx.slot, "record")
    c.info("flashed_build.json: device_matches_build=%s super=%s" % (rec["device_matches_build"],
                                                                     (rec["build"] or {}).get("images", {}).get("super")))
    return unit


def stage_flash(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    ensure_slot(ctx, unit)
    if not unit.is_done("backup") and not ctx.dry_run:
        raise StageError("refusing to flash %s without a complete backup (run 'backup')" % unit.id)
    opsA, opsB, fbl, summ = _prepare_flash(ctx, unit)
    arts, sl, g = summ["arts"], summ["slice_bytes"], summ["gpt"]
    full_ops = [o for o in list(opsA) + list(opsB or []) if not o["tag"].startswith("misc_fastbootd")]
    if ctx.record_only:
        return record_only(ctx, unit, full_ops, arts)
    checks = list(summ["verify_rows"])
    delta = bool(ctx.delta or ctx.delta_from)
    skipped = []
    if delta:
        if ctx.super_mode != "brom":
            raise StageError("--delta/--delta-from work with --super-mode brom only")
        model = deltamod.device_model(unit)
        base, desc = model, "the device content proven by %d journal records" % len(deltamod.journal_records(unit))
        if ctx.delta_from:
            exp, edesc = explicit_base(ctx, unit, ctx.delta_from, g, sl)
            base, desc = deltamod.overlay(model, exp), "%s (asserted) over the journal model" % edesc
        elif not model.get("super"):
            raise StageError("no proven super content for %s: use --delta-from <previous artifacts dir or super.img>, "
                             "or a full flash" % unit.id)
        opsA, skipped = deltamod.filter_ops(opsA, base, ctx.no_wipe)
        ch = {}
        for o in opsA:
            ch.setdefault(o["part"], []).append(o)
        sup_all = [o for o in full_ops if o["part"] == "super"]
        c.step("delta vs %s" % desc)
        c.info("  super: %d of %d slices changed%s" % (len(ch.get("super", [])), len(sup_all), (" (" + ", ".join(
            "0x%x" % o["part_off"] for o in ch.get("super", [])[:24]) + ")") if ch.get("super") else ""))
        others = [p for p in ch if p not in ("super",) + deltamod.WIPES + deltamod.ALWAYS_WRITE]
        c.info("  other partitions changed: %s; misc: always rewritten; wipes: %s" % (
            ", ".join(others) or "none", "NO (--no-wipe: /data and /metadata kept)" if ctx.no_wipe else "yes"))
        if ctx.delta_verify_base:
            checks += [{"part": o["part"], "bytes": o["length"], "sha256": o["sha256"], "at": o["part_off"]}
                       for o in skipped if o["part"] == "super"]
            c.info("  --delta-verify-base: %d skipped super slices are read back (read-only) before any write"
                   % sum(1 for o in skipped if o["part"] == "super"))
    elif ctx.no_wipe:
        opsA = [o for o in opsA if o["part"] not in deltamod.WIPES]
        opsB = [o for o in (opsB or []) if o["part"] not in deltamod.WIPES] if opsB is not None else None
        c.warn("--no-wipe on a full flash: /data and /metadata are kept (stale VAB/app state may survive)")
    tot = sum(o["length"] for o in opsA + (opsB or []))
    chk_bytes = sum(r["bytes"] for r in checks)
    c.step("flash plan for %s: %s, slot %s, super via %s (coverage %s), %d+%d write ops, %s (+ readback, + %s "
           "read-only checks) ~%s" % (
               unit.id, "DELTA" if delta else "full", ctx.slot, ctx.super_mode, summ["coverage"], len(opsA),
               len(opsB or []), fmt_bytes(tot), fmt_bytes(chk_bytes), fmt_dur((2 * tot + chk_bytes) / (MBps * 1e6) + 30)))
    for r in summ["verify_rows"]:
        c.info("  pre-flight (read-only, aborts before any write on mismatch): %s %d B sha256 %s"
               % (r["part"], r["bytes"], r["sha256"]))
    if summ["logos"]:
        c.info("  boot logo: %s%s" % ("; ".join("%s %s" % kv for kv in sorted(summ["logos"].items())),
                                      "" if any(o["part"] in LOGOS for o in opsA) else " (already on the unit: skipped)"))
    else:
        c.info("  boot logo: not in this build (logo_a/logo_b are left as they are)")
    if ctx.super_mode == "brom":
        names = []
        for o in opsA:
            n = "%s(%d)" % (o["part"], sum(1 for x in opsA if x["part"] == o["part"]))
            if n not in names:
                names.append(n)
        c.info("  order: seccfg clean unlock (NOOP if already 3,0) -> %s -> %s" % (" -> ".join(names) or "nothing",
                                                                                 end_line(ctx)))
    else:
        c.info("  order: BROM A: seccfg clean unlock -> 6x vbmeta -> init_boot_%s -> misc (fastbootd BCB) -> %s | "
               "fastbootd: %s | BROM B: misc (%s)%s -> %s" % (
                   ctx.slot, end_line(ctx), ", ".join("flash " + n for n, _, _ in fbl), summ["misc_source"],
                   "" if ctx.no_wipe else " -> wipe metadata/userdata first %d MiB" % ctx.wipe_mib, end_line(ctx)))
    if ctx.reboot_mode in ("home", "wdt"):
        c.warn("'%s' is UNRELIABLE on K1352 (powered it off, or left it in DA mode 0e8d:2001). Default: --reboot-mode off."
               % end_line(ctx))
    else:
        c.info("  final step: stock 'reset' = clean power-off; then the human presses POWER (prompted)")
    what = ("%d changed super slices + %s" % (sum(1 for o in opsA if o["part"] == "super"), ", ".join(
        sorted({o["part"] for o in opsA if o["part"] != "super"})))) if delta else (
        "seccfg, vbmeta x6, %s, misc, init_boot_%s%s%s" % (
            "super" if ctx.super_mode == "brom" else "system (fastbootd)", ctx.slot,
            ", %s (boot logo)" % ", ".join(sorted(summ["logos"])) if summ["logos"] else "",
            "" if ctx.no_wipe else " and wipe metadata/userdata"))
    batmod.gate(ctx, adb_device(ctx, any_entry=True), "flash")
    if not ctx.dry_run and not confirm(c, "DESTRUCTIVE: write %s on unit %s?" % (what, unit.id), ctx.yes):
        raise StageError("not confirmed")
    t_session = time.time()
    if ctx.super_mode == "brom":
        v = _brom_write_session(ctx, unit, "flash", opsA, checks=checks)
        if v == "dry-run":
            return unit
        if ctx.delta_from and skipped:
            deltamod.assume_skipped(unit.p("sessions", "flash", "journal.jsonl"), skipped,
                                    "--delta-from %s" % ctx.delta_from, t_session - 1)
    else:
        v = _brom_write_session(ctx, unit, "flash_fbA", opsA, checks=checks)
        if v != "dry-run":
            fastbootd_flash(ctx, fbl)
            deltamod.invalidate(unit.p("sessions", "flash_fbA", "journal.jsonl"), "super",
                                "fastbootd rewrote logical partitions inside super")
        else:
            c.info("DRY-RUN fastbootd: wait for 'fastboot devices'; getvar is-userspace=yes current-slot=%s "
                   "snapshot-update-status=none; %s; then the BROM runner waits and 'fastboot reboot' "
                   "sends the unit through the preloader" % (ctx.slot, "; ".join(
                       "fastboot flash %s %s" % (n, p) for n, p, _ in fbl)))
        v = _brom_write_session(ctx, unit, "flash_fbB", opsB, entry="fastboot", seccfg=False)
        if v == "dry-run":
            return unit
    rec, bad = deltamod.write_flashed_build(
        unit, "delta" if delta else ("fastbootd" if ctx.super_mode == "fastbootd" else "full"), arts,
        [o for o in full_ops if ctx.super_mode == "brom" or o["part"] != "super"], ctx.slot, "flash")
    c.info("flashed_build.json: device_matches_build=%s (super %s)" % (
        rec["device_matches_build"], (rec["build"] or {}).get("images", {}).get("super", "-")[:16]))
    unit.stage_done("flash", slot=ctx.slot, super_mode=ctx.super_mode, bytes=tot, mode="delta" if delta else "full")
    after_final_reboot(ctx, unit)
    return unit


# ========================================================================================== logo
def _unlocked_seccfg_sha(unit):
    """sha256 of the seccfg sector (0x200 bytes) this unit has when cleanly unlocked, from identify's
    read-only 'seccfgclean check': the sector an unlock would write, or the current one if it was (3,0)."""
    chk = read_json(unit.p("identify", "seccfg_check.json"), {}) or {}
    if chk.get("status") == "CHECKED" and chk.get("action") == "write" and chk.get("new_sector_sha256"):
        return chk["new_sector_sha256"]
    if chk.get("status") == "CHECKED" and chk.get("action") == "noop":
        with open(unit.p("identify", "seccfg_head.bin"), "rb") as f:
            return hashlib.sha256(f.read(0x200)).hexdigest()
    raise StageError("identify did not record this unit's unlocked seccfg: re-run 'identify' first")


def stage_logo(ctx, unit=None):
    """Only the LK power-on logo: repack the unit's own logo_a/logo_b from its backup and write those two.
    No image build, no wipe, no seccfg write: the session aborts before any write unless seccfg is (3,0)."""
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    if not ctx.logo:
        raise StageError("logo needs --logo PNG|stock (and optionally --logo-bg '#RRGGBB')")
    if ctx.logo != "stock":
        ctx.logo = os.path.abspath(os.path.expanduser(ctx.logo))
        if not os.path.isfile(ctx.logo):
            raise StageError("--logo %s: no such file" % ctx.logo)
    elif ctx.logo_bg != "auto":
        raise StageError("--logo-bg needs --logo PNG")
    if not unit.is_done("backup"):
        raise StageError("no complete backup for %s: the logo is made from it (run 'backup')" % unit.id)
    ensure_slot(ctx, unit)
    g = gptmod.load_gpt(unit.p("identify", "gpt.bin"))
    checks = [{"part": "seccfg", "bytes": 0x200, "sha256": _unlocked_seccfg_sha(unit)}]
    work = makedirs_private(unit.p("work", "logo"))
    preview = os.path.join(work, "logo_preview.png")
    if os.path.exists(preview):
        os.remove(preview)
    c.step("logo: %s -> the unit's own logo_a/logo_b" % (
        "stock" if ctx.logo == "stock" else "%s (background %s)" % (ctx.logo, ctx.logo_bg)))
    ops, shas = [], {}
    for s in (ctx.slot, "a" if ctx.slot == "b" else "b"):
        n = "logo_" + s
        if all(_all_zero(unit.p("backup", "%s_%s.bin" % (v, s))) for v in ("vbmeta", "vbmeta_system", "vbmeta_vendor")):
            c.info("  %s: not written (slot _%s was never used)" % (n, s))
            continue
        stock, img = unit.p("backup", n + ".bin"), os.path.join(work, n + ".img")
        cmd = [sys.executable, "-I", os.path.join(PROV_ROOT, "factory", "lib", "factory.py"), "logo", stock, img,
               "--size", os.environ.get("CLIP_LOGO_SIZE", "720x1600")]
        cmd += ["--stock"] if ctx.logo == "stock" else ["--png", ctx.logo, "--bg", ctx.logo_bg]
        if s == ctx.slot:
            cmd += ["--preview", preview]
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if p.returncode != 0:
            raise StageError("%s: %s" % (n, p.stdout.decode(errors="replace").strip()[-600:]))
        lc = images.logo_check(img, stock, g.get(n).size)
        if not lc["ok"]:
            raise StageError("%s: %s" % (n, lc["why"]))
        shas[n] = lc["sha256"]
        c.info("  %s: %s, sha256 %s" % (n, "stock (the unit's own)" if lc["stock"] else "custom (entries %s replaced)"
                                        % ",".join(map(str, lc["changed"])), lc["sha256"][:16]))
        ops += planmod.plan_image(n, g.get(n).size, img, ctx.slice_mib * MiB, n)[0]
    c.info("  preview: %s" % preview)
    if not ctx.force:
        ops, skipped = deltamod.filter_ops(ops, deltamod.device_model(unit))
        if not ops:
            c.info("logo: already on the unit (proven by its session journals); nothing to write. --force writes it anyway.")
            return unit
    c.info("  order: check seccfg is unlocked (read-only, aborts before any write) -> %s -> %s" % (
        " -> ".join(dict.fromkeys(o["part"] for o in ops)), end_line(ctx)))
    batmod.gate(ctx, adb_device(ctx, any_entry=True), "logo")
    if not ctx.dry_run and not confirm(c, "write %s on unit %s? (nothing else is touched; /data is kept)" % (
            ", ".join(dict.fromkeys(o["part"] for o in ops)), unit.id), ctx.yes):
        raise StageError("not confirmed")
    if ctx.force:                       # --force: do not resume an earlier, finished run of the same plan
        for f in (unit.p("sessions", "logo", "state.json"),):
            if os.path.exists(f) and not ctx.dry_run:
                os.remove(f)
    v = _brom_write_session(ctx, unit, "logo", ops, seccfg=False, checks=checks, writable=set(LOGOS))
    if v == "dry-run":
        return unit
    deltamod.note_logo(unit, shas)
    unit.stage_done("logo", logo=os.path.basename(ctx.logo), background=ctx.logo_bg, sha256=shas)
    try:
        built = {n: e[1] for n, e in load_artifacts(ctx, unit)["images"].items() if n in LOGOS}
    except StageError:                  # no build on this machine, or for another slot: nothing to warn about
        built = {}
    if any(built.get(n) not in (None, h) for n, h in shas.items()):
        c.warn("the last build contains another logo: the next 'flash' of it writes that one back. Rebuild with "
               "this --logo (or without --logo) before the next flash.")
    ctx.no_wipe = True                  # nothing was wiped: no first-boot formatting to announce
    after_final_reboot(ctx, unit)
    return unit


def fastbootd_flash(ctx, logical):
    c = ctx.console
    c.step("fastbootd: waiting for the unit (recovery -> fastbootd)")
    t0 = time.time()
    prompted = ctx.reboot_mode == "off"
    if prompted:
        c.human(POWER_PROMPT + " (the unit boots recovery -> fastbootd)")
    while True:
        rc, out = _run([FASTBOOT, "devices"], 10)
        if "fastboot" in out:
            break
        if time.time() - t0 > 90 and not prompted:
            prompted = True
            c.human("If the screen stays dark, press POWER for 2-3 s (the unit should boot into fastbootd).")
        if "2001" in mtk_usb_ids() and not getattr(ctx, "_da_hint_shown", False):
            ctx._da_hint_shown = True
            c.human(DA_HINT)
        if time.time() - t0 > 600:
            raise StageError("no fastboot device after 10 min")
        time.sleep(POLL_SECS)
    want = {"is-userspace": "yes", "current-slot": ctx.slot, "snapshot-update-status": "none"}
    for k, v in want.items():
        rc, out = _run([FASTBOOT, "getvar", k], 20)
        val = out.splitlines()[0].split(":", 1)[-1].strip() if out else ""
        c.info("  getvar %s: %s" % (k, val))
        if val != v:
            raise StageError("fastbootd getvar %s = %r (need %r). Stop: never cancel a snapshot update." % (k, val, v))
    for name, path, sha in logical:
        if sha and sha256_file(path) != sha:
            raise StageError("%s sha256 mismatch" % path)
        c.info("  fastboot flash %s %s" % (name, path))
        rc, out = _run([FASTBOOT, "flash", name, path], 1800)
        c.info("    " + out.replace("\n", "\n    ")[-800:])
        if rc != 0:
            raise StageError("fastboot flash %s failed; the unit stays in fastbootd" % name)


POWER_PROMPT = "press POWER 2-3 s; if the screen stays dark or USB shows 0e8d:2001, hold POWER ~10 s"
DA_HINT = ("USB shows 0e8d:2001: the unit is stuck in MediaTek DA mode. Hold POWER ~10 s until it is off, "
           "then press POWER 2-3 s to boot.")


def wait_for_adb(ctx, timeout, prompt_after=45):
    """Poll for the booted unit over adb. Also watches USB: 0e8d:2001 (DA mode) means the unit did not
    power off or reboot cleanly and needs a ~10 s POWER hold."""
    t0, prompted, da_hint = time.time(), False, False
    while time.time() - t0 < timeout:
        serial = adb_device(ctx, any_entry=True)
        if serial:
            return serial
        if "2001" in mtk_usb_ids() and not da_hint:
            da_hint = True
            ctx.console.human(DA_HINT)
        if not prompted and time.time() - t0 > prompt_after:
            prompted = True
            ctx.console.human("No adb yet. " + POWER_PROMPT + ".")
        time.sleep(POLL_SECS)
    return None


def power_on_prompt(ctx, what="the final step"):
    c = ctx.console
    if ctx.reboot_mode == "off":
        c.info("%s powered the unit OFF cleanly (stock 'reset')." % what)
    else:
        c.info("%s sent 'da reboot %s' (UNRELIABLE on K1352: it may power off or stay in DA mode 0e8d:2001)."
               % (what, ctx.reboot_mode))
    c.human(POWER_PROMPT)
    if "2001" in mtk_usb_ids():
        c.human(DA_HINT)


def after_final_reboot(ctx, unit):
    c = ctx.console
    c.step("final step sent (%s)" % end_line(ctx))
    power_on_prompt(ctx)
    c.info("Then: the ORANGE 'unlocked' notice for ~5 s and an unattended boot.")
    if not ctx.no_wipe:
        c.info("First boot formats /metadata and /data (both are 'formattable' in the vendor fstab): allow ~1-2 min.")
    if ctx.profile == "lab":
        c.info("[lab] polling for adb (up to %s) ..." % fmt_dur(ctx.boot_timeout))
        serial = wait_for_adb(ctx, ctx.boot_timeout)
        if serial:
            c.info("[lab] the unit is up on adb. Next: 'provision.sh verify'.")
        else:
            c.warn("[lab] no adb after %s. The lab image must enable adb for this box's key; check the screen, "
                   "then run 'provision.sh verify' (or '--profile clean')." % fmt_dur(ctx.boot_timeout))
    else:
        c.info("Success looks like: orange notice -> boot animation -> Android home/setup screen; front display "
               "and printer respond in the POS app. Then run 'provision.sh verify --profile clean' for the checklist.")


# ========================================================================================= verify
CLEAN_CHECKLIST = """Manual checklist (clean profile; no adb):
  [ ] Boots by itself: orange 5 s notice, no key press, boot animation, home/setup screen in < 2 min
  [ ] Settings > About: Android 15; no 'device corrupt' / dm-verity screen at any boot
  [ ] SIM registers; mobile data works (the APN of the unit's carrier.json preset)
  [ ] Wi-Fi and Bluetooth turn on
  [ ] Both cameras open
  [ ] Front customer display shows the app's test pattern; sub-touch responds
  [ ] POS app: printer prints a receipt; chip (ICC) reads ATR; swipe (MSR, masked); tap (PICC) reads
  [ ] Reboot twice from the power menu: each boot is unattended"""


def stage_verify(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    ensure_slot(ctx, unit)
    if ctx.profile == "clean":
        c.info(CLEAN_CHECKLIST)
        return unit
    if ctx.dry_run:
        c.info("DRY-RUN: adb wait-for-device; getprop/getenforce/service/ps/dumpsys/logcat checks")
        return unit
    c.step("verify (lab): waiting for adb (up to %s)" % fmt_dur(ctx.boot_timeout))
    t0 = time.time()
    serial = None
    while time.time() - t0 < ctx.boot_timeout:
        serial = adb_device(ctx, any_entry=True)
        if serial:
            break
        time.sleep(5)
    if not serial:
        c.info(CLEAN_CHECKLIST)
        raise StageError("no adb device. The lab image must enable adb for this box's key; otherwise use "
                         "--profile clean. If the screen is dark, press POWER 2-3 s.")

    def sh(cmd, timeout=30):
        return _run([ADB, "-s", serial, "shell", cmd], timeout)[1]

    while time.time() - t0 < ctx.boot_timeout and sh("getprop sys.boot_completed") != "1":
        time.sleep(5)
    res = {}
    res["boot_completed"] = sh("getprop sys.boot_completed") == "1"
    res["boot_secs"] = int(time.time() - t0)
    res["enforcing"] = sh("getenforce") == "Enforcing"
    res["slot"] = sh("getprop ro.boot.slot_suffix")
    res["slot_ok"] = res["slot"] == "_" + ctx.slot
    res["verifiedbootstate"] = sh("getprop ro.boot.verifiedbootstate")
    svc = sh("service list", 60)
    res["hal_light"] = "android.hardware.light.ILights/default" in svc
    res["hal_health"] = "android.hardware.health.IHealth/default" in svc
    res["ttyS1"] = "ttyS1" in sh("ls -l /dev/ttyS1 2>&1")
    ps = sh("ps -A -o NAME", 30)
    res["posild_running"] = "xc-posild" in ps
    res["posrelay_running"] = "posrelay" in ps
    reg = sh("dumpsys telephony.registry", 60)
    res["data_connected"] = bool(re.search(r"mDataConnectionState=2", reg))
    res["ping"] = " 0% packet loss" in sh("ping -c 2 -W 3 8.8.8.8 2>&1", 20)
    log = _run([ADB, "-s", serial, "logcat", "-d", "-b", "all"], 120)[1]
    den = {}
    for m in re.finditer(r"avc:\s+denied\s+\{([^}]*)\}.*?scontext=u:r:([\w.-]+):.*?tcontext=u:[\w_]+:([\w.-]+):.*?tclass=(\w+)", log):
        k = "%s -> %s:%s {%s}" % (m.group(2), m.group(3), m.group(4), m.group(1).strip())
        den[k] = den.get(k, 0) + 1
    res["avc_denials"] = sum(den.values())
    must = ["boot_completed", "enforcing", "slot_ok", "hal_light", "hal_health", "ttyS1", "posild_running",
            "posrelay_running", "data_connected"]
    for k in must + ["ping"]:
        c.info("  [%s] %s" % ("OK  " if res[k] else "FAIL", k))
    c.info("  boot in ~%ds; verifiedbootstate=%s; SELinux denials: %d" % (res["boot_secs"], res["verifiedbootstate"],
                                                                       res["avc_denials"]))
    for k, n in sorted(den.items(), key=lambda x: -x[1])[:15]:
        c.info("    %4d  %s" % (n, k))
    rep = unit.p("logs", "verify_%s.json" % ts_compact())
    write_json_atomic(rep, {"results": res, "denials": den, "time": now_iso()})
    failed = [k for k in must if not res[k]]
    if failed:
        raise StageError("verify: failed %s (report %s)" % (", ".join(failed), rep))
    unit.stage_done("verify", report=rep)
    c.info("verify OK (report %s)" % rep)
    return unit


# ======================================================================================== restore
def stage_restore(ctx, unit=None):
    c = ctx.console
    unit = unit or resolve(ctx.unit)
    ensure_slot(ctx, unit)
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


# ============================================================================================ all
def stage_all(ctx):
    c = ctx.console
    stage_deps(ctx)
    unit = stage_identify(ctx)
    if unit is None:      # dry-run
        c.info("DRY-RUN: then backup, build, flash, verify for the identified unit")
        return
    ctx.unit = unit.id
    stage_backup(ctx, unit)
    stage_build(ctx, unit)
    stage_flash(ctx, unit)
    stage_verify(ctx, unit)
    c.info("ALL DONE for %s" % unit.id)
