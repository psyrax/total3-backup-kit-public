# Clip Total 3 provisioning: quick start

`./provision.sh` takes a factory-stock, **locked** Clip Total 3 (Kozen K1352, MT6768, eMMC, Android 15
OEM vendor, Virtual A/B) to the AOSP 15 GSI with all POS hardware, over BROM with the patched
mtkclient. Runs on any Linux (x86_64) machine set up with `./kit setup` (repo `docs/SETUP_LINUX.md`). Only one device model is supported; the tool refuses
anything whose BROM hwcode is not `0x707`.

```sh
cd ~/total3-backup-kit              # the repo root: its ./provision.sh sets the paths and runs provision/
./provision.sh deps                 # once per box (may ask for sudo: udev rule, ModemManager)
./provision.sh all --yes --carrier ~/clip_units/<unit>/carrier.json   # identify -> backup -> build -> flash -> verify
./provision.sh flash --dry-run      # print every mtk script and command; nothing is executed
```

**Every build needs the unit's `carrier.json`** with status `decided` (written by `./kit carrier` from
the unit's backup, repo `docs/CARRIER.md`). There is no default carrier (K37): without `--carrier`,
`build` stops before the factory runs. On a factory-fresh unit that file cannot exist before the backup,
so `all` stops at `build`: run `./kit carrier --unit <unit>`, then go on stage by stage (`build --unit
<unit> --carrier …`, `flash`, `verify`). The usual path is the kit first, then the flasher: repo
`docs/EVERY_UNIT.md`.

Every stage runs alone and resumes where it stopped: re-run the same command after any failure.
`--yes` answers the destructive-step confirmations; without it you type `yes`.

## Battery first

**BROM/DA does not charge the battery.** A long session (backup ~20 min, full flash ~12 min) runs on
the battery alone, and a low battery browns out mid-session (2026-12-19: five early USB drops in a row,
then the unit would not power on until it had charged). Keep sessions on a well-charged unit:
- Write sessions (`flash`, `restore`) start only if `adb shell dumpsys battery` shows at least
  `--min-battery` (default `50%,3.8V`; level or voltage below either refuses). The reading goes into
  `status.json` (`battery`). Without adb the tool cannot measure: it asks you to confirm the unit is
  charged above 50%, or needs `--yes --force-low-battery`. `--force-low-battery` overrides the gate.
- The runner stops after 2 consecutive early drops (within 30 s of the unit being caught, nothing
  completed: DA stage-1 jump or the first reads) and prints `>>> HUMAN: repeated early USB drops —
  likely low battery. Charge the unit for 30–60 min before retrying.` instead of using all 6 attempts.
  Tunable: `--brownout-window`, `--brownout-drops`.
- A failed run records nothing: `flashed_build.json` is rewritten only after a successful flash, and
  `da wslice` journals a `writing` intent before each write, so a slice torn by a drop becomes
  "unknown" in the device model and is always rewritten by the next delta.

## What the human does

Lines starting with `>>> HUMAN:` are for the person at the bench (they are also mirrored into
`~/clip_units/<unit>/status.json` for an orchestrator to poll).

| When | Physical step |
|---|---|
| Before each BROM session (factory unit, no adb) | Make sure the unit is **OFF** (if the screen is on or stuck: hold POWER ~10 s until dark). **UNPLUG** the USB cable. |
| When told "PLUG IN now" | Plug the USB cable into the lab box. **Press no button.** The tool catches the preloader, crashes it into BROM and runs the session. |
| Lab unit already running our image (adb up) | Nothing: the tool runs `adb reboot` and catches the unit in the preloader by itself. |
| After a dropped session | Usually nothing (the tool re-catches a self-resetting unit). If prompted: hold POWER ~10 s until off, then unplug and plug in. |
| After the final flash | The tool powers the unit **OFF** cleanly (stock `reset`), then prints `>>> HUMAN: press POWER 2-3 s; if the screen stays dark or USB shows 0e8d:2001, hold POWER ~10 s`. Then: orange "unlocked" notice (~5 s) and an unattended boot. The lab profile polls adb and also warns if USB shows 0e8d:2001 (DA mode). |
| verify, clean profile | Tick the printed checklist (print, chip, swipe, tap, display, SIM data, cameras). |

## Stages, order and duration (at the measured ~10 MB/s BROM throughput)

