#!/usr/bin/env bash
# provision.sh: one-command provisioning of a Clip Total 3 (Kozen K1352 / MT6768) POS
# from factory-stock LOCKED firmware to the AOSP 15 GSI with all POS hardware.
#
#   ./provision.sh all --yes              # deps -> identify -> backup -> build -> flash -> verify
#   ./provision.sh <stage> [options]      # deps | identify | backup | build | flash | verify | logo | restore
#   ./provision.sh flash --dry-run        # print every mtk script and command, execute nothing
#   ./provision.sh --help
#
# Lines starting with ">>> HUMAN:" are physical steps for the person at the bench.
# Live status for an orchestrator: ~/clip_units/<unit>/status.json (and ~/clip_units/status.json).
# Docs: README.md (here) and flash/DEPENDENCIES.md.
set -euo pipefail
umask 077                       # unit backups and logs are per-unit data: owner-only
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export PYTHONDONTWRITEBYTECODE=1
exec "${KIT_PYTHON:-python3}" -c 'import sys; sys.path.insert(0, sys.argv[1]); from provlib.cli import main; sys.exit(main(sys.argv[2:]))' \
  "$HERE/flash/lib" "$@"
