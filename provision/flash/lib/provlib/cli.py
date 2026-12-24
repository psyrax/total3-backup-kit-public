"""provision.sh front end: argument parsing and stage dispatch."""
import argparse
import os
import signal
import subprocess
import sys
import time
import traceback

from . import stages
from .common import (KNOWN_PRELOADER, MTK_PKG_ROOT, MTKP, UNITS_ROOT, Console, RunnerLock, StageError,
                     makedirs_private, read_json, ts_compact)
from .unit import resolve

STAGES = ["deps", "identify", "backup", "build", "flash", "verify", "logo", "restore", "all"]
DEVICE_STAGES = {"identify", "backup", "flash", "logo", "restore", "all"}

HELP = """Clip Total 3 (Kozen K1352 / MT6768) provisioning: factory-stock LOCKED unit -> AOSP 15 GSI.

stages (each runnable alone, each resumable; 'all' runs them in order):
  deps      host tools, udev rule for 0e8d, ModemManager, groups, Python deps, mtkclient v2
  identify  BROM session: hwcode must be 0x707; unit id = sha256(ME_ID) (never printed raw);
            reads GPT, seccfg head, misc, boot1 preloader
  backup    every partition except userdata/mrdump -> ~/clip_units/<unit>/backup (BACKUP_FORMAT.md)
  build     provision/factory/build_artifacts.sh -> ~/clip_units/<unit>/artifacts
            --logo PNG|stock: also the LK power-on logo (logo_a/logo_b); omitted, flash leaves them alone
            --microg: also microG and Aurora Store (docs/MICROG.md); omitted, the image has neither
  flash     clean seccfg unlock -> 6x vbmeta -> init_boot -> super (chunked, verified) -> misc ->
            wipe metadata/userdata heads -> power off (then: press POWER)   (--super-mode fastbootd = fallback)
            --delta / --delta-from PATH: partial reflash (only changed slices + misc), --no-wipe keeps /data
  verify    lab: adb checks; clean: manual checklist
  logo      only the LK power-on logo, no image build and no wipe: --logo PNG|stock [--logo-bg '#RRGGBB'].
            Writes logo_a/logo_b, made from the unit's own backup; the unit must already be unlocked
  restore   stock restore from the backup (seccfg last; --keep-unlocked to stay unlocked)
"""


def _session_child(console):
    """(pid, caught) of the mtkclient this run started, if it is still alive: the runner writes the pid to
    <session_dir>/mtkp.pid and session_dir/caught into status.json. Exact PID only, never a pattern."""
    st = read_json(console.status_path, {}) or {}
    try:
        with open(os.path.join(st.get("session_dir") or "", "mtkp.pid")) as f:
            pid = int(f.read().strip())
        args = subprocess.run(["ps", "-p", str(pid), "-o", "args="], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=10).stdout.decode(errors="replace")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, False
    return (pid if "mtk" in args else None), bool(st.get("caught"))


def _on_interrupt(ctx):
    """Ctrl-C does not reach mtkclient (the runner starts it in its own session). Left behind, it keeps
    waiting for the unit and would run its script, writes included, at the next plug-in (2026-12-22).
    Still waiting for the unit, or a read-only stage: stop it. A write stage that has caught the unit: leave
    it alone (stopping a write half-way is worse) and say so."""
    c = ctx.console
    pid, caught = _session_child(c)
    if not pid:
        return
    if caught and ctx.stage not in ("identify", "backup"):
        c.warn("mtkclient (pid %d) is STILL RUNNING and may be writing. Do not unplug and do not start another "
               "command. Wait until 'ps -p %d' shows nothing, then re-run the same stage to resume." % (pid, pid))
        return
    try:
        os.killpg(pid, signal.SIGTERM)
        for _ in range(30):
            time.sleep(0.1)
            try:
                os.waitpid(pid, os.WNOHANG)       # it is our child: reap it, or it stays visible as a zombie
            except ChildProcessError:
                pass
            os.killpg(pid, 0)
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    c.info("[runner] stopped mtkclient (pid %d) that this run had started" % pid)
    c.human("If the unit is plugged in: UNPLUG it and hold POWER ~10 s so it is off.")


