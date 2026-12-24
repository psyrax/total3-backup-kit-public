#!/usr/bin/env bash
# setup.sh (run as: ./kit setup [--install-packages] [--yes] [--backup-only] [--cache DIR]
#                                 [--app-keystore FILE] [--rebuild] [--src DIR])
# Once per machine. Backup side (Linux or macOS): system packages (checked; installed only if you ask;
# sudo on Linux, Homebrew on macOS), a Python venv with pinned packages, the pinned + patched mtkclient,
# the repo's git hooks, 'kit doctor'. KIT_BASE_PYTHON=/path/to/python3 chooses the interpreter the venv is
# made from; on macOS use one at a stable path, not Homebrew's (docs/SETUP_MACOS.md).
# Flasher side (Linux only; skipped with --backup-only and always on macOS): the official AOSP 15 GSI,
# Android NDK r27c, SDK build-tools 37.0.0 + platform 30 and the SELinux 3.8.1/setools 4.6.0 sources, all
# downloaded and hash-checked into the cache (default ~/.cache/total3, about 7 GB); the SELinux tools;
# posrelay and the POS app built from sources/ (the app signed with this machine's key, ~/.config/total3/);
# then setup/check_flasher.sh.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
INSTALL=0; YES=0; REBUILD=0; SRC=(); BACKUP_ONLY=0; KEYSTORE=()
while [ $# -gt 0 ]; do
  case "$1" in
    --install-packages) INSTALL=1; shift;;
    --yes) YES=1; shift;;
    --rebuild) REBUILD=1; shift;;
    --src) SRC=(--src "${2:?}"); shift 2;;
    --backup-only) BACKUP_ONLY=1; shift;;
    --cache) mkdir -p "${2:?}"; export TOTAL3_CACHE=$(cd "$2" && pwd); echo "$TOTAL3_CACHE" >"$HERE/.cache-path"; shift 2;;
    --app-keystore) KEYSTORE=(--app-keystore "${2:?}"); shift 2;;
    -h|--help) sed -n '2,12p' "$0"; exit 0;;
    *) echo "setup: unknown argument $1" >&2; exit 2;;
  esac
done
say() { printf '==> %s\n' "$*"; }
die() { printf 'setup: %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------- 1. system packages
. "$HERE/setup/host_env.sh"
BASEPY="${KIT_BASE_PYTHON:-python3}"
OS=$(uname -s)
ID=unknown; ID_LIKE=""; SUDO_WORD="with sudo"; NOTE=""; FPKGS=""
TOOLS="git lsusb adb dump.erofs debugfs lz4"
if [ "$OS" = Darwin ]; then
  ID=macos; PRETTY_NAME="macOS $(sw_vers -productVersion 2>/dev/null) ($(uname -m))"; SUDO_WORD="with Homebrew (no sudo)"
  TOOLS="git adb dump.erofs debugfs lz4"                 # no lsusb on macOS: 'ioreg -p IOUSB' shows the USB modes
  PM="brew install"; PKGS="libusb android-platform-tools erofs-utils e2fsprogs lz4"
  command -v brew >/dev/null 2>&1 || PM=""
  if [ "$BACKUP_ONLY" = 0 ]; then
    say "macOS: the flasher (provision.sh, the image factory) is Linux x86_64 only; installing the backup side (--backup-only)"
    BACKUP_ONLY=1
  fi
else
  [ -r /etc/os-release ] && . /etc/os-release
  case " $ID $ID_LIKE " in
    *" arch "*)   PM="sudo pacman -S --needed"
                  PKGS="git python libusb usbutils android-tools erofs-utils e2fsprogs lz4"
                  FPKGS="libxml2 unzip util-linux file gcc make flex pkgconf pcre2 jdk-openjdk";;
    *" debian "*|*" ubuntu "*)
                  PM="sudo apt-get install -y"
                  PKGS="git python3 python3-venv libusb-1.0-0 usbutils adb erofs-utils e2fsprogs lz4"
                  FPKGS="libxml2-utils unzip util-linux bsdextrautils file gcc make flex pkg-config libpcre2-dev default-jdk-headless python3-dev android-sdk-libsparse-utils"
                  NOTE="Debian/Ubuntu do not package lpmake/lpdump/lpunpack/avbtool: build them from https://github.com/nmeum/android-tools (untested here)";;
    *" fedora "*|*" rhel "*)
                  PM="sudo dnf install -y"
                  PKGS="git python3 libusb1 usbutils android-tools erofs-utils e2fsprogs lz4"
                  FPKGS="libxml2 unzip util-linux file gcc make flex pkgconf-pkg-config pcre2-devel java-21-openjdk-devel python3-devel";;
    *)            PM=""; PKGS="git python3 (with venv) libusb-1.0 usbutils adb erofs-utils e2fsprogs lz4"
                  FPKGS="android-tools (lpmake lpdump lpunpack img2simg simg2img avbtool) xmllint unzip file gcc make flex pkg-config pcre2-headers a-JDK python3-headers";;
  esac
fi
[ "$BACKUP_ONLY" = 1 ] || PKGS="$PKGS $FPKGS"
say "system: ${PRETTY_NAME:-$ID}"
missing=()
for t in $TOOLS; do command -v "$t" >/dev/null 2>&1 || missing+=("$t"); done
if [ "$BACKUP_ONLY" = 0 ]; then
  for t in lpmake lpunpack img2simg avbtool xmllint unzip file gcc make flex javac keytool; do
    command -v "$t" >/dev/null 2>&1 || missing+=("$t"); done
  printf '#include <pcre2.h>\n' | gcc -DPCRE2_CODE_UNIT_WIDTH=8 -E - >/dev/null 2>&1 || missing+=("pcre2-headers")
