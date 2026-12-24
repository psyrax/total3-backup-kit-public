# Setting up a Linux machine from zero

Target: a current Linux on **x86_64** (the Android NDK and SDK tools are x86_64 Linux builds). **Arch** is
the reference and the tested one; Fedora and Debian 12 / Ubuntu 24.04 are covered by `./kit setup` but
untested, and Debian/Ubuntu need `lpmake`/`lpdump`/`lpunpack`/`avbtool` built by hand (see §2). A VM works only if
it can pass USB through *and* survive re-enumeration (the unit changes USB identity three times in a few
seconds: preloader `0e8d:2000` → BROM `0e8d:0003` → DA `0e8d:2001`). Bare metal is strongly preferred.

## 1. What you need on the bench

- The unit and **its own charger**, or a good USB-C charger. BROM/DA sessions do **not** charge the
  battery and a low battery browns out mid-session (incident 2026-12-19). Charge to > 50 % first.
- A **data** USB-C cable (A-to-C or C-to-C) that you know carries data. Short is better.
- A USB port directly on the machine. Avoid docks and long hub chains.
- At least 40 GiB free for `~/clip_units` (one backup is ~10.5 GiB; re-reads need room too).
- Room for a second, verified copy of each backup (`kit copy`, ~11 GiB per unit): any folder outside the
  unit's own folder works. An external drive kept elsewhere also survives a disk failure or a lost machine.

## 2. Packages

`./kit setup` checks for these and prints the install command; `./kit setup --install-packages` runs it
with sudo after asking.

| Distro | Backup side (always) | Flasher side (unless `--backup-only`) |
|---|---|---|
| Arch | `git python libusb usbutils android-tools erofs-utils e2fsprogs lz4` | `libxml2 unzip util-linux file gcc make flex pkgconf pcre2 jdk-openjdk` |
| Debian 12 / Ubuntu 24.04 | `git python3 python3-venv libusb-1.0-0 usbutils adb erofs-utils e2fsprogs lz4` | `libxml2-utils unzip util-linux bsdextrautils file gcc make flex pkg-config libpcre2-dev default-jdk-headless python3-dev android-sdk-libsparse-utils` + **lpmake, lpdump, lpunpack, avbtool built from https://github.com/nmeum/android-tools** (not packaged) |
| Fedora | `git python3 libusb1 usbutils android-tools erofs-utils e2fsprogs lz4` | `libxml2 unzip util-linux file gcc make flex pkgconf-pkg-config pcre2-devel java-21-openjdk-devel python3-devel` |