def build_parser():
    ap = argparse.ArgumentParser(prog="provision.sh", description=HELP,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=STAGES)
    ap.add_argument("--unit", help="unit id (default: the last identified unit)")
    ap.add_argument("--slot", choices=["a", "b"], default=None,
                    help="slot the unit will boot (default: the unit's own active slot, from its backup)")
    ap.add_argument("--profile", choices=["lab", "clean"], default="lab")
    ap.add_argument("--dry-run", action="store_true", help="print every mtk script and command; execute nothing")
    ap.add_argument("--yes", action="store_true", help="non-interactive: confirm destructive steps")
    ap.add_argument("--entry", choices=["auto", "human", "adb"], default="auto",
                    help="BROM entry: auto = adb reboot if an adb device is present, else the plug-in ritual")
    ap.add_argument("--mtkp", default=MTKP, help="mtkclient wrapper (env MTKP; tests use the fake)")
    ap.add_argument("--pkg-root", default=MTK_PKG_ROOT, help="mtkclient package root used for parse-checks")
    ap.add_argument("--preloader", default=None,
                    help="DRAM preloader for mtkclient (default: the one the unit's identify succeeded with, "
                         "else ~/clip_total3_backup/preloader_r2351_kozen_b1_payclip.bin)")
    ap.add_argument("--dump-preloader", action="store_true", help="identify: dump the unit's preloader first")
    ap.add_argument("--max-attempts", type=int, default=6)
    ap.add_argument("--wait-timeout", type=int, default=900, help="seconds to wait for the unit per attempt")
    ap.add_argument("--unplug-grace", type=int, default=10, help="--yes: seconds given to unplug")
    ap.add_argument("--boot-timeout", type=int, default=300)
    ap.add_argument("--slice-mib", type=int, default=32, help="write slice size (each verified in-session)")
    ap.add_argument("--wipe-mib", type=int, default=8, help="MiB zeroed at the head of metadata and userdata")
    ap.add_argument("--super-mode", choices=["brom", "fastbootd"], default="brom")
    ap.add_argument("--super-coverage", choices=["auto", "lp", "full"], default="auto",
                    help="auto = the factory's super prefix if artifacts.json gives super_write_bytes, else lp; "
                         "lp = only LP-metadata-live ranges; full = every byte of the image")
    ap.add_argument("--skip-verify-rows", action="store_true",
                    help="flash: skip the read-only pre-flight check of the manifest's 'verify' partitions")
    ap.add_argument("--lab-adbkey", action="append", help="build: adb public key for the lab image (repeatable)")
    ap.add_argument("--factory-arg", action="append", help="build: extra argument passed to build_artifacts.sh")
    ap.add_argument("--carrier", metavar="CARRIER.JSON",
                    help="build: REQUIRED, the unit's carrier.json from './kit carrier' (its APN goes into the image; "
                         "there is no default carrier)")
    ap.add_argument("--logo", metavar="PNG|stock",
                    help="build, logo: replace the LK power-on logo (logo_a/logo_b; build: written by the next flash) with this "
                         "PNG (at most 720x1600; smaller is centred, no scaling); 'stock' writes the unit's own "
                         "stock logos back. Omitted: the logo partitions are not touched")
    ap.add_argument("--logo-bg", default="auto", metavar="#RRGGBB",
                    help="with --logo: background around/under the PNG (default auto: the PNG's top-left pixel "
                         "if it is opaque, else black)")
    ap.add_argument("--microg", action="store_true",
                    help="build: add microG and Aurora Store to the image (docs/MICROG.md; default: not installed)")
    ap.add_argument("--import-mode", choices=["copy", "symlink"], default="copy",
                    help="backup --import: copy (default; the factory needs real files) or symlink")
    ap.add_argument("--import", dest="import_backup", metavar="DIR",
                    help="backup: use an existing full dump of THIS unit (symlinked, checked) instead of reading it")
    ap.add_argument("--reboot-mode", choices=["off", "home", "wdt"], default="off",
                    help="final DA action: off (default: stock 'reset', clean power-off, then the human presses "
                         "POWER); home / wdt are UNRELIABLE on K1352 (power off, or stuck in DA mode 0e8d:2001)")
    ap.add_argument("--min-battery", default="50%,3.8V",
                    help="battery gate for write sessions (adb 'dumpsys battery'): refuse below this level "
                         "and/or voltage, e.g. '50%%,3.8V', '40', '3.7V' (default %(default)s)")
    ap.add_argument("--force-low-battery", action="store_true",
                    help="override the battery gate (and, with --yes, the no-adb confirmation)")
    ap.add_argument("--brownout-window", type=int, default=30,
                    help="a drop this many seconds after the unit is caught, with nothing done, is 'early'")
    ap.add_argument("--brownout-drops", type=int, default=2,
                    help="stop after this many consecutive early drops (likely low battery)")
    ap.add_argument("--delta", action="store_true",
                    help="flash: partial reflash against the content proven on the unit (session journals)")
    ap.add_argument("--delta-from", metavar="PATH",
                    help="flash: partial reflash against an explicit base (previous artifacts dir or super.img)")
    ap.add_argument("--no-wipe", action="store_true",
                    help="flash: keep /data and /metadata (app/policy update); default wipes their heads")
    ap.add_argument("--delta-verify-base", action="store_true",
                    help="flash --delta: read back every skipped super slice (read-only) before writing")
    ap.add_argument("--record-only", action="store_true",
                    help="flash: record the current artifacts as the unit's build (flashed_build.json) if the "
                         "session journals prove it is on the unit; no device access")
    ap.add_argument("--init-boot", help="stock init_boot image for the chosen slot (default: artifacts/backup)")
    ap.add_argument("--artifacts", help="artifacts dir (default ~/clip_units/<unit>/artifacts)")
    ap.add_argument("--zero-avb-record", action="store_true",
                    help="flash: also zero a non-zero avb.managed_verity_mode value in seccfg (as LK's OTA path does)")
    ap.add_argument("--keep-unlocked", action="store_true", help="restore: do not restore (relock) seccfg")
    ap.add_argument("--full", action="store_true", help="restore: every backed-up partition, not only the boot chain")
    ap.add_argument("--with-calibration", action="store_true", help="restore --full: include nvram/nvdata/...")
    ap.add_argument("--verify-reads", action="store_true", help="backup: read every partition twice")
    ap.add_argument("--force", action="store_true", help="backup: redo even if complete; logo: write even if already on the unit")
    return ap