fi
command -v "$BASEPY" >/dev/null 2>&1 || missing+=("python3")
"$BASEPY" -c 'import venv, ensurepip' 2>/dev/null || missing+=("python3-venv")
if [ "$OS" = Darwin ]; then
  [ -n "${KIT_BREW_PREFIX:-}" ] && [ -e "$KIT_BREW_PREFIX/lib/libusb-1.0.dylib" ] || missing+=("libusb-1.0")
else
  ldconfig -p 2>/dev/null | grep -q 'libusb-1.0.so' || [ -e /usr/lib/libusb-1.0.so.0 ] || missing+=("libusb-1.0")
fi
if [ ${#missing[@]} -gt 0 ]; then
  say "missing: ${missing[*]}"
  if [ -z "$PM" ]; then
    if [ "$OS" = Darwin ]; then
      die "Homebrew not found: install it (https://brew.sh), then: brew install $PKGS"
    fi
    die "unknown distribution: install the equivalents of: $PKGS"
  fi
  echo "    install with: $PM $PKGS"
  [ -z "$NOTE" ] || echo "    note: $NOTE"
  if [ "$INSTALL" = 1 ]; then
    if [ "$YES" = 1 ] || { read -r -p "    run it now $SUDO_WORD? [y/N] " a && [ "$a" = y ]; }; then
      if [ "$ID" = debian ] || [ "$ID" = ubuntu ]; then sudo apt-get update; fi
      $PM $PKGS
    fi
  else
    echo "    (or re-run: ./kit setup --install-packages)"
  fi
fi
command -v "$BASEPY" >/dev/null || die "python3 is required (or set KIT_BASE_PYTHON=/path/to/python3)"
"$BASEPY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || die "Python >= 3.9 is required"
command -v git >/dev/null || die "git is required (to fetch the pinned mtkclient)"
if [ "$OS" = Darwin ]; then
  case "$("$BASEPY" -c 'import os, sys; print(os.path.realpath(sys.executable))')" in
    */Cellar/*) echo "    WARNING: $BASEPY is Homebrew's Python: its path changes with every 'brew upgrade' and the venv"
                echo "    breaks with it. Prefer KIT_BASE_PYTHON=<conda or python.org python> (docs/SETUP_MACOS.md).";;
  esac
fi

# ------------------------------------------------------------------------------------ 2. venv
if [ ! -x "$HERE/.venv/bin/python3" ]; then
  say "creating the venv $HERE/.venv"
  "$BASEPY" -m venv "$HERE/.venv" || die "$BASEPY -m venv failed (Debian/Ubuntu: apt install python3-venv)"
fi
say "installing pinned Python packages (setup/requirements.txt)"
"$HERE/.venv/bin/python3" -m pip install --disable-pip-version-check -q -r "$HERE/setup/requirements.txt"
bash "$HERE/setup/enable_uv.sh" "$HERE/.venv/bin/uv" || echo "    WARNING: could not enable plain 'uv'; use $HERE/.venv/bin/uv"

# ----------------------------------------------------------------------------- 3. mtkclient
if [ "$REBUILD" = 0 ] && "$HERE/.venv/bin/python3" "$HERE/mtkclient/build_mtkclient.py" --verify-only >/dev/null 2>&1; then
  say "patched mtkclient already built and verified ($HERE/build/mtkclient-kit)"
else
  say "building the patched mtkclient from the pinned upstream commit (mtkclient/PIN.json)"
  "$HERE/.venv/bin/python3" "$HERE/mtkclient/build_mtkclient.py" ${SRC[@]+"${SRC[@]}"}    # (bash 3.2 on macOS: an empty array is "unbound")
fi

# ----------------------------------------------------------------------------- 4. git hooks
if git -C "$HERE" rev-parse --git-dir >/dev/null 2>&1; then
  git -C "$HERE" config core.hooksPath hooks
  say "git hooks enabled (hooks/pre-commit blocks per-unit data, secrets and binaries)"
fi

# ----------------------------------------------------------------------------- 5. flasher
if [ "$BACKUP_ONLY" = 0 ]; then
  [ -n "${TOTAL3_CACHE:-}" ] || { [ -f "$HERE/.cache-path" ] && export TOTAL3_CACHE=$(cat "$HERE/.cache-path"); } || true
  # shellcheck disable=SC1091
  . "$HERE/setup/env.sh"
  say "flasher: downloads into $TOTAL3_CACHE (GSI, NDK, SDK, SELinux sources; hash-checked)"
  python3 "$HERE/setup/fetch.py" --cache "$TOTAL3_CACHE" || die "fetch failed (re-run ./kit setup to resume)"
  say "flasher: SELinux tools"
  bash "$HERE/setup/build_selinux.sh" || die "SELinux tools failed (log: $TOTAL3_CACHE/selinux-build.log)"
  if [ ! -f "$HOME/.android/adbkey.pub" ] && command -v adb >/dev/null; then
    say "flasher: creating this machine's adb key (~/.android/adbkey; lab images trust its .pub)"
    mkdir -p "$HOME/.android" && adb keygen "$HOME/.android/adbkey" >/dev/null
  fi
  say "flasher: posrelay and the POS app from sources/"
  bash "$HERE/setup/build_sources.sh" "${KEYSTORE[@]}" || die "building sources/ failed"
  bash "$HERE/setup/check_flasher.sh" || die "the flasher check failed (see above)"
fi

# ----------------------------------------------------------------------------- 6. doctor
say "kit doctor"
"$HERE/kit" doctor || {
  echo
  echo "Some checks failed. On Linux most are fixed by: ./kit doctor --fix   (asks before each sudo command)"
  exit 1
}