| # | Stage | Device? | What it does | Typical time |
|---|---|---|---|---|
| 0 | `deps` | no | host tools, 0e8d udev rule (installs with sudo), ModemManager stopped, groups, Python deps, builds `flash/mtkclient_v2` | < 1 min |
| 1 | `identify` | BROM | hwcode must be 0x707; unit id = `k1352-` + sha256(ME_ID)[:16] (raw ID never printed or stored); reads GPT, seccfg head, misc, boot1 preloader; switches to the unit's own preloader if it differs | ~1 min + replug |
| 2 | `backup` | BROM | every partition except `userdata`, `mrdump` into `~/clip_units/<unit>/backup/` per `BACKUP_FORMAT.md` (+ boot1/boot2, gpt_backup), critical partitions read twice, SHA256SUMS + BACKUP_INFO, sanity checks | ~20 min (11 GiB) + replug |
| 3 | `build` | no | `factory/build_artifacts.sh` -> `~/clip_units/<unit>/artifacts/` (contract: `flash/FACTORY_INTERFACE.md`) | factory-dependent |
| 4 | `flash` | BROM | clean seccfg unlock (3,0) -> 6x vbmeta -> super (only LP-live ranges, 32 MiB slices, each read back and SHA-256-compared in-session, LP metadata slice last) -> [logo_b, logo_a, only with build --logo] -> misc (chosen slot) -> init_boot (stock) -> zero first 8 MiB of metadata and userdata -> DA reboot | ~12 min (3.5 GiB live super) + replug |
| 5 | `verify` | adb | lab: boot_completed, Enforcing, slot, lights/health HALs, /dev/ttyS1, xc-posild + posrelay, mobile data, SELinux denial summary; clean: manual checklist | 1-3 min |
| - | `logo` | BROM | only the power-on logo: `logo_a`/`logo_b` from the unit's backup with `--logo PNG\|stock`, `--logo-bg`; needs an unlocked unit | ~1-2 min + replug |
| - | `restore` | BROM | stock restore from the backup: boot chain + logo_a/logo_b + super + misc (compare-before-write), wipe metadata/userdata heads, seccfg **last** (relocks; `--keep-unlocked` skips it) | ~35 min |

## Partial reflash (delta)

```sh
./provision.sh build --unit <id> --carrier <carrier.json> ...   # new build (may overwrite the old artifacts)
./provision.sh flash --unit <id> --delta --dry-run        # what would be written
./provision.sh flash --unit <id> --delta [--no-wipe] --yes
./provision.sh flash --unit <id> --delta-from <old artifacts dir | old super.img> [--delta-verify-base]
./provision.sh flash --unit <id> --record-only            # record the current artifacts as on the unit (proof required)
```
Writes only the 32 MiB super slices and the vbmeta/init_boot images whose sha256 differs from what is
on the unit, plus misc (always: boot control changes on the device) and the metadata/userdata head
wipes (unless `--no-wipe`, for an app/policy update that keeps /data). Same in-session readback
verify. "What is on the unit" = the latest verified write per range from every session journal
(`~/clip_units/<unit>/sessions/*/journal*.jsonl`), so it survives the factory overwriting the old
images. `--delta-from` asserts an explicit base instead (`--delta-verify-base` reads every skipped
super slice back, read-only, first). After every successful flash the tool writes
`~/clip_units/<unit>/flashed_build.json` (device content, build identity, history). A write made
outside the tool (fastbootd is recorded as an invalidation) makes the model stale: use
`--delta-verify-base` or a full flash then.

`all` = deps, identify, backup (skipped if complete), build, flash, verify. A factory unit needs three
plug-ins (identify, backup, flash) and possibly one POWER press at the end; a lab unit with adb needs
none. `build` (and so `all`) needs `--carrier` with the unit's decided `carrier.json` (see the top).

## Custom boot logo (optional)

```sh
./provision.sh build --unit <id> --carrier <carrier.json> ... --logo ~/my_logo.png [--logo-bg '#000000']   # PNG <= 720x1600, centred
./provision.sh build --unit <id> --carrier <carrier.json> ... --logo stock                                  # back to the stock logo
```
The white "clip" screen before the Android boot animation is LK's power-on logo (entry 0 of
`logo_<slot>`, docs/STATUS.md §3.27). `--logo` makes the factory repack the unit's own `logo_a` and
`logo_b`: every entry equal to entry 0 (0 and 38) becomes the PNG as one 720x1600 frame (a smaller PNG
is centred on `--logo-bg`, default: its top-left pixel if opaque, else black; no scaling); everything
else of the unit's image is kept. Check `artifacts/artifacts/logo_preview.png` (entry 0 decoded back),
then `flash` (or `flash --delta`) writes both logo partitions before misc. The flasher re-checks each
logo against the unit's backup (only the boot-logo entries may differ) before any device contact. A
build **without** `--logo` has no logo artifacts and the flash leaves the logo partitions alone. The
images keep the OEM signature blocks, which no longer match: LK skips the check only while seccfg is
unlocked, so `restore` puts the stock logos back before it relocks.

**Rounded corners.** The panel's corners are rounded and the GSI assumes square ones, so the clock and the status
icons are cut. `--factory-arg=--corner-padding --factory-arg=27` adds a static overlay that sets the framework's
`rounded_corner_content_padding` (dp, 1..96; 27 suits a unit at density 238). Off by default (K50).