def main(argv=None):
    ctx = build_parser().parse_args(argv)
    if ctx.entry == "auto":
        ctx.entry = "adb"
    makedirs_private(UNITS_ROOT)
    ctx.staging = makedirs_private(os.path.join(UNITS_ROOT, ".staging"))
    transcript = None
    status = None
    try:
        u = resolve(ctx.unit) if ctx.unit or ctx.stage not in ("deps", "identify", "all") else None
    except StageError:
        u = None
    if u:
        transcript = u.p("logs", "provision_%s.log" % ts_compact())
        status = u.p("status.json")
    else:
        transcript = os.path.join(ctx.staging, "provision_%s.log" % ts_compact())
        status = os.path.join(UNITS_ROOT, "status.json")
    ctx.console = Console(transcript, status)
    ctx.console.status(reset=True, stage=ctx.stage, phase="start", unit=u.id if u else None, dry_run=ctx.dry_run,
                       pid=os.getpid())
    fn = {"deps": stages.stage_deps, "identify": stages.stage_identify, "backup": stages.stage_backup,
          "build": stages.stage_build, "flash": stages.stage_flash, "verify": stages.stage_verify,
          "logo": stages.stage_logo, "restore": stages.stage_restore, "all": stages.stage_all}[ctx.stage]
    try:
        if ctx.stage in DEVICE_STAGES and not ctx.dry_run:
            with RunnerLock():
                fn(ctx)
        else:
            fn(ctx)
        ctx.console.status(phase="done")
        return 0
    except StageError as e:
        ctx.console.error(str(e))
        ctx.console.status(phase="failed", error=str(e)[:500])
        return 2
    except KeyboardInterrupt:
        ctx.console.error("interrupted; progress is saved, re-run the same stage to resume")
        try:
            _on_interrupt(ctx)
        except KeyboardInterrupt:
            pass
        ctx.console.status(phase="interrupted")
        return 130
    except Exception:
        ctx.console.error("internal error:\n" + traceback.format_exc())
        ctx.console.status(phase="failed", error="internal error")
        return 3


if __name__ == "__main__":
    sys.exit(main())
