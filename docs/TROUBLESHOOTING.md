# Troubleshooting

Logs: every session attempt writes a redacted log, `~/clip_units/<unit>/sessions/<name>/attempt_NN.log`
(identify before the unit is known: `~/clip_units/.staging/identify-*/`). The console transcript is in
`~/clip_units/<unit>/logs/`. Live state for scripts: `~/clip_units/<unit>/status.json`.
USB mode by hand: `lsusb | grep 0e8d` → `2000` preloader, `0003` BROM, `2001` DA, nothing = off/not seen.
(macOS: `ioreg -p IOUSB -l -w 0 | grep -A8 '"idVendor" = 3725'`, see `SETUP_MACOS.md` §3.)

## 1. The unit is never caught ("Still waiting for the unit")

- It must be **off** and the cable **unplugged** before the command starts; plug in only when told. No
  buttons. If the screen is on, hold POWER ~10 s until dark.
- Cable: must carry data. Try another one and another port (no dock).
- `./kit doctor`: udev access (over SSH you need the group rule, not only `uaccess`), ModemManager and
  brltty inactive.
- `dmesg -w` while plugging in: you should see `0e8d:2000` appear for a moment. Nothing at all with a
  known-good cable = flat battery: charge (see §5).

## 2. `preloader dump failed`

The kamakiri payload did not run or did not return a preloader. Re-run `./kit identify` (it retries up
to 3 times per run). If it keeps failing, use the reference file from the first unit:
`./kit identify --no-dump-preloader --preloader FILE` (on the lab box:
`~/clip_total3_backup/preloader_r2351_kozen_b1_payclip.bin`). Note the outcome in `TIMELINE.md`.

## 3. `DRAM setup failed` / `the DA stalled after the catch`

The DA's stage 2 runs from DRAM, and DRAM is initialised with the EMI settings inside the preloader
passed with `--preloader`. A preloader from another unit with different RAM chips will not work. Use the
unit's own: `./kit identify --dump-preloader`. Every later session uses the preloader identify succeeded
with (`unit.json` → `preloader`).

## 4. `caught the unit: hwcode 0x…` other than 0x707

Not an MT6768: not a Total 3. Stop.

## 5. Repeated early drops / brownout

**Open incident (2026-12-22): two units stopped turning on after sessions with early drops, and unit 1 never
recovered. The low-battery cause below is unproven. After early drops, stop: no more sessions on that unit, and
none on another unit, until the cause is known.**

Two drops within 30 s of the catch, with nothing done, stop the stage: the battery is too low for BROM.
Charge on a good USB-C charger. A unit that shows nothing at all (no LED, no USB) after a deep discharge
may need 1–2 hours, unplugging and replugging the charger every ~30 min; if a USB-C PD brick does
nothing, try a plain 5 V USB-A adapter with an A-to-C cable (the first unit, 2026-12-19).

Drops with a well-charged unit point at the cable or the port: another short data cable, straight into the
machine, no hub. `sudo dmesg -T | grep -i usb | tail` shows the kernel's side (`error -71` = a bad link).

**After Ctrl-C, before you plug the unit in again:** `ps -eo pid,etime,cmd | grep -i '[m]tk'` must print nothing.
Before the 2026-12-22 fix `./provision.sh` left its mtkclient waiting, and at the next plug-in that would run its
script, writes included. Stop a leftover that is still waiting with `kill <pid>` (that exact number). Never kill one
that is writing.

## 6. After a session the unit does not boot / stays dark

All sessions end with a clean power-off: press POWER 2–3 s. If `lsusb` shows `0e8d:2001` (DA mode), hold
POWER ~10 s until it is off, then press it again. A dm-verity "power off in 5 s" screen after a `restore`
means seccfg+0x10 is set: do not retry; read `total3` PROCEDURES §3 (the misc OTA flag trick) first.

## 7. `verify-backup` reports MISMATCH

The device and the backup differ in a partition the unit does not rewrite by itself. Do not modify the
unit. Run `./kit backup --force`, then `./kit verify-backup` again. If it repeats on the same partition,
keep both logs and investigate (eMMC errors, a session problem) before anything else.

## 8. `doctor` warnings

- "only uaccess rules": fine at a local desktop seat, not over SSH: `./kit doctor --fix`.
- "exists but is root-only (0600)": works; `sudo chmod 644 /etc/udev/rules.d/70-clip-provision-mtk.rules`.
- "not on an encrypted volume": recommended, not required (SETUP_LINUX §5).
- "runner lock" held: another kit or `provision.sh` run is active. Wait for it; never kill by pattern.

## 9. `carrier` cannot read the backup

`ERROR: cannot read the stock filesystems: install dump.erofs and fsck.erofs`: the machine lacks
`erofs-utils`. Install it, then re-run `./kit carrier`:
- Arch: `sudo pacman -S --needed erofs-utils e2fsprogs`
- Debian/Ubuntu: `sudo apt install erofs-utils e2fsprogs` (Debian 12's 1.5 has no `dump.erofs --cat`; the kit
  falls back to `fsck.erofs --extract` by itself)
