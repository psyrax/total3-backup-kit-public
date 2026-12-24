"""End-to-end tests of provision.sh against the fake mtkp (no device). Each test builds a fresh
fake K1352 and a private CLIP_UNITS_ROOT, then runs the real stages through the real runner,
the real v2 parser (parse-checks) and the real clip_ext.py DA-side code."""
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FLASH = os.path.abspath(os.path.join(HERE, ".."))
PROV = os.path.abspath(os.path.join(FLASH, ".."))
sys.path.insert(0, os.path.join(FLASH, "lib"))
import fixture  # noqa: E402
from provlib import lp, misctool, redact, seccfg_v4 as sv4  # noqa: E402

MiB = 1 << 20
PRELOADER = os.path.expanduser("~/clip_total3_backup/preloader_r2351_kozen_b1_payclip.bin")
UID = redact.unit_id_from_meid(bytes.fromhex(fixture.FAKE_MEID))
VB = ["vbmeta_a", "vbmeta_b", "vbmeta_system_a", "vbmeta_system_b", "vbmeta_vendor_a", "vbmeta_vendor_b"]


def sha(b):
    return hashlib.sha256(b).hexdigest()


class E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="clipprov_")
        self.units = os.path.join(self.tmp, "units")
        self.dev = os.path.join(self.tmp, "dev")
        bind = os.path.join(self.tmp, "bin")
        os.makedirs(bind)
        for tool in ("adb", "fastboot"):
            p = os.path.join(bind, tool)
            open(p, "w").write('#!/bin/sh\nexec %s %s %s "$@"\n' % (sys.executable, os.path.join(HERE, "fake_tools.py"), tool))
            os.chmod(p, 0o755)
        fb = os.path.join(bind, "fake_factory.sh")
        open(fb, "w").write('#!/bin/sh\nexec %s %s factory "$@"\n' % (sys.executable, os.path.join(HERE, "fixture.py")))
        os.chmod(fb, 0o755)
        # The fake mtkp imports the patched mtkclient, so it needs the venv's packages: run it (and the other
        # fakes) with this interpreter, not with whatever 'python3' is first in PATH (as tests/test_kit.py does).
        fm = os.path.join(bind, "mtkp")
        open(fm, "w").write('#!/bin/sh\nexec %s %s "$@"\n' % (sys.executable, os.path.join(HERE, "fake_mtkp.py")))
        os.chmod(fm, 0o755)
        self.env = dict(os.environ, CLIP_UNITS_ROOT=self.units, FAKE_MTK_DIR=self.dev,
                        MTK_PKG_ROOT=os.environ.get("MTK_PKG_ROOT") or os.path.join(FLASH, "..", "..", "build", "mtkclient-kit"), MTKP=fm,
                        ADB=os.path.join(bind, "adb"), FASTBOOT=os.path.join(bind, "fastboot"),
                        CLIP_FACTORY_BUILD=fb, CLIP_PRELOADER=PRELOADER, PYTHONDONTWRITEBYTECODE="1",
                        FAKE_AUTOPOWER="1", CLIP_POLL_SECS="0.2", CLIP_USB_SYSFS=os.path.join(self.tmp, "usb"))
        os.makedirs(self.env["CLIP_USB_SYSFS"])
        self.carrier = os.path.join(self.tmp, "carrier.json")          # a FAKE decided carrier (K37: required)
        json.dump({"format": "clip-carrier/1", "status": "decided", "name": "Fake",
                   "apn": {"carrier": "Fake", "mcc": "001", "mnc": "01", "apn": "fake.example", "type": "default"}},
                  open(self.carrier, "w"))

    def tearDown(self):
        if os.environ.get("KEEP_TMP") != "1":
            shutil.rmtree(self.tmp, ignore_errors=True)

    def run_stage(self, *args, ok=True, gate=False, carrier=True):
        args = list(args)
        if args[:1] == ["build"] and carrier and "--carrier" not in args and not any("--carrier" in a for a in args):
            args += ["--carrier", self.carrier]
        cmd = [os.path.join(PROV, "provision.sh")] + args + ["--yes", "--unplug-grace", "0",
                                                                     "--wait-timeout", "25", "--slice-mib", "8"]
        if not gate:                     # gate tests exercise the battery gate; others pre-approve it
            cmd.append("--force-low-battery")
        p = subprocess.run(cmd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
        out = p.stdout.decode(errors="replace")
        with open(os.path.join(self.tmp, "transcript.txt"), "a") as f:
            f.write("\n$ %s\n%s" % (" ".join(args), out))
        if ok is not None:
            self.assertEqual(p.returncode == 0, ok, "stage %s rc=%d\n%s" % (args, p.returncode, out[-4000:]))
        return p.returncode, out

    def state(self):
        return json.load(open(os.path.join(self.dev, "state.json")))

    def part(self, name, n=None):
        return fixture.read_part(self.dev, name, n)

    def emmc_sha(self):
        return sha(open(os.path.join(self.dev, "emmc.img"), "rb").read())

    def assert_no_identifiers(self):
        secrets = [fixture.FAKE_MEID, fixture.FAKE_MEID.upper(), fixture.FAKE_SOCID, fixture.FAKE_SOCID.upper(),
                   fixture.FAKE_CID]
        for path in glob.glob(os.path.join(self.units, "**"), recursive=True) + [os.path.join(self.tmp, "transcript.txt")]:
            if os.path.isfile(path) and os.path.getsize(path) < 64 * MiB:
                data = open(path, "rb").read()
                for s in secrets:
                    self.assertNotIn(s.encode(), data, "identifier leaked into %s" % path)
            self.assertFalse(os.path.basename(path) in ("hwparam.json", ".state"), "unscrubbed %s" % path)

    # ------------------------------------------------------------------------------------------
    def prepare(self, **kw):
        fixture.make_device(self.dev, **kw)
        self.stock = {p["name"]: sha(self.part(p["name"])) for p in fixture.layout()[0]}
        self.stock_super = self.part("super")

    def test_full_pipeline_with_drops_and_corruption(self):
        parts = {p["name"]: p for p in fixture.layout()[0]}
        sup = parts["super"]["start"]
        self.prepare(behaviour={
            "drops": [{"session": 2, "after_io": 20 * MiB},        # backup session dies after 20 MiB
                      {"session": 4, "after_io": 20 * MiB + 4096}],  # flash session dies mid-write (torn)
            "corrupt": [{"abs_offset": sup + 10 * MiB + 77, "times": 1}]})   # one bad write, fixed in-session
        rc, out = self.run_stage("identify")
        self.assertIn("identify: unit %s" % UID, out)
        self.assertIn("CLIP-SECCFG CHECKED lock_state=1", out)
        self.assertIn("hash reproduced byte for byte; clean unlock would write", out)
        self.assertIn(">>> HUMAN: PLUG IN the USB cable now", out)
        rc, out = self.run_stage("backup")
        self.assertIn("session incomplete; re-catching", out)
        bk = os.path.join(self.units, UID, "backup")
        for name, h in self.stock.items():
            if name in ("userdata", "mrdump"):
                self.assertFalse(os.path.exists(os.path.join(bk, name + ".bin")))
                continue
            self.assertEqual(sha(open(os.path.join(bk, name + ".bin"), "rb").read()), h, name)
        self.assertTrue(os.path.exists(os.path.join(bk, "SHA256SUMS")))
        self.assertIn("super_partial=0", open(os.path.join(bk, "BACKUP_INFO")).read())
        rc, out = self.run_stage("build")
        rc, out = self.run_stage("flash")
        self.assertIn("CLIP-SECCFG WROTE-VERIFIED", out)
        self.assertIn("CLIP-CHECKPART OK part=boot_b", out)
        self.assertIn("coverage prefix", out)
        self.assertIn("CLIP-WSLICE MISMATCH", out)                  # corrupted write detected ...
        self.assertIn("CLIP-REBOOT off sent", out)
        self.assertIn(">>> HUMAN: press POWER 2-3 s; if the screen stays dark or USB shows 0e8d:2001, hold POWER ~10 s", out)
        self.assertIn("[lab] the unit is up on adb", out)
        fb = json.load(open(os.path.join(self.units, UID, "flashed_build.json")))
        self.assertTrue(fb["device_matches_build"])
        self.assertEqual(fb["mode"], "full")
        # --- device state after flash
        arts = os.path.join(self.units, UID, "artifacts", "artifacts")
        s = sv4.parse_strict(self.part("seccfg", 0x400))
        self.assertEqual(s.state(), (3, 0))
        self.assertTrue(sv4.hash_valid(s, fixture.hw_backend()))
        for v in VB:
            self.assertEqual(self.part(v, 4096), open(os.path.join(arts, v + ".img"), "rb").read())
        gimg = open(os.path.join(self.dev, "gsi_super.img"), "rb").read()
        dev_super = self.part("super")
        P = fixture.SUPER_PREFIX
        self.assertEqual(dev_super[:P], gimg[:P])                                  # the factory's prefix, exactly
        self.assertEqual(sha(dev_super[P:]), sha(self.stock_super[P:]))            # the rest untouched
        self.assertEqual(self.part("misc"), open(os.path.join(arts, "misc.img"), "rb").read())
        self.assertEqual(misctool.active_slot(misctool.decode(self.part("misc"))), "b")
        self.assertEqual(sha(self.part("init_boot_b")), self.stock["init_boot_b"])
        self.assertEqual(self.part("metadata"), bytes(4 * MiB))
        self.assertEqual(self.part("userdata", 8 * MiB), bytes(8 * MiB))
        for untouched in ("lk_a", "lk_b", "boot_b", "vendor_boot_b", "dtbo_b", "tee_b", "init_boot_a", "nvdata"):
            self.assertEqual(sha(self.part(untouched)), self.stock[untouched], untouched)
        st = self.state()
        self.assertEqual(st["reboots"][-1], "reset")
        # resume: slices verified in the dropped session were not rewritten
        writes = [w for w in st["writes"] if w[0] >= sup and w[0] < sup + 96 * MiB]
        per = {}
        for a, n, h in writes:
            per[a] = per.get(a, 0) + 1
        rewritten = {a: c for a, c in per.items() if c > 1}
        self.assertLessEqual(len(rewritten), 2, rewritten)          # torn slice + corrupted slice only
        fstate = json.load(open(os.path.join(self.units, UID, "sessions", "flash", "state.json")))
        self.assertTrue(all(r["status"] == "ok" for r in fstate["ops"].values()))
        self.assertGreaterEqual(len(fstate["attempts"]), 2)
        self.assertTrue(glob.glob(os.path.join(self.units, UID, "sessions", "flash", "attempt_0*.log")))
        # --- verify (lab profile, fake adb)
        rc, out = self.run_stage("verify")
        self.assertIn("verify OK", out)
        self.assert_no_identifiers()
        # --- re-run flash: everything verified -> seccfg NOOP, no data writes, reboot only (adb entry)
        nw = len(self.state()["writes"])
        rc, out = self.run_stage("flash")
        self.assertIn("CLIP-SECCFG NOOP", out)
        self.assertIn("entry: ", out)
        self.assertEqual(len(self.state()["writes"]), nw)
        # --- restore (relock): every restored partition back to stock, seccfg last
        rc, out = self.run_stage("restore")
        self.assertIn("CLIP-SECCFG VALID", out)
        for name in ["super", "misc", "init_boot_b", "seccfg"] + VB:
            self.assertEqual(sha(self.part(name)), self.stock[name], name)
        self.assertEqual(sv4.parse_strict(self.part("seccfg", 0x400)).state(), (1, 0))
        self.assert_no_identifiers()

    def test_wrong_unit_aborts_before_any_write(self):
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        m = json.load(open(os.path.join(self.dev, "model.json")))
        m["meid"] = fixture.FAKE_MEID_OTHER
        json.dump(m, open(os.path.join(self.dev, "model.json"), "w"))
        before = self.emmc_sha()
        rc, out = self.run_stage("flash", ok=False)
        self.assertIn("DIFFERENT unit", out)
        self.assertEqual(self.emmc_sha(), before)

    def test_wrong_hwcode_aborts(self):
        self.prepare(behaviour={"hwcode": 0x766})
        rc, out = self.run_stage("identify", ok=False)
        self.assertIn("wrong SoC: hwcode 0x766", out)
        self.assertEqual(self.state()["sessions"], 1)               # no retries
        self.assertFalse(glob.glob(os.path.join(self.units, "k1352-*")))

    def test_seccfg_unknown_layout_refused_nothing_written(self):
        raw = bytearray(fixture.seccfg(1, 0))
        raw[4:8] = (3).to_bytes(4, "little")                        # version 3: not the known V4 layout
        self.prepare(seccfg_raw=bytes(raw))
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        self.assertIn("'flash' will refuse the clean unlock",
                      open(os.path.join(self.tmp, "transcript.txt")).read())
        before = self.emmc_sha()
        rc, out = self.run_stage("flash", ok=False)
        self.assertIn("CLIP-SECCFG REFUSED", out)
        self.assertIn("seccfg clean unlock REFUSED", out)
        self.assertEqual(self.emmc_sha(), before)

    def test_dmverity_flag_cleared_and_avb_record(self):
        self.prepare(seccfg_state=(3, 1), avb_record=True)
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        rc, out = self.run_stage("flash", "--zero-avb-record")
        self.assertIn("lock_state 3->3, +0x10 1->0", out)
        buf = self.part("seccfg", 0x400)
        self.assertEqual(sv4.parse_strict(buf).state(), (3, 0))
        info = sv4.store_info(buf)
        self.assertTrue(info["managed_verity_record"])
        self.assertFalse(info["value_nonzero"])

    def test_fastbootd_fallback(self):
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        sup_before = sha(self.part("super"))
        rc, out = self.run_stage("flash", "--super-mode", "fastbootd")
        self.assertIn("getvar is-userspace: yes", out)
        self.assertIn("fastboot flash system", out)
        self.assertIn("entry: fastboot reboot", out)
        st = self.state()
        self.assertEqual(st["fastboot_flashed"][0][0], "system")
        self.assertEqual(sha(self.part("super")), sup_before)       # super never written over BROM
        m = misctool.decode(self.part("misc"))
        self.assertEqual(m["bcb"]["command"], "")                   # BCB cleared again by session B
        self.assertEqual(misctool.active_slot(m), "b")
        self.assertEqual(self.part("metadata"), bytes(4 * MiB))

    def test_build_requires_carrier(self):
        """K37: no default carrier. A build without a carrier file stops before the factory runs."""
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        rc, out = self.run_stage("build", ok=False, carrier=False)
        self.assertIn("build needs the unit's carrier file: --carrier", out)
        self.assertIn("There is no default carrier", out)
        self.assertFalse(os.path.exists(os.path.join(self.units, UID, "artifacts")))
        rc, out = self.run_stage("build", "--carrier", os.path.join(self.tmp, "missing.json"), ok=False)
        self.assertIn("no such file", out)
        # the older spelling still works: --factory-arg=--carrier --factory-arg=FILE
        self.run_stage("build", "--factory-arg=--carrier", "--factory-arg=" + self.carrier)
        st = json.load(open(os.path.join(self.units, UID, "stages.json")))
        self.assertEqual(st["build"]["carrier"], self.carrier)

    def test_ctrl_c_stops_a_waiting_mtkclient(self):
        """The whole path: provision.sh, SIGINT, no mtkclient left behind."""
        import signal
        import time
        slow = os.path.join(self.tmp, "bin", "mtkp_slow")
        with open(slow, "w") as f:
            f.write('#!/bin/sh\nexec %s -c "import time; time.sleep(600)" mtkp-slow "$@"\n' % sys.executable)
        os.chmod(slow, 0o755)
        p = subprocess.Popen([os.path.join(PROV, "provision.sh"), "identify", "--yes", "--unplug-grace", "0",
                              "--force-low-battery"], env=dict(self.env, MTKP=slow),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        child = None
        for _ in range(150):
            hits = glob.glob(os.path.join(self.units, "**", "mtkp.pid"), recursive=True)
            hits += glob.glob(os.path.join(self.units, ".staging", "**", "mtkp.pid"), recursive=True)
            if hits and os.path.getsize(hits[0]):
                with open(hits[0]) as f:
                    child = int(f.read())
                break
            time.sleep(0.2)
        self.assertTrue(child, "the runner never started mtkp")
        time.sleep(0.5)
        p.send_signal(signal.SIGINT)
        out = p.communicate(timeout=30)[0].decode(errors="replace")
        self.assertEqual(p.returncode, 130, out)
        self.assertIn("stopped mtkclient (pid %d)" % child, out)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_leftover_mtkclient_blocks_a_new_session(self):
        """An mtkclient left by an earlier run would write at the next plug-in: refuse to start next to it."""
        self.prepare()
        self.run_stage("identify")
        d = os.path.join(self.units, UID, "sessions", "flash")
        os.makedirs(d, exist_ok=True)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", "mtk-left"],
                             start_new_session=True)
        try:
            with open(os.path.join(d, "mtkp.pid"), "w") as f:
                f.write("%d\n" % p.pid)
            before = self.emmc_sha()
            rc, out = self.run_stage("backup", ok=False)
            self.assertIn("still alive (pid %d)" % p.pid, out)
            self.assertIn("Nothing was started", out)
            self.assertIsNone(p.poll(), "it must not be killed for the user")
            self.assertEqual(before, self.emmc_sha())
        finally:
            p.kill()
            p.wait()
        self.run_stage("backup")          # the stale pid file alone does not block

    def test_retry_asks_for_the_unit_again(self):
        self.prepare(behaviour={"drops": [{"session": 2, "after_io": 20 * MiB}]})
        self.run_stage("identify")
        rc, out = self.run_stage("backup")
        a = out.index("The unit dropped off USB; progress is saved. UNPLUG the cable now.")
        self.assertGreater(out.index("PLUG IN the USB cable now", a), a)

    def test_build_microg_is_opt_in(self):
        """The factory gets --microg only when asked for, and once."""
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        rc, out = self.run_stage("build", "--dry-run")
        self.assertNotIn("--microg", out)
        for args in (("--microg",), ("--microg", "--factory-arg=--microg")):
            rc, out = self.run_stage("build", "--dry-run", *args)
            self.assertEqual(out.count("--microg"), 1)

    def test_dry_run_executes_nothing(self):
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        n = self.state()["sessions"]
        before = self.emmc_sha()
        rc, out = self.run_stage("flash", "--dry-run")
        for s in ("DRY-RUN command: MTK_FORCE_BYPASS=1", "da expectunit %s" % UID, "da seccfgclean unlock",
                  "da checkpart boot_b", "da checkpart lk_b", "da wslice vbmeta_a", "da wslice super",
                  "da wslice misc", "da wslice init_boot_b", "da wslice metadata @zero", "reset",
                  "ALL LINES PARSE"):
            self.assertIn(s, out)
        scr = out[out.index("DRY-RUN script"):]
        seq = [scr.index(x) for x in ("da checkpart boot_b", "da seccfgclean unlock", "da wslice vbmeta_b",
                                      "da wslice init_boot_b", "da wslice super", "da wslice misc",
                                      "da wslice metadata", "da wslice userdata", "\n    reset")]
        self.assertEqual(seq, sorted(seq))                  # factory write_order, misc last, then wipes
        rc, out = self.run_stage("restore", "--dry-run")
        self.assertIn("da seccfgclean verifyfile", out)
        rc, out = self.run_stage("deps", "--dry-run", ok=None)
        self.assertEqual(self.state()["sessions"], n)
        self.assertEqual(self.emmc_sha(), before)

    def test_checkpart_mismatch_aborts_before_writes(self):
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        parts = {p["name"]: p for p in fixture.layout()[0]}
        with open(os.path.join(self.dev, "emmc.img"), "r+b") as f:     # boot_b changed behind our back
            f.seek(parts["boot_b"]["start"] + 4096)
            f.write(b"\xEE" * 16)
        before = self.emmc_sha()
        rc, out = self.run_stage("flash", ok=False)
        self.assertIn("CLIP-CHECKPART MISMATCH part=boot_b", out)
        self.assertIn("Nothing was written", out)
        self.assertEqual(self.emmc_sha(), before)

    def test_import_backup(self):
        self.prepare()
        self.run_stage("identify")
        self.run_stage("backup")
        dump = os.path.join(self.tmp, "dump")
        shutil.copytree(os.path.join(self.units, UID, "backup"), dump)
        json.dump({"meid": fixture.FAKE_MEID}, open(os.path.join(dump, "hwparam.json"), "w"))
        rc, out = self.run_stage("backup", "--import", dump)
        self.assertIn("ME_ID hash matches", out)
        self.assertIn("every copy matches its source sha256", out)
        bk = os.path.join(self.units, UID, "backup")
        self.assertFalse(os.path.islink(os.path.join(bk, "super.bin")))
        rc, out = self.run_stage("backup", "--import", dump, "--import-mode", "symlink")
        self.assertTrue(os.path.islink(os.path.join(bk, "super.bin")))
        rc, out = self.run_stage("backup", "--import", dump)              # back to real files for the factory
        self.assertFalse(os.path.islink(os.path.join(bk, "super.bin")))
        self.assertFalse(os.path.exists(os.path.join(bk, "hwparam.json")))
        self.assertTrue(os.path.exists(os.path.join(dump, "hwparam.json")))   # the source is never modified
        for line in open(os.path.join(bk, "SHA256SUMS")):
            h, n = line.split()
            self.assertEqual(sha(open(os.path.join(bk, n), "rb").read()), h)
        self.assertIn("notes=import of", open(os.path.join(bk, "BACKUP_INFO")).read())
        json.dump({"meid": fixture.FAKE_MEID_OTHER}, open(os.path.join(dump, "hwparam.json"), "w"))
        rc, out = self.run_stage("backup", "--import", dump, ok=False)
        self.assertIn("DIFFERENT unit", out)
        self.run_stage("build")
        rc, out = self.run_stage("flash")                   # flashes from the imported backup
        self.assertIn("CLIP-REBOOT off sent", out)

    # ----------------------------------------------------------------- partial reflash (delta)
    def build_variant(self, flip_at=None, restore=None):
        """Rebuild the fake factory output in place (like the real factory): optionally change one byte
        of the GSI super, or put back saved bytes."""
        g = os.path.join(self.dev, "gsi_super.img")
        data = bytearray(open(g, "rb").read())
        if restore is not None:
            data = bytearray(restore)
        if flip_at is not None:
            data[flip_at] ^= 0x5A
        open(g, "wb").write(data)
        self.run_stage("build")
        return bytes(data)

    def mark_userdata(self):
        parts = {p["name"]: p for p in fixture.layout()[0]}
        with open(os.path.join(self.dev, "emmc.img"), "r+b") as f:
            for n in ("metadata", "userdata"):
                f.seek(parts[n]["start"])
                f.write(b"USER-STATE-" + n.encode())

    def writes_since(self, n0):
        return self.state()["writes"][n0:]

    def which(self, writes):
        parts = fixture.layout()[0]
        out = []
        for a, n, _h in writes:
            p = [x for x in parts if x["start"] <= a < x["start"] + x["size"]][0]
            out.append((p["name"], a - p["start"]))
        return out

    def test_delta_reflash_no_wipe_and_aba(self):
        self.prepare()
        for s_ in ("identify", "backup", "build", "flash"):
            self.run_stage(s_)
        a_img = open(os.path.join(self.dev, "gsi_super.img"), "rb").read()
        b_img = self.build_variant(flip_at=20 * MiB + 123)          # build B: one 8 MiB slice differs
        self.mark_userdata()
        n0 = len(self.state()["writes"])
        rc, out = self.run_stage("flash", "--delta", "--no-wipe")
        self.assertIn("super: 1 of 12 slices changed (0x1000000)", out)
        self.assertIn("wipes: NO (--no-wipe", out)
        w = self.which(self.writes_since(n0))
        self.assertEqual(sorted(w), sorted([("super", 16 * MiB), ("misc", 0)]), w)   # nothing else written
        P = fixture.SUPER_PREFIX
        self.assertEqual(self.part("super")[:P], b_img[:P])
        self.assertTrue(self.part("metadata", 32).startswith(b"USER-STATE-metadata"))   # /metadata kept
        self.assertTrue(self.part("userdata", 32).startswith(b"USER-STATE-userdata"))   # /data kept
        fb = json.load(open(os.path.join(self.units, UID, "flashed_build.json")))
        self.assertTrue(fb["device_matches_build"])
        self.assertEqual(fb["mode"], "delta")
        self.assertEqual(fb["build"]["images"]["super"], sha(b_img[:P]))
        # A again: the slice must go back even though an OLD journal line holds A's hash for it
        self.build_variant(restore=a_img)
        n1 = len(self.state()["writes"])
        rc, out = self.run_stage("flash", "--delta")
        w = self.which(self.writes_since(n1))
        self.assertIn(("super", 16 * MiB), w)
        self.assertIn(("metadata", 0), w)                            # wipes are on by default
        self.assertEqual(self.part("super")[:P], a_img[:P])
        self.assertEqual(self.part("metadata", 32), bytes(32))
        self.assertGreaterEqual(len(glob.glob(os.path.join(self.units, UID, "sessions", "flash", "journal.*.jsonl"))), 2)

    def test_delta_from_dir_and_record_only(self):
        self.prepare()
        for s_ in ("identify", "backup", "build", "flash"):
            self.run_stage(s_)
        saved_a = os.path.join(self.tmp, "artifacts_A")
        shutil.copytree(os.path.join(self.units, UID, "artifacts"), saved_a)
        rc, out = self.run_stage("flash", "--record-only")
        self.assertIn("equal the journal-proven device content", out)
        for j in glob.glob(os.path.join(self.units, UID, "sessions", "*", "journal*.jsonl")):
            os.remove(j)                                              # as if flashed outside this tool
        rc, out = self.run_stage("flash", "--delta", ok=False)
        self.assertIn("no proven super content", out)
        rc, out = self.run_stage("flash", "--record-only", ok=False)
        self.assertIn("not recorded", out)
        b_img = self.build_variant(flip_at=88 * MiB + 5)            # build B differs in the last slice
        n0 = len(self.state()["writes"])
        rc, out = self.run_stage("flash", "--delta-from", saved_a, "--no-wipe", "--delta-verify-base")
        self.assertIn("(asserted) over the journal model", out)
        self.assertIn("CLIP-CHECKPART OK part=super at=0x0", out)    # the asserted base was read back first
        w = self.which(self.writes_since(n0))
        self.assertEqual(sorted(w), sorted([("super", 88 * MiB), ("misc", 0)]), w)
        rc, out = self.run_stage("flash", "--record-only")            # journals (+assumed) now prove B
        fb = json.load(open(os.path.join(self.units, UID, "flashed_build.json")))
        self.assertTrue(fb["device_matches_build"])
        self.assertEqual(fb["build"]["images"]["super"], sha(b_img[:fixture.SUPER_PREFIX]))
        rc, out = self.run_stage("flash", "--delta", "--dry-run")    # nothing changed: misc + wipes only
        self.assertIn("super: 0 of 12 slices changed", out)

    def test_logo_stage(self):
        """The 'logo' stage: only logo_a/logo_b, never on a locked unit, consistent with flash's records."""
        self.prepare()
        self.env["CLIP_LOGO_SIZE"] = "%dx%d" % (fixture.LOGO_W, fixture.LOGO_H)
        for s_ in ("identify", "backup"):
            self.run_stage(s_)
        png, png2 = os.path.join(self.tmp, "logo.png"), os.path.join(self.tmp, "logo2.png")
        open(png, "wb").write(fixture.png_rgba(4, 6, bytes((200, 10, 20, 255)) * 24))
        open(png2, "wb").write(fixture.png_rgba(4, 6, bytes((1, 200, 3, 255)) * 24))
        corner = lambda: fixture.logo_entry(self.part("logo_b"), 0)[:4]  # noqa: E731
        centre = lambda: fixture.logo_entry(self.part("logo_b"), 0)[(9 * fixture.LOGO_W + 6) * 4:][:4]  # noqa: E731
        new = ("logo", "--logo", png, "--logo-bg", "#102030")
        before = self.emmc_sha()                                    # a locked unit: refused, nothing written
        rc, out = self.run_stage(*new, ok=False)
        self.assertIn("Nothing was written", out)
        self.assertEqual(self.emmc_sha(), before)
        self.run_stage("logo", ok=False)                            # --logo is required
        self.run_stage("logo", "--logo", png, "--logo-bg", "blue-ish", ok=False)

        self.run_stage("build", "--logo", png2)
        self.run_stage("flash")
        self.assertEqual(centre(), bytes((3, 200, 1, 255)))
        before, n0 = self.emmc_sha(), len(self.state()["writes"])
        others = {n: sha(self.part(n)) for n in self.stock if not n.startswith("logo_")}
        rc, out = self.run_stage(*new, "--dry-run")
        self.assertEqual(self.emmc_sha(), before)
        self.assertTrue(os.path.exists(os.path.join(self.units, UID, "work", "logo", "logo_preview.png")))
        rc, out = self.run_stage(*new)
        self.assertIn("CLIP-CHECKPART OK part=seccfg", out)
        self.assertIn("the last build contains another logo", out)
        self.assertEqual(sorted(self.which(self.writes_since(n0))), [("logo_a", 0), ("logo_b", 0)])
        self.assertEqual((corner(), centre()), (bytes((0x30, 0x20, 0x10, 255)), bytes((20, 10, 200, 255))))
        self.assertEqual({n: sha(self.part(n)) for n in others}, others)
        fb = json.load(open(os.path.join(self.units, UID, "flashed_build.json")))
        self.assertFalse(fb["device_matches_build"])

        n0 = len(self.state()["writes"])                            # again: nothing to do; a new background: written
        self.assertIn("already on the unit", self.run_stage(*new)[1])
        self.assertEqual(self.writes_since(n0), [])
        self.run_stage("logo", "--logo", png, "--logo-bg", "#ffffff")
        self.assertEqual(corner(), b"\xff" * 4)
        self.run_stage(*new)                                        # and back to an earlier plan
        self.assertEqual(corner(), bytes((0x30, 0x20, 0x10, 255)))
        n0 = len(self.state()["writes"])
        self.run_stage(*new, "--force")
        self.assertEqual(sorted(self.which(self.writes_since(n0))), [("logo_a", 0), ("logo_b", 0)])

        rc, out = self.run_stage("flash")                           # the same full flash again: its logo is written
        self.assertIn("a later session rewrote part of this plan", out)
        self.assertEqual(centre(), bytes((3, 200, 1, 255)))
        self.run_stage("logo", "--logo", "stock")
        for s_ in "ab":
            self.assertEqual(sha(self.part("logo_" + s_)), self.stock["logo_" + s_])
        self.assert_no_identifiers()

    def test_boot_logo_build_flash_delta_restore(self):
        self.prepare()
        for s_ in ("identify", "backup"):
            self.run_stage(s_)
        png = os.path.join(self.tmp, "logo.png")
        open(png, "wb").write(fixture.png_rgba(4, 6, bytes((200, 10, 20, 255)) * 24))
        rc, out = self.run_stage("build", "--logo", png, "--logo-bg", "#102030")
        self.assertIn("(boot logo: %s)" % png, out)
        arts = os.path.join(self.units, UID, "artifacts", "artifacts")
        man = json.load(open(os.path.join(arts, "artifacts.json")))
        self.assertEqual(man["write_order"][-3:], ["logo_b", "logo_a", "misc"])
        rc, out = self.run_stage("flash")
        self.assertIn("boot logo: logo_a custom (entries 0,3 replaced); logo_b custom (entries 0,3 replaced)", out)
        self.assertIn("-> logo_b(1) -> logo_a(1) -> misc(1) ->", out)          # the factory's order: misc last
        for s_ in "ab":
            self.assertEqual(self.part("logo_" + s_), open(os.path.join(arts, "logo_%s.img" % s_), "rb").read())
            e0 = fixture.logo_entry(self.part("logo_" + s_), 0)
            at = lambda x, y: e0[(y * fixture.LOGO_W + x) * 4:(y * fixture.LOGO_W + x) * 4 + 4]  # noqa: E731
            self.assertEqual(at(0, 0), bytes((0x30, 0x20, 0x10, 255)))      # background (BGRA)
            self.assertEqual(at(6, 9), bytes((20, 10, 200, 255)))           # the PNG, centred
            self.assertEqual(fixture.logo_entry(self.part("logo_" + s_), 3), e0)
            for i in (1, 2, 4):                                              # charging images untouched
                self.assertEqual(fixture.logo_entry(self.part("logo_" + s_), i),
                                 fixture.logo_entry(fixture.stock_logo(s_), i))
        # back to stock with a delta: only the two logos and misc are written
        self.run_stage("build", "--logo", "stock")
        n0 = len(self.state()["writes"])
        rc, out = self.run_stage("flash", "--delta", "--no-wipe")
        self.assertIn("super: 0 of 12 slices changed", out)
        self.assertEqual(sorted(self.which(self.writes_since(n0))), [("logo_a", 0), ("logo_b", 0), ("misc", 0)])
        for s_ in "ab":
            self.assertEqual(sha(self.part("logo_" + s_)), self.stock["logo_" + s_])
        # a build without --logo leaves the logos alone
        self.run_stage("build")
        rc, out = self.run_stage("flash", "--delta", "--no-wipe", "--dry-run")
        self.assertIn("boot logo: not in this build", out)
        # custom again; restore must put the stock logos back before it relocks seccfg
        self.run_stage("build", "--logo", png)
        self.run_stage("flash", "--delta", "--no-wipe")
        self.assertNotEqual(sha(self.part("logo_b")), self.stock["logo_b"])
        rc, out = self.run_stage("restore")
        for s_ in "ab":
            self.assertEqual(sha(self.part("logo_" + s_)), self.stock["logo_" + s_])
        self.assertEqual(sv4.parse_strict(self.part("seccfg", 0x400)).state(), (1, 0))
        self.assert_no_identifiers()

    def test_unit_that_never_used_its_other_slot(self):
        """Units 2 and 3 (2026-12-20): only slot _a was ever used; every _b partition is all zeros. --slot
        defaults to the unit's own active slot (_a); the factory makes no vbmeta/logo images for _b; the
        flash writes nothing to _b."""
        self.prepare()
        model = json.load(open(os.path.join(self.dev, "model.json")))
        P = {p["name"]: p for p in model["layout"]}
        with open(os.path.join(self.dev, "emmc.img"), "r+b") as f:
            for n, p in P.items():
                if n.endswith("_b"):
                    f.seek(p["start"])
                    f.write(b"\0" * p["size"])
            f.seek(P["misc"]["start"])
            f.write(misctool.build_normal(fixture.stock_misc(), "a"))
        self.run_stage("identify")
        uid = UID
        self.run_stage("backup", "--unit", uid)
        rc, out = self.run_stage("build", "--unit", uid, "--logo", "stock")          # no --slot
        self.assertIn("slot _a: the unit's active slot", out)
        art = json.load(open(glob.glob(os.path.join(self.units, uid, "artifacts", "**", "artifacts.json"),
                                       recursive=True)[0]))
        self.assertEqual(art["slot"], "a")
        for n in ("vbmeta_b", "vbmeta_system_b", "vbmeta_vendor_b", "logo_b"):
            self.assertNotIn(n, art["images"])
        self.assertIn("logo_a", art["images"])
        rc, out = self.run_stage("flash", "--unit", uid)
        self.assertIn("vbmeta_b: not written (all zeros in the backup", out)
        for n, p in P.items():
            if n.endswith("_b"):
                self.assertEqual(self.part(n).count(0), p["size"], "%s was written" % n)
        def part_at(addr):                       # writes are logged as [address, length, sha]
            for n, p in P.items():
                if p["start"] <= addr < p["start"] + p["size"]:
                    return n
        written = {part_at(w[0]) for w in self.state()["writes"]}
        self.assertFalse([w for w in written if w and w.endswith("_b")], written)
        self.assertTrue({"vbmeta_a", "vbmeta_system_a", "vbmeta_vendor_a", "super", "misc", "logo_a"} <= written, written)

    def test_reset_leaving_da_mode_is_detected(self):
        self.prepare()
        for s_ in ("identify", "backup", "build"):
            self.run_stage(s_)
        m = json.load(open(os.path.join(self.dev, "model.json")))
        m["behaviour"]["reset_leaves_da"] = True
        json.dump(m, open(os.path.join(self.dev, "model.json"), "w"))
        rc, out = self.run_stage("flash")
        self.assertIn(">>> HUMAN: USB shows 0e8d:2001: the unit is stuck in MediaTek DA mode. Hold POWER ~10 s", out)
        self.assertIn("[lab] the unit is up on adb", out)
        self.assertGreaterEqual(self.state()["power_presses"], 1)

    # ----------------------------------------------------------------- battery and brownout
    def set_state(self, **kw):
        st = self.state()
        st.update(kw)
        json.dump(st, open(os.path.join(self.dev, "state.json"), "w"))

    def model(self):
        from provlib import delta
        from provlib.unit import Unit
        m = delta.device_model(Unit(UID, root=self.units))
        return {p: {o: v[:2] for o, v in r.items()} for p, r in m.items()}    # content only, not file names

    def test_battery_gate(self):
        self.prepare()
        for s_ in ("identify", "backup", "build"):
            self.run_stage(s_)
        self.set_state(power="android")                              # adb up: the battery is measured
        bat = os.path.join(self.dev, "battery.json")
        json.dump({"level": 30, "voltage": 3650, "status": 3, "usb": False}, open(bat, "w"))
        n = self.state()["sessions"]
        rc, out = self.run_stage("flash", ok=False, gate=True)
        self.assertIn("battery gate: level 30% < 50%; voltage 3.65 V < 3.80 V", out)
        self.assertIn(">>> HUMAN: BROM/DA does NOT charge the battery", out)
        self.assertEqual(self.state()["sessions"], n)                 # no BROM session was started
        st = json.load(open(os.path.join(self.units, UID, "status.json")))
        self.assertEqual((st["battery"]["verdict"], st["battery"]["percent"]), ("low", 30.0))
        json.dump({"level": 80, "voltage": 3700, "status": 2, "usb": True}, open(bat, "w"))
        rc, out = self.run_stage("flash", ok=False, gate=True)
        self.assertIn("voltage 3.70 V < 3.80 V", out)
        self.assertNotIn("level 80%", out.split("battery gate:")[-1])
        rc, out = self.run_stage("flash", "--min-battery", "40%,3.6V", gate=True)   # threshold lowered: flashes
        self.assertIn("-> ok", out)
        self.assertIn("CLIP-REBOOT off sent", out)
        self.env["FAKE_AUTOPOWER"] = "0"                             # nobody presses POWER: it stays off
        self.set_state(power="off")                                  # no adb: cannot be measured
        rc, out = self.run_stage("flash", ok=False, gate=True)
        self.assertIn("no adb to measure the battery", out)
        rc, out = self.run_stage("flash", "--force-low-battery", "--profile", "clean", gate=True)
        self.assertIn("battery unmeasured; proceeding (--yes --force-low-battery)", out)
        st = json.load(open(os.path.join(self.units, UID, "status.json")))
        self.assertEqual(st["battery"]["verdict"], "unmeasured")

    def test_brownout_stops_early_and_records_nothing(self):
        self.prepare()
        for s_ in ("identify", "backup", "build", "flash"):          # sessions 1, 2, 3
            self.run_stage(s_)
        self.build_variant(flip_at=20 * MiB + 1)
        fb = os.path.join(self.units, UID, "flashed_build.json")
        fb_before, model_before, emmc_before = open(fb, "rb").read(), self.model(), self.emmc_sha()
        m = json.load(open(os.path.join(self.dev, "model.json")))
        m["behaviour"]["early_drop"] = [4]                           # attempt 1: drop at the DA stage-1 jump
        m["behaviour"]["drops"] = [{"session": 5, "after_io": 512 << 10}]   # attempt 2: drop in the first checkpart
        json.dump(m, open(os.path.join(self.dev, "model.json"), "w"))
        rc, out = self.run_stage("flash", "--delta", "--no-wipe", ok=False)
        self.assertIn(">>> HUMAN: repeated early USB drops \u2014 likely low battery. Charge the unit for "
                      "30\u201360 min before retrying.", out)
        self.assertIn("stopped after 2 consecutive early USB drops", out)
        self.assertEqual(self.state()["sessions"], 5)                 # 2 attempts, not 6
        self.assertEqual(self.emmc_sha(), emmc_before)                # nothing written
        self.assertEqual(open(fb, "rb").read(), fb_before)            # flashed_build.json untouched
        self.assertEqual(self.model(), model_before)                  # the journals prove nothing new
        rc, out = self.run_stage("flash", "--delta", "--no-wipe")     # charged: the same delta now works
        self.assertIn("super: 1 of 12 slices changed", out)
        self.assertTrue(json.load(open(fb))["device_matches_build"])

    def test_torn_write_makes_range_unknown(self):
        self.prepare()
        for s_ in ("identify", "backup", "build", "flash"):
            self.run_stage(s_)
        a_img = open(os.path.join(self.dev, "gsi_super.img"), "rb").read()
        self.build_variant(flip_at=20 * MiB + 1)
        fb = os.path.join(self.units, UID, "flashed_build.json")
        fb_before = open(fb, "rb").read()
        self.assertIn(16 * MiB, self.model()["super"])
        m = json.load(open(os.path.join(self.dev, "model.json")))
        m["behaviour"]["drops"] = [{"session": 4, "after_io": (2816 << 10) + 2048 + (4 << 20)}]  # mid super write
        json.dump(m, open(os.path.join(self.dev, "model.json"), "w"))
        rc, out = self.run_stage("flash", "--delta", "--no-wipe", "--max-attempts", "1", ok=False)
        self.assertEqual(open(fb, "rb").read(), fb_before)
        self.assertNotIn(16 * MiB, self.model()["super"])             # torn slice: unknown, not "old"
        self.build_variant(restore=a_img)                            # back to build A ...
        rc, out = self.run_stage("flash", "--delta", "--no-wipe")
        self.assertIn("super: 1 of 12 slices changed (0x1000000)", out)   # ... the torn slice is rewritten
        self.assertEqual(self.part("super")[:fixture.SUPER_PREFIX], a_img[:fixture.SUPER_PREFIX])

    def test_retry_cap_on_persistent_bad_write(self):
        parts = {p["name"]: p for p in fixture.layout()[0]}
        self.prepare(behaviour={"corrupt": [{"abs_offset": parts["vbmeta_b"]["start"] + 100, "times": 99}]})
        self.run_stage("identify")
        self.run_stage("backup")
        self.run_stage("build")
        rc, out = self.run_stage("flash", "--max-attempts", "5", ok=False)
        self.assertIn("failed verification 3 times", out)
        self.assertNotIn("CLIP-REBOOT", out)                        # never rebooted into a bad flash

    def test_no_device_times_out(self):
        self.prepare(behaviour={"no_device": [1]})
        p = subprocess.run([os.path.join(PROV, "provision.sh"), "identify", "--yes", "--unplug-grace", "0",
                            "--wait-timeout", "4"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=120)
        out = p.stdout.decode()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no unit appeared", out)

    def test_adb_entry_without_human(self):
        self.prepare(power="android")
        rc, out = self.run_stage("identify")
        self.assertIn("entry: ", out)
        self.assertIn("reboot -> rc 0", out)
        self.assertNotIn(">>> HUMAN: PLUG IN", out)
        self.assertEqual(self.state()["reboots"][-1], "reset")      # intermediate sessions always power off


if __name__ == "__main__":
    unittest.main(verbosity=2)