**Only the logo, without an image build** (stage `logo`):
```sh
./provision.sh logo --unit <id> --logo ~/my_logo.png --logo-bg '#102030' --dry-run   # makes the preview, writes nothing
./provision.sh logo --unit <id> --logo ~/my_logo.png --logo-bg '#102030'
./provision.sh logo --unit <id> --logo stock
```
It makes the same two images from the unit's backup, applies the same check, and writes `logo_a` and `logo_b` in one
BROM session (battery and POWER as for `flash`). Nothing else is written: not `misc`, not `seccfg`, no wipe. The
session first compares seccfg with this unit's unlocked state (known from `identify`) and stops before any write if
the unit is locked. Preview: `~/clip_units/<id>/work/logo/logo_preview.png`. A later `flash` of a build made with
another `--logo` writes that build's logo back; the stage warns about it.

## microG and Aurora Store (optional)

```sh
python3 setup/fetch.py --microg                                                   # once per machine
./provision.sh build --unit <id> --carrier <carrier.json> ... --microg            # then a full flash, with the wipe
```
Off by default. It patches the GSI's `services.jar`, so do not combine it with `--no-wipe`: Android must start on
fresh data for microG's first-boot grants. Give `--microg` on **every** rebuild of that unit, or the next flash
removes it. Details and checks: repo `docs/MICROG.md`.

## Useful options

`--slot a|b` (default: the unit's own active slot, from its backup) · `--profile lab|clean` · `--super-mode fastbootd` (fallback: flash `system`
through fastbootd instead of writing super over BROM) · `--super-coverage full` (write every byte of
super) · `--reboot-mode off|home|wdt` (default `off` = stock `reset`, a clean power-off; `home` and
`wdt` are UNRELIABLE on the K1352: they powered it off, or left it in DA mode 0e8d:2001) · `--init-boot FILE` ·
`--zero-avb-record` · `--entry human` (never use adb) · `--max-attempts N` · `--slice-mib N` ·
`--wipe-mib N` · restore: `--keep-unlocked`, `--full`, `--with-calibration` · build: `--carrier FILE`
(**required**: the unit's `carrier.json`, status `decided`; no default carrier), `--lab-adbkey FILE`
(repeatable), `--microg` (microG + Aurora Store, off by default; repo `docs/MICROG.md`), `--factory-arg ARG`, `--logo PNG|stock`, `--logo-bg #RRGGBB` · backup: `--import DIR` (use an existing full dump of THIS unit,
e.g. `dump_main/`; it must carry hwparam.json whose ME_ID hash equals the unit id, and the same GPT
layout; files are copied and hash-checked, `--import-mode symlink` links instead) · `--preloader FILE`
(default: the preloader the unit's identify session succeeded with; the unit's own boot1 copy is saved
in `~/clip_units/<unit>/preloader/` as a fallback) · `--skip-verify-rows`.

Super coverage `auto` (default): if the factory's `artifacts.json` gives `super_write_bytes`, the
whole prefix is written (exactly that many bytes from offset 0); otherwise only LP-live ranges. The
factory's `write_order` is followed (misc last), then the metadata/userdata wipes. The manifest's
`verify` rows (boot_b, vendor_boot_b, dtbo_b, lk_b) are checked on the device, read-only, before
the first write; a mismatch ends the session with nothing written.

## Where things are

| Path | Content |
|---|---|
| `provision.sh` | entry point (thin wrapper around `flash/lib/provlib/cli.py`) |
| `flash/lib/provlib/` | runner, planner/state, seccfg V4, misc, GPT/LP/sparse, image checks, redaction, stages |
| `flash/patches/clip_ext.py`, `apply_v2.py` | the mtkclient change; builds the copy `flash/mtkclient_v2` (wrapper `flash/bin/mtkp2`) |
| `flash/tests/` | offline harness (fake mtkp, fake adb/fastboot, fake factory); `run_tests.sh`, `RESULTS.txt` |
| `flash/DEPENDENCIES.md` | flasher-side dependencies, the mtkclient change, safety design, live-test list |
| `~/clip_units/<unit>/` | per-unit (0700, never in git): `unit.json`, `stages.json`, `status.json`, `backup/`, `artifacts/`, `sessions/<stage>/attempt_NN.{mtks,log,json}`, `state.json`, `journal.jsonl` |

## Never

Stock `mtkp da seccfg unlock` (blocked in `mtkclient_v2`; it sets seccfg +0x10=1 and LK then powers
off in 5 s on every boot) · relocking seccfg with a custom boot logo on the unit (use `restore`) · `fastboot wipe-super`/`flashall`/`snapshot-update cancel` · writing
gpt/preloader/boot1/boot2/lk from this tool (only `restore` writes lk, from the unit's own backup) ·
overwriting `~/clip_total3_backup/dump_main/`.
