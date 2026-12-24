# Changing the front panel's boot text ("TOTAL 3")

**Status: tested offline only; not yet tried on a unit** (K45).

The text on the customer-facing panel at power-on is a picture inside the panel driver (`lcm-spi.ko`). When the
driver loads, it first looks for a replacement in the `logo_ext` partition. On stock units that is empty.
`provision/front_logo/front_logo.py` makes the replacement and installs it. It runs with the
`uv` that `./kit setup` puts in `.venv/` (an older checkout: re-run `./kit setup`); the first run downloads Pillow.
Run it from the repo folder.

```sh
T=".venv/bin/uv run --script provision/front_logo/front_logo.py"      # in zsh, run it as: ${=T} make ...
$T make ~/front.bin --text "DANIELA"                        # also writes ~/front.png: look at it
$T make ~/front.bin --text "HELLO\nWORLD" --fg '#ffcc00' --bg '#001b3a' --size 60 --font My.ttf
$T make ~/front.bin --image my_logo.png                     # scaled to fit 378x172
$T make ~/front.bin --stock                                 # back to TOTAL 3

$T install ~/front.bin --serial <adb serial> --backup-dir ~/clip_units/<unit>/front_logo           # checks only
$T install ~/front.bin --serial <adb serial> --backup-dir ~/clip_units/<unit>/front_logo --write   # then reboot
```

`install` needs a **lab image** (root over adb). It checks the partition size, saves the whole partition, writes
only the 130040-byte record and compares the whole partition's sha256 afterwards.

**Before relocking a unit,** install the `--stock` record or use `restore --full`: the default `restore` does not
rewrite `logo_ext`, and nothing may be non-stock at a relock ([HARD_RULES.md](HARD_RULES.md) 3).

## Record

At byte 12582912 (the middle) of `logo_ext`, 24 MiB:

| Offset | Content |
|---|---|
| +0 | little-endian 32-bit `0x92` |
| +4 | little-endian 32-bit 130032; any other length is ignored by the driver |
| +8 | one panel frame, 172×378 RGB565 big-endian ([dev/FRONT_DISPLAY.md](dev/FRONT_DISPLAY.md) §3) |

The first half of the partition belongs to LK (its own replacement for the main screen's logo) and is left alone.

Tests: `.venv/bin/uv run --script provision/front_logo/test_front_logo.py`.
