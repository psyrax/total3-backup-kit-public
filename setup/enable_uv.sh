#!/usr/bin/env bash
# enable_uv.sh UV: make plain 'uv' work in the user's shell when the machine has none. Run by ./kit setup.
# Links ~/.local/bin/uv to UV (the pinned one in .venv/) and, if that folder is not on the PATH, adds one
# line to the login shell's startup file. An existing uv is never replaced; re-running changes nothing.
set -euo pipefail
UV=${1:?usage: enable_uv.sh /path/to/.venv/bin/uv}
say() { printf '==> uv: %s\n' "$*"; }
[ -x "$UV" ] || { say "WARNING: $UV is missing"; exit 0; }
if found=$(command -v uv 2>/dev/null); then say "ready ($found)"; exit 0; fi

BIN="$HOME/.local/bin"
mkdir -p "$BIN"
if [ ! -e "$BIN/uv" ]; then                          # absent, or a link to a .venv that is gone
  if [ -L "$BIN/uv" ]; then rm "$BIN/uv"; fi
  ln -s "$UV" "$BIN/uv"
  say "linked $BIN/uv -> $UV"
fi
case ":$PATH:" in *":$BIN:"*) say "ready ($BIN/uv)"; exit 0;; esac

LINE='export PATH="$PATH:$HOME/.local/bin"'
case "$(basename "${SHELL:-}")" in
  zsh)  RC="${ZDOTDIR:-$HOME}/.zshrc";;
  bash) RC="$HOME/.bashrc"; if [ "$(uname -s)" = Darwin ]; then RC="$HOME/.bash_profile"; fi;;
  *)    say "add $BIN to your PATH to use plain 'uv'"; exit 0;;
esac
if ! grep -qE '^[^#]*\.local/bin' "$RC" 2>/dev/null; then
  printf '\n%s   # added by total3-backup-kit ./kit setup (uv)\n' "$LINE" >>"$RC"
  say "added $BIN to the PATH in $RC"
fi
say "open a new terminal to use plain 'uv' (or run now: $LINE)"