- Fedora: `sudo dnf install erofs-utils e2fsprogs`

`./kit setup --install-packages` installs it too, and `./kit doctor` flags it (`tool dump.erofs`). Also
check that `super.bin` exists in the backup. `status: unknown-sim` is not an error: pass `--numeric`
(CARRIER.md §3).

## 10. `build`: `avbtool cannot parse vbmeta_b.bin` (or `_a`)

A unit that has only ever used one slot has the other slot all zeros. Builds before K20 expected vbmeta
images for both slots. Update (`git pull`) and run the same `./provision.sh build` again: it prints
`slot _b is empty … no vbmeta images for it` and the flash leaves that slot alone. Nothing needs to be
re-read from the unit; the backup is complete.

## 11. `backup: X.bin differs between its two reads` / a file missing from a complete backup

- Kits before 2026-12-20 (`4330dd7` and older): `kit backup --force` kept the old first reads and compared
  them with new second reads. If the unit had booted Android in between (e.g. for `kit carrier`), a
  volatile partition (nvcfg, nvdata) differed and **both copies were deleted**, while `kit backup` still
  said "already complete". Recovery: put the file back from your second copy
  (`cp <copy>/<unit>/backup/nvcfg.bin ~/clip_units/<unit>/backup/`, then
  `./kit verify-backup --unit $U --offline`), or update the kit and run `./kit backup --unit $U`: it sees
  the missing file and re-reads only that partition (one plug-in, about a minute). Delete the leftover
  scratch `backup/.chunks` and `backup/.verify` afterwards.
- Current kit: `--force` moves the old backup to `backup.prev-<time>` and reads everything in one session;
  two reads that differ are kept in `backup/.mismatch/<time>/`, never deleted; re-running `kit backup`
  reads that partition again.

## 12. `backup sanity check failed`

- `vbmeta_b.bin has no AVB0 magic` (and `vbmeta_system_b`, `vbmeta_vendor_b`) from a kit older than K17:
  the unit has only ever used slot `_a`, so every `_b` partition is all zeros. That is normal (unit 2).
  Update the kit (`git pull`) and re-run `./kit backup --unit $U`: it finishes from the files on disk,
  without a new BROM session, and prints `slot _b is empty`.
- `… has no AVB0 magic (and is not empty)`, `the active slot … has empty vbmeta partitions`, `seccfg`,
  `gpt` or `super.bin` problems: real damage or a misread. Do not modify the unit. Keep the files, re-run
  `./kit backup --force`, and ask.

## 13. `build`: `build needs the unit's carrier file` / `the carrier is not decided`

There is no default carrier (K37): every build is given the unit's `carrier.json`.
- `build needs the unit's carrier file: --carrier …`: add `--carrier ~/clip_units/<unit>/carrier.json`
  to the same command. If the message says `not there yet`, run `./kit carrier --unit <unit>` first (it
  needs the unit's complete backup; §9 if it cannot read it).
- `--carrier …: no such file`: wrong path, or the unit folder was copied without `carrier.json`. Run
  `./kit carrier --unit <unit>` where the backup is.
- `ERROR: --carrier …: the carrier is not decided (…)`: the file exists but `kit carrier` could not choose
  an APN (`unknown-sim`, `needs-choice`, `no-stock-entry`). Give the SIM's MCC+MNC with `--numeric` or
  choose among the stock APNs with `--apn` (`CARRIER.md` §3–4), then build again.
- `give the carrier once`: both `--carrier FILE` and `--factory-arg=--carrier` were given. Keep one.
- The image is flashed but there is no mobile data: `EVERY_UNIT.md` E3.

## 14. microG builds and Play apps

- **`microg: … is missing: run 'python3 setup/fetch.py --microg'`**: the optional downloads are not in the cache.
- **`requests privileged permissions missing from the allowlist`**: a new microG version asks for more. Do not work
  around it: the image would boot-loop. Review the permission, then list it (granted or denied) in
  `provision/factory/microg/privapp-permissions-microg.xml`.
- **`services.jar sha256 … is not the reviewed one`**: the GSI changed; the patch needs a new review.
- **An app says the device is not compatible / closes** (YouTube did, 2026-12-22): the image has no Google
  Play services. `adb logcat -d | grep GooglePlayServices` shows `error 9`. Build with `--microg`.
- **The unit does not finish booting after a `--microg` flash:** the first boot can take longer. If it keeps
  restarting, save `adb logcat -b crash -d` if adb answers, then build without `--microg` and flash again.

## 15. Settings closes a screen by itself (AOSP image)

Settings crashed; `adb logcat -b crash -d` names the cause.

- A SIM's details: fixed in images built since 2026-12-25 (K49). Older image: rebuild and reflash.
- Developer options on a lab image: fixed by K51 (two policy rules); needs a rebuild and a reflash.
- Settings uses ~40 % of a core after Developer options was opened (lab image with K51 but not K52): stop it with
  `adb shell am force-stop com.android.settings`; fixed by K52 (`lab_adb.rc`), needs a rebuild and a reflash.
- Accessibility, Text-to-speech output: the image has no speech engine and the screen crashes. Not fixed.