Flasher side, what each is for: `android-tools` (`lpmake`/`lpdump`/`lpunpack` build and check `super`,
`img2simg`/`simg2img`, `avbtool` checks the stock images against the unit's signed vbmeta), `e2fsprogs`
(edit the GSI's ext4 system image), `erofs-utils` (read the stock EROFS partitions), `libxml2` (`xmllint`),
`lz4` (init_boot ramdisk check), a **JDK** (compiles and signs the POS app), `gcc`/`make`/`flex`/`pcre2`/
`pkgconf` and the Python headers (build the SELinux tools and setools).

What each is for: `git` (fetch the pinned mtkclient, record the kit commit), `python3` ≥ 3.9 with venv,
`libusb` (pyusb talks to the unit through it), `usbutils` (`lsusb`, to see the USB mode by hand),
`adb` (optional: BROM entry without a human, battery reading, carrier read), `erofs-utils` and
`e2fsprogs` (`carrier` reads the stock APN list out of the backup's system image; every image build needs
the `carrier.json` it writes, see §3). `lz4` (the `lz4` tool: the offline tests build a
fake lz4 `init_boot`, and the image checks read lz4 ramdisks). Debian 12's
erofs-utils (1.5) has no `dump.erofs --cat`; the kit falls back to `fsck.erofs --extract` there.

Python packages go into the repo's own venv (`.venv/`), pinned in `setup/requirements.txt` to the
versions that ran every proven session: pyusb 1.3.1, pyserial 3.5, pycryptodomex 3.23.0,
colorama 0.4.6. `uv` 0.13.14 is there too (`.venv/bin/uv`), for the front panel logo tool
([FRONT_LOGO.md](FRONT_LOGO.md)); if the machine has no `uv`, setup links it as `~/.local/bin/uv` and, when that
folder is not on the PATH, adds it in `~/.zshrc` or `~/.bashrc` (then open a new terminal). mtkclient's GUI, FUSE and emulation extras are not installed: the kit does not use them.
Never `pip install mtkclient` or use a distro mtkclient for this unit: the kit runs only its own build.

## 3. Get the kit and build it

```sh
git clone <this repo> ~/total3-backup-kit
cd ~/total3-backup-kit
./kit setup                 # add --install-packages to install missing packages (asks before sudo)
```

`setup` = packages check → `.venv` + pinned packages → `mtkclient/build_mtkclient.py` (fetches
`https://github.com/bkerler/mtkclient` at commit `5a863ee…`, checks the tree hash, applies the two
patches, checks the four changed files against the proven lab build) → enables `hooks/` as git hooks →
`./kit doctor`. Without internet: put a checkout of that commit somewhere and run
`./kit setup --src /path/to/mtkclient`. Re-run `./kit setup --rebuild` to rebuild mtkclient.

### The flasher part of setup (skipped with `--backup-only`)

`setup` then fetches, builds and checks everything `./provision.sh` needs. Downloads go into the cache
(`~/.cache/total3`, or `./kit setup --cache DIR`, remembered in `.cache-path`), about **1.7 GB** to
download and **7 GB** on disk. Every file is checked against the sha256 pinned in
`setup/flasher-deps.json` (Google's packages also against Google's own sha1) before it is unpacked:

| Item | Source | Used for |
|---|---|---|
| AOSP 15 GSI `BP1A.250405.005.C1` (arm64, user) | dl.google.com (Android GSI releases) | the system image we install; `system.img` itself is checked too |
| Android NDK r27c | dl.google.com | compiles posrelay and `su` |
| SDK build-tools 37.0.0, platform android-30 | dl.google.com | compiles, signs and checks the POS app |
| SELinux userspace 3.8.1 (libsepol, libselinux, secilc), setools 4.6.0 | github.com/SELinuxProject | the policy check: the same CIL compiler Android's init runs |

Then it builds the SELinux tools (`setup/build_selinux.sh`), creates an adb key if the machine has none
(`~/.android/adbkey`: lab images trust its `.pub`), builds posrelay and the POS app from `sources/`
(`setup/build_sources.sh`; the app is signed with **this machine's own key**, created on first use at
`~/.config/total3/app-signing.keystore`, never in git), and runs `setup/check_flasher.sh`, which must end
with `flasher check OK`. Steps already done are skipped, so re-running `./kit setup` is cheap.

- **microG and Aurora Store are not fetched by setup.** For builds with `--microg` run, once per machine:
  ```sh
  python3 setup/fetch.py --microg      # ~130 MB; add --cache DIR if setup used one
  ```
  It fetches microG Services and Companion and smali/baksmali (github.com), and Aurora Store (f-droid.org), all
  sha256-pinned in `setup/flasher-deps.json`, into `~/.cache/total3/microg/`. The build itself also needs `java`,
  `aapt2` and `apksigner`, which setup already provides. See `MICROG.md`.
- **Updating an existing checkout:** `git pull`, then `./kit setup` (finished steps are skipped).
- `--app-keystore FILE` signs the app with an existing key instead (storepass/keypass `android`, alias
  `debug`), e.g. the key of units you already flashed, so the new app installs over the old one.
- What is **not** downloaded: the OEM's POS daemon and libraries. The image factory takes them from each
  unit's own stock system image, out of that unit's backup, after checking it against the unit's signed
  vbmeta. Nothing proprietary is in the repo or in the cache.
- What setup **cannot** prepare: the per-unit inputs of a build. Every `./provision.sh build` needs that
  unit's complete backup (`./kit backup`) and its `carrier.json` with status `decided` (`./kit carrier`,
  `CARRIER.md`), given as `--carrier ~/clip_units/<unit>/carrier.json`. There is **no default carrier**
  (K37): without it the build stops before the factory runs. `flasher check OK` does not check this; the
  order of the steps for each unit is in `EVERY_UNIT.md`.

## 4. USB access, ModemManager, brltty

```sh
./kit doctor --fix
```

It offers (asking before each sudo command):
- the udev rule `/etc/udev/rules.d/70-clip-provision-mtk.rules`: USB and tty devices with vendor `0e8d`
  get group `uucp` (Arch) / `plugdev` or `dialout` (Debian) and `TAG+="uaccess"`; then
  `udevadm control --reload-rules` and a trigger. Your user must be in that group
  (`sudo usermod -aG uucp $USER` on Arch, `plugdev` on Debian; log out and in). The rule is the same one
  `provision.sh deps` installs, so the two tools share it.
- `systemctl disable --now ModemManager` and `brltty`: both grab the unit's CDC-ACM serial port during
  the few seconds the catch needs, and the catch fails.

Run the kit as your normal user, **never with sudo** (files would become root-owned and the udev setup
is what makes it work without root).

## 5. Where unit data lives, and keeping it safe

`~/clip_units/<unit-id>/` (0700). A backup holds per-unit secrets (nvram/nvdata calibration and radio
identity, proinfo, protect1/2, seccfg, the eMMC contents). Recommendations:
- Put `~/clip_units` on an encrypted volume (LUKS, or an encrypted home). `doctor` warns if it cannot
  tell. Example for a dedicated partition: `sudo cryptsetup luksFormat /dev/sdX1`,
  `sudo cryptsetup open /dev/sdX1 clipunits`, `sudo mkfs.ext4 /dev/mapper/clipunits`, mount it on
  `~/clip_units` (owned by you, `chmod 700`).
- Make the second copy with `./kit copy --to /some/path` (any folder outside `~/clip_units/<unit>/`; it
  verifies every file and records the copy). On an external drive, format it with LUKS too.
- `CLIP_UNITS_ROOT=/somewhere/else ./kit ...` moves the root; use the same value every time.

## 6. Check

`./kit doctor` must end with `doctor OK`. WARN lines are acceptable but read them:
- "only uaccess rules": access works only from a local graphical seat, not over SSH. Run `--fix`.
- "exists but is root-only (0600)": the rule works (udev runs as root); `sudo chmod 644` it so the check
  can read it (the pipeline's `deps` created it like that on the lab box).
- "reference preloader: none": fine on a fresh machine; `identify` dumps the unit's own.

Then run the offline tests once: `tests/run_tests.sh` (about 3 minutes, no device needed).

## 7. Two tools, one data folder

`./kit` and `./provision.sh` share `~/clip_units/` and the runner lock `~/clip_units/.mtk-runner.lock`, so the
two never drive the USB device at the same time. Each unit's own preloader (dumped by `kit identify`) is
used for its sessions; a reference preloader file is optional (`CLIP_PRELOADER=`).
