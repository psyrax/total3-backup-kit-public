#!/usr/bin/env bash
# build_artifacts.sh - Clip Total 3 (Kozen K1352 / MT6768) image factory: builds every flashable
# artifact for ONE unit, offline and reproducibly. Never touches a device.
#
# Usage:
#   build_artifacts.sh --unit-backup DIR --profile clean|lab --out DIR   (--backup DIR is an alias;
#                      --unit-dir DIR is accepted for the flasher, see provision/flash/FACTORY_INTERFACE.md)
#                      --carrier CARRIER.JSON [--lab-adbkey PUBKEYFILE]... [--slot a|b]
#                      [--gsi-img FILE | --gsi-zip FILE] [--posrelay-dir DIR] [--app APK]
#                      [--init-boot FILE] [--allow-cross-build-init-boot] [--keep-work]
#                      [--logo PNG|stock [--logo-bg #RRGGBB]] [--microg]
#
#   --unit-backup  backup directory of the unit (format: ../BACKUP_FORMAT.md); read-only
#   --profile      clean = production floor; lab = clean + debug overlay (adb root, /system/xbin/su,
#                  pre-authorised adb key, adb enabled). Lab images give root to anyone with adb.
#   --out          output directory; per-unit data, keep it under provision/out/ (never commit)
#   --lab-adbkey   adb PUBLIC key file(s) to pre-authorise (lab only; default ~/.android/adbkey.pub)
#   --slot         force the target slot (default: auto-detected, see extract_unit_parts.sh)
#   --pos-app PKG:CERTFILE  (clean only; a lab image admits every app) one more app allowed to use the readers through posrelay (repeatable). PKG is
#                  its package name; CERTFILE holds its signing certificate as hex DER (what
#                  'apksigner verify --print-certs-pem' prints, converted; docs/POS_APPS.md). The app is NOT
#                  put in the image (install it with adb): only its identity is. Per app: PKG in
#                  /system/etc/posrelay.allow, a <signer> with a seinfo of its own (posclient2, ...; apps
#                  signed with the same key share one) in plat_mac_permissions.xml and a plat_seapp_contexts
#                  line into pos_client_app.
#                  Omitted: the image is the same as before this option existed.
#   --corner-padding DP  keep status-bar content clear of the panel's rounded corners: a static resource
#                  overlay, /system/product/overlay/ClipCorners/ClipCorners.apk, sets the framework's
#                  rounded_corner_content_padding to DP dp (1..96; 27 was chosen by eye on a unit at density 238).
#                  Built here with aapt2 against the GSI's own framework-res.apk and signed with the app key.
#                  Omitted: no overlay, the padding stays 0.
#   --carrier FILE REQUIRED. The unit's carrier.json ('./kit carrier', format clip-carrier/1, status decided):
#                  its APN entry, the stock entries it replaces and its data-roaming default go into the image
#                  (docs/CARRIER.md section 5). There is no default carrier (K37): without it the build stops.
#   --gsi-img/--gsi-zip  GSI source (default: the official AOSP 15 user GSI BP1A.250405.005.C1,
#                  $TOTAL3_CACHE/gsi/system.img, fetched and hash-checked by setup). Both profiles use the same GSI.
#   --posrelay-dir posrelay directory (default sources/posrelay, built by setup into out/); its README.md
#                  install manifest: out/posrelay, etc/posrelay.rc, etc/posrelay.allow,
#                  sepolicy/202404.compat.cil (= mtk_gsi_compat + pos_floor + posrelay),
#                  sepolicy/file_contexts, sepolicy/seapp_contexts
#   --app          app APK preinstalled as /system/app/PosTest/PosTest.apk (default sources/app/out/app.apk,
#                  built and signed by setup with this machine's own key)
#   The OEM POS daemon and its libraries come from the unit's own stock system image (extract_unit_parts.sh).
#   --logo         LK power-on logo (docs/STATUS.md §3.27): PNG = logo_a.img + logo_b.img, each the unit's own
#                  logo_<s> with the boot-logo entries (0 and its copy 38) replaced by the PNG (at most
#                  720x1600, smaller is centred; no scaling); 'stock' = the unit's own logos (back to stock).
#                  Omitted: no logo artifacts, and the flasher leaves logo_a/logo_b alone.
#   --logo-bg      background around/under the PNG: #RRGGBB, or auto (default: the PNG's top-left pixel
#                  if it is opaque, else black)
#   --ui-workarounds  ALSO install the superseded SurfaceFlinger-crash stopgaps (OFF by default since the
#                  RenderEngine fix): /system/product/overlay/config/config.xml (3-button nav, immutable) and
#                  /system/etc/init/clip_ui_workarounds.rc + /system/etc/clip_ui_workarounds.sh
#                  (window/transition/animator scales -> 0 after every boot)
#   --microg       ALSO install microG Services + Companion (priv-app) and Aurora Store, and patch services.jar so
#                  that only microG's own signed apps may show Google's signature (docs/MICROG.md). OFF by
#                  default; needs 'python3 setup/fetch.py --microg'. Adds ~140 MB to system.
# Always installed (both profiles): the RenderEngine fix, debug.renderengine.backend=skiaglthreaded in
#   /system/product/etc/build.prop (overrides the vendor's skiagl) + /system/etc/init/clip_renderengine.rc
#
# Outputs: DIR/artifacts/ (flashable files + artifacts.manifest + artifacts.json + SHA256SUMS; the
#          flashable files, SHA256SUMS, artifacts.json and artifacts.manifest are also hard-linked
#          into DIR itself, as provision/flash/FACTORY_INTERFACE.md expects), DIR/build.log,
#          DIR/unit/ (extract_unit_parts.sh), DIR/system/ (system build), DIR/policy/ (SELinux
#          verification), DIR/super/ (super layout + validation).
set -euo pipefail
umask 027
export LC_ALL=C TZ=UTC
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)                       # the repo root (provision/factory -> ../..)
CACHE=${TOTAL3_CACHE:-$HOME/.cache/total3}            # downloads and built tools (setup/fetch.py)
PY="python3 -I $HERE/lib/factory.py"
BK=""; PROFILE=""; OUT=""; SLOT=auto; GSI_IMG=""; GSI_ZIP=""; KEEP=0
POSRELAY=${TOTAL3_POSRELAY:-$REPO/sources/posrelay}; APP=${TOTAL3_APP:-$REPO/sources/app/out/app.apk}; IB_ARGS=(); ADBKEYS=(); UIWA=0; UNIT_DIR=""; MICROG=0
LOGO=""; LOGO_BG=auto; CARRIER=""; POS_APPS=(); CORNER_PAD=""
DEFAULT_GSI=${TOTAL3_GSI_IMG:-$CACHE/gsi/system.img}   # the official AOSP 15 GSI, fetched by setup
KNOWN_GSI_SHA=27321f9655530f014c884a690f49a53e6f3beeda71f4f27cbc141b17a8e86954
SEPOL=$REPO/sources/sepol
APP_CERT_SHA256_REVIEWED=a1686241268c9ffb1994178f30093590c3343526f751aa8c7bc23b06b87ea7a6   # CN=FDPoC (app v2)
LP_PARTS=(odm_dlkm product system system_dlkm system_ext vendor vendor_dlkm)   # factory (alphabetical) order
die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[factory $(date -u +%H:%M:%S)] $*"; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ $# -gt 0 ]; do case "$1" in
  --unit-backup|--backup) BK=${2:?}; shift 2;; --unit-dir) UNIT_DIR=${2:?}; shift 2;; --profile) PROFILE=${2:?}; shift 2;; --out) OUT=${2:?}; shift 2;;
  --lab-adbkey) ADBKEYS+=("${2:?}"); shift 2;; --slot) SLOT=${2:?}; shift 2;;
  --gsi-img) GSI_IMG=${2:?}; shift 2;; --gsi-zip) GSI_ZIP=${2:?}; shift 2;;
  --posrelay-dir) POSRELAY=${2:?}; shift 2;; --app) APP=${2:?}; shift 2;;
  --init-boot) IB_ARGS+=(--init-boot "${2:?}"); shift 2;;
  --allow-cross-build-init-boot) IB_ARGS+=(--allow-cross-build-init-boot); shift;;
  --ui-workarounds) UIWA=1; shift;;
  --microg) MICROG=1; shift;;
  --carrier) CARRIER=${2:?}; shift 2;;
  --pos-app) POS_APPS+=("${2:?}"); shift 2;;
  --corner-padding) CORNER_PAD=${2:?}; shift 2;;
  --logo) LOGO=${2:?}; shift 2;; --logo-bg) LOGO_BG=${2:?}; shift 2;;
  --keep-work) KEEP=1; shift;; -h|--help) usage 0;; *) echo "unknown argument: $1" >&2; usage 2;; esac; done
[ -n "$BK" ] && [ -n "$PROFILE" ] && [ -n "$OUT" ] || usage 2
case "$PROFILE" in clean|lab) ;; *) die "--profile must be clean or lab";; esac
case "$SLOT" in auto|a|b) ;; *) die "--slot must be a or b";; esac
[ -z "$GSI_IMG" ] || [ -z "$GSI_ZIP" ] || die "give --gsi-img or --gsi-zip, not both"
[ "$PROFILE" = lab ] || [ ${#ADBKEYS[@]} -eq 0 ] || die "--lab-adbkey is only valid with --profile lab"
[ "$PROFILE" = clean ] || [ ${#POS_APPS[@]} -eq 0 ] || die "--pos-app is only for --profile clean: a lab image already lets every app use the hardware (K44)"
# The APN entry of the image: the one in --carrier FILE. No default carrier (K37).
[ -n "$CARRIER" ] || die "--carrier CARRIER.JSON is required: the unit's carrier.json from './kit carrier' (no default carrier)"
[ -f "$CARRIER" ] || die "--carrier: no such file: $CARRIER (run ./kit carrier first)"
APN_ARGS=()
while IFS= read -r line; do APN_ARGS+=("$line"); done < <(python3 -I - "$CARRIER" args <<'PY'
import json, re, sys
d = json.load(open(sys.argv[1]))
def bad(why):
    sys.exit("ERROR: --carrier %s: %s" % (sys.argv[1], why))
if d.get("format") != "clip-carrier/1": bad("format is not clip-carrier/1")
if d.get("status") != "decided" or not d.get("apn"): bad("the carrier is not decided (%s): run ./kit carrier" % d.get("how"))
a = d["apn"]
for k in ("mcc", "mnc", "apn"):
    if not a.get(k): bad("the apn entry has no %s" % k)
for k, v in a.items():
    if not re.fullmatch(r"[a-z_]+", k) or not isinstance(v, str) or re.search(r'["<>\n\r]', v):
        bad("unsupported apn attribute %r" % k)
ids = [str(x) for x in d.get("drop_carrier_id", [])]; nums = [str(x) for x in d.get("drop_numeric", [])]
if not all(re.fullmatch(r"\d+", x) for x in ids) or not all(re.fullmatch(r"\d{5,6}", x) for x in nums):
    bad("drop_carrier_id/drop_numeric must be digits")
if sys.argv[2] == "expect":
    print(json.dumps({"apn": a["apn"], "carrier_id": a.get("carrier_id"), "drop_carrier_id": ids,
                      "drop_numeric": sorted(set(nums + [a["mcc"] + a["mnc"]])), "data_roaming": bool(d.get("data_roaming"))}))
    sys.exit(0)
order = ("carrier_id", "carrier", "mcc", "mnc", "apn", "type", "protocol", "roaming_protocol")   # as kit carrier prints
out = ["--apn", " ".join('%s="%s"' % (k, a[k].replace("&", "&amp;")) for k in order if a.get(k))]   # --apn takes XML attribute syntax
for x in ids: out += ["--apn-drop-carrier-id", x]
for x in nums: out += ["--apn-drop-numeric", x]
if d.get("data_roaming"): out += ["--set-prop", "/system/product/etc/build.prop:ro.com.android.dataroaming=true"]
print("\n".join(out))
PY
)
[ ${#APN_ARGS[@]} -ge 2 ] || die "--carrier: could not read $CARRIER"
APN_EXPECT=$(python3 -I - "$CARRIER" expect <<'PY'
import json, sys
d = json.load(open(sys.argv[1])); a = d["apn"]
print(json.dumps({"apn": a["apn"], "carrier_id": a.get("carrier_id"), "drop_carrier_id": [str(x) for x in d.get("drop_carrier_id", [])],
                  "drop_numeric": sorted(set([str(x) for x in d.get("drop_numeric", [])] + [a["mcc"] + a["mnc"]])),
                  "data_roaming": bool(d.get("data_roaming"))}))
PY
)
echo "NOTE: carrier from $CARRIER: $APN_EXPECT"
[ -n "$LOGO" ] || [ "$LOGO_BG" = auto ] || die "--logo-bg needs --logo"
if [ -n "$LOGO" ] && [ "$LOGO" != stock ]; then
  [ -f "$LOGO" ] || die "--logo $LOGO not found"; LOGO=$(cd "$(dirname "$LOGO")" && pwd)/$(basename "$LOGO")
fi
if [ "$PROFILE" = lab ] && [ ${#ADBKEYS[@]} -eq 0 ]; then
  [ -f "$HOME/.android/adbkey.pub" ] || die "lab profile needs --lab-adbkey (no ~/.android/adbkey.pub)"
  ADBKEYS=("$HOME/.android/adbkey.pub")
fi
for t in lpmake lpdump lpunpack img2simg simg2img debugfs e2fsck avbtool python3 xmllint unzip flock sha256sum aapt; do
  command -v $t >/dev/null || die "missing tool: $t (see DEPENDENCIES.md)"; done
mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd); BK=$(cd "$BK" && pwd)
case "$OUT/" in "$BK/"*) die "--out must not be inside the unit backup";; esac
exec 9>"$OUT/.build.lock"; flock -n 9 || die "another build is running in $OUT"
exec > >(tee "$OUT/build.log") 2>&1
log "build_artifacts.sh profile=$PROFILE unit=$BK out=$OUT slot=$SLOT"
WORK=$OUT/work; rm -rf "$WORK"; mkdir -p "$WORK/stage"
[ "$KEEP" = 1 ] || trap 'rm -rf "$WORK"' EXIT
ART=$OUT/artifacts; rm -rf "$ART"; mkdir -p "$ART"
INPUTS=$OUT/inputs.tsv; : >"$INPUTS"
rec() { printf '%s\t%s\t%s\n' "$1" "$(sha256sum "$2" | cut -d' ' -f1)" "$2" >>"$INPUTS"; }  # role file
expect() { # expect ROLE FILE SHA: record, and warn when an input differs from the reviewed one
  rec "$1" "$2"; local got; got=$(sha256sum "$2" | cut -d' ' -f1)
  [ "$got" = "$3" ] || log "NOTE: $1 sha256 $got differs from the reviewed $3 ($2)"
}

# ---------------------------------------------------------------- 1. GSI source
if [ -n "$GSI_ZIP" ]; then
  [ -f "$GSI_ZIP" ] || die "--gsi-zip $GSI_ZIP not found"
  rec gsi_zip "$GSI_ZIP"
  member=$(unzip -Z1 "$GSI_ZIP" | grep -E '(^|/)system\.img$' | head -1)
  [ -n "$member" ] || die "$GSI_ZIP has no system.img"
  mkdir -p "$WORK/gsi"; unzip -p "$GSI_ZIP" "$member" >"$WORK/gsi/system.img"
  GSI=$WORK/gsi/system.img
else
  GSI=${GSI_IMG:-$DEFAULT_GSI}; [ -f "$GSI" ] || die "GSI image $GSI not found"
fi
expect gsi_system_img "$GSI" "$KNOWN_GSI_SHA"
debugfs -R 'cat /system/build.prop' "$GSI" >"$WORK/gsi.build.prop" 2>/dev/null || die "cannot read /system/build.prop from $GSI (not an ext4 GSI?)"
gp() { grep -E "^$1=" "$WORK/gsi.build.prop" | tail -1 | cut -d= -f2-; }
GSI_FP=$(gp ro.system.build.fingerprint); GSI_TYPE=$(gp ro.build.type); GSI_ID=$(gp ro.build.id)
GSI_SPL=$(gp ro.build.version.security_patch); GSI_DEBUGGABLE=$(gp ro.debuggable)
log "GSI: $GSI_FP type=$GSI_TYPE id=$GSI_ID spl=$GSI_SPL ro.debuggable=$GSI_DEBUGGABLE"
[ -n "$GSI_FP" ] && [ -n "$GSI_TYPE" ] || die "GSI build.prop lacks fingerprint/type"
[ "$(gp ro.build.version.release)" = 15 ] || die "GSI is not Android 15 ($(gp ro.build.version.release))"
debugfs -R 'stat /system/etc/selinux/mapping/202404.cil' "$GSI" 2>/dev/null | grep -q 'Type: regular' \
  || die "GSI lacks /system/etc/selinux/mapping/202404.cil (vendor API 202404 needs it)"

# ---------------------------------------------------------------- 2. unit parts
log "extracting unit parts"
"$HERE/extract_unit_parts.sh" --unit-backup "$BK" --out "$OUT/unit" --slot "$SLOT" "${IB_ARGS[@]+"${IB_ARGS[@]}"}" | sed 's/^/  /'
# shellcheck disable=SC1091
. "$OUT/unit/parts.env"
log "slot _$SLOT ($SLOT_REASON); init_boot: $INIT_BOOT_NOTE"

# ---------------------------------------------------------------- 3. inputs + staging
S=$WORK/stage
for f in "$POSRELAY/out/posrelay" "$POSRELAY/etc/posrelay.rc" "$POSRELAY/etc/posrelay.allow" \
         "$POSRELAY/sepolicy/202404.compat.cil" "$POSRELAY/sepolicy/file_contexts" "$POSRELAY/sepolicy/seapp_contexts"; do
  [ -f "$f" ] || die "posrelay input missing: $f (the posrelay workstream must provide its README install manifest files)"
done
expect posrelay_bin "$POSRELAY/out/posrelay" 8cd54bdc85a60ab90da95e4c91ad4baca985772b747cc08665ce6a91e8d1b633
expect posrelay_rc "$POSRELAY/etc/posrelay.rc" f25748fcd4965e07e64502af9fa5ad4cddfe43248dce7d489dacfe58454c1ec5
expect posrelay_allow "$POSRELAY/etc/posrelay.allow" c064c07dfee609cdef79319983b59429356eb1e7c5cc76b83b26b36f5105965f
expect posrelay_compat_cil "$POSRELAY/sepolicy/202404.compat.cil" e6aaea2a3738e376171923f40e9ac454da4827e83baabd5a880e3f923554eb4a
rec posrelay_file_contexts "$POSRELAY/sepolicy/file_contexts"; rec posrelay_seapp_contexts "$POSRELAY/sepolicy/seapp_contexts"
expect app_apk "$APP" 09a407e0b1246fa7e6908b8f20695e6369426f5a5335f698d432a04124aea999
[ -n "${OEM_POS_DIR:-}" ] || die "extract_unit_parts.sh did not provide OEM_POS_DIR (the OEM POS files from the stock system)"
for f in "$OEM_POS_DIR/bin/xc-posild" "$OEM_POS_DIR/lib/lib-xc-libposil.so" "$OEM_POS_DIR/lib/lib-xc-posil.so" \
         "$SEPOL/compat_file_contexts" "$SEPOL/compat_service_contexts" "$SEPOL/mtk_gsi_compat.cil"; do
  [ -f "$f" ] || die "missing input $f"; rec "$(basename "$f")" "$f"; done
for f in sepolicy/seapp_contexts xc-posild.rc clip_frontdisplay.rc default-permissions-com.clip.postest.xml clip_renderengine.rc overlay-config-navbar.xml clip_ui_workarounds.rc clip_ui_workarounds.sh sepolicy/factory_pos_extras.cil lab_adb.rc sepolicy/lab_debug.cil; do
  rec "factory/config/$f" "$HERE/config/$f"; done
rec build_gsi_system.sh "$HERE/lib/build_gsi_system.sh"
[ -z "$LOGO" ] || [ "$LOGO" = stock ] || rec logo_png "$LOGO"

# the mtk_gsi_compat.cil embedded in posrelay's compat file must be the reviewed one
emb=$(sed -n 's/^;;   mtk_gsi_compat.cil sha256=\([0-9a-f]*\).*/\1/p' "$POSRELAY/sepolicy/202404.compat.cil")
[ "$emb" = "$(sha256sum "$SEPOL/mtk_gsi_compat.cil" | cut -d' ' -f1)" ] \
  || log "NOTE: posrelay compat header names mtk_gsi_compat.cil sha $emb, sepol/ has $(sha256sum "$SEPOL/mtk_gsi_compat.cil" | cut -c1-16)…"
grep -qx 'com.clip.postest' "$POSRELAY/etc/posrelay.allow" || die "posrelay.allow does not list com.clip.postest"
file "$OEM_POS_DIR/bin/xc-posild" "$OEM_POS_DIR/lib/"*.so | grep -c 'ELF 32-bit LSB.*ARM' | grep -qx 3 || die "posild prebuilts are not the 32-bit ARM ELF files"
file "$POSRELAY/out/posrelay" | grep -q 'ELF 64-bit LSB.*ARM aarch64' || die "posrelay is not an aarch64 ELF"
aapt dump badging "$APP" 2>/dev/null | grep -q "^package: name='com.clip.postest'" || die "$APP is not com.clip.postest"

# ---- app signing certificate -> seinfo "posclient" (plat_mac_permissions.xml <signer>)
# libselinux requires a specific seinfo for any seapp name= rule; the seinfo comes from a <signer>
# whose signature is the hex DER of the APK's signing certificate. Derived from the APK installed.
apksigner verify --print-certs-pem "$APP" >"$WORK/apk_certs.txt" 2>"$WORK/apksigner.err" \
  || die "apksigner verify failed for $APP: $(grep -v WARNING "$WORK/apksigner.err" | tail -2)"
python3 -I - "$WORK/apk_certs.txt" "$WORK/apk_cert.hex" <<'PY' || die "cannot derive the APK signing certificate"
import base64, hashlib, re, sys
t = open(sys.argv[1]).read()
ders = []
for b in re.findall(r'-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----', t, re.S):
    d = base64.b64decode(''.join(b.split()))
    if d not in ders: ders.append(d)
digests = set(re.findall(r'certificate SHA-256 digest: ([0-9a-f]{64})', t))
if len(ders) != 1: sys.exit('expected exactly one signing certificate, got %d' % len(ders))
if digests != {hashlib.sha256(ders[0]).hexdigest()}: sys.exit('PEM does not match apksigner digest %s' % digests)
open(sys.argv[2], 'w').write(ders[0].hex() + '\n')
print('apk signing cert: %s (DER %d bytes, sha256 %s)' % (re.findall(r'certificate DN: (.*)', t)[0], len(ders[0]), hashlib.sha256(ders[0]).hexdigest()))
PY
APP_CERT_SHA=$(python3 -I -c 'import hashlib,sys;print(hashlib.sha256(bytes.fromhex(open(sys.argv[1]).read().strip())).hexdigest())' "$WORK/apk_cert.hex")
[ "$APP_CERT_SHA" = "$APP_CERT_SHA256_REVIEWED" ] || log "NOTE: app cert sha256 $APP_CERT_SHA differs from the reviewed $APP_CERT_SHA256_REVIEWED (app re-signed?)"
printf 'app_signing_cert_der\t%s\t%s\n' "$APP_CERT_SHA" "$APP" >>"$INPUTS"

# compat cil: posrelay's single file + factory extras (+ lab debug rules)
{
  cat "$POSRELAY/sepolicy/202404.compat.cil"
  echo; echo ";; ======== factory_pos_extras.cil sha256=$(sha256sum "$HERE/config/sepolicy/factory_pos_extras.cil" | cut -d' ' -f1) (provision/factory, both profiles)"
  cat "$HERE/config/sepolicy/factory_pos_extras.cil"
  if [ "$PROFILE" = lab ]; then
    echo; echo ";; ======== lab_debug.cil sha256=$(sha256sum "$HERE/config/sepolicy/lab_debug.cil" | cut -d' ' -f1) (provision/factory, LAB PROFILE ONLY)"
    cat "$HERE/config/sepolicy/lab_debug.cil"
  fi
} >"$S/202404.compat.cil"
cp "$HERE/config/xc-posild.rc" "$S/xc-posild.rc"
cp "$HERE/config/default-permissions-com.clip.postest.xml" "$S/default-permissions-com.clip.postest.xml"
cp "$HERE/config/sepolicy/seapp_contexts" "$S/seapp_contexts"
debugfs -R 'cat /system/etc/selinux/plat_mac_permissions.xml' "$GSI" >"$WORK/plat_mac_permissions.orig.xml" 2>/dev/null
[ -s "$WORK/plat_mac_permissions.orig.xml" ] || die "GSI lacks /system/etc/selinux/plat_mac_permissions.xml"
python3 -I - "$WORK/plat_mac_permissions.orig.xml" "$WORK/apk_cert.hex" "$S/plat_mac_permissions.xml" <<'PY' || die "mac_permissions patch failed"
import sys, xml.etree.ElementTree as ET
orig, cert = open(sys.argv[1], encoding='iso-8859-1').read(), open(sys.argv[2]).read().strip().lower()
root = ET.fromstring(orig.encode('iso-8859-1'))
for sg in root.findall('signer'):
    if sg.get('signature', '').lower() == cert:
        sys.exit('the app certificate is already a signer in plat_mac_permissions.xml (platform-signed?)')
if [x for x in root.iter('seinfo') if x.get('value') == 'posclient']:
    sys.exit('seinfo posclient already defined')
end = orig.rfind('</policy>')
if end < 0: sys.exit('no </policy>')
new = orig[:end] + '<signer signature="%s"><seinfo value="posclient" /></signer>' % cert + orig[end:]
r2 = ET.fromstring(new.encode('iso-8859-1'))
hits = [sg for sg in r2.findall('signer') if sg.get('signature', '').lower() == cert]
if len(hits) != 1 or [x.get('value') for x in hits[0].findall('seinfo')] != ['posclient']:
    sys.exit('inserted signer does not round-trip')
open(sys.argv[3], 'w', encoding='iso-8859-1').write(new)
print('plat_mac_permissions.xml: %d -> %d signers (+ posclient)' % (len(root.findall('signer')), len(r2.findall('signer'))))
PY
xmllint --noout "$S/plat_mac_permissions.xml" || die "patched plat_mac_permissions.xml is not well-formed"
# ---- extra POS apps (--pos-app PKG:CERTFILE): allow list, <signer> + seinfo, seapp line. No APK is installed.
cp "$POSRELAY/etc/posrelay.allow" "$S/posrelay.allow"; cp "$POSRELAY/etc/posrelay.rc" "$S/posrelay.rc"
if [ "$PROFILE" = lab ]; then   # ---- lab: every installed app may use the hardware, PED commands included (K44)
  [ "$(sha256sum "$POSRELAY/out/posrelay" | cut -d' ' -f1)" != c877568c3befd29db511812ab1040444d222ac371d1d622967bd9adbe7c8a086 ] \
    || die "$POSRELAY/out/posrelay is the build from before K44 and ignores '*': run setup/build_sources.sh --force"
  printf '# lab profile: every installed app\n*\n' >>"$S/posrelay.allow"
  sed -i 's|^service posrelay /system/bin/posrelay$|& -P|' "$S/posrelay.rc"
  grep -qx 'service posrelay /system/bin/posrelay -P' "$S/posrelay.rc" || die "could not add -P to the lab posrelay.rc"
  log "NOTE: lab: every installed app may use the readers, printer, front display and PED commands"
fi
if [ ${#POS_APPS[@]} -gt 0 ]; then
  python3 -I - "$S/plat_mac_permissions.xml" "$S/seapp_contexts" "$S/posrelay.allow" "$S/pos_apps.tsv" "${POS_APPS[@]}" <<'PY' || die "--pos-app failed"
import hashlib, re, sys
import xml.etree.ElementTree as ET
mac, seapp, allow, report = sys.argv[1:5]
def bad(why): sys.exit('ERROR: --pos-app: ' + why)
xml = open(mac, encoding='iso-8859-1').read()
root = ET.fromstring(xml.encode('iso-8859-1'))
known = {sg.get('signature', '').lower() for sg in root.findall('signer')}
seinfos = {x.get('value') for x in root.iter('seinfo')}
listed = {l.strip() for l in open(allow) if l.strip() and not l.lstrip().startswith('#')}
rows, signers, lines, pkgs, mine = [], '', '', '', {}
for n, spec in enumerate(sys.argv[5:], 2):
    pkg, sep, path = spec.partition(':')
    if not sep or not path: bad('%r is not PKG:CERTFILE' % spec)
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+', pkg): bad('%r is not a package name' % pkg)
    if pkg in listed: bad('%s is already in posrelay.allow' % pkg)
    try: cert = ''.join(open(path).read().split()).lower()
    except OSError as e: bad('cannot read the certificate of %s: %s' % (pkg, e))
    if not re.fullmatch(r'(?:[0-9a-f]{2})+', cert) or not cert.startswith('30') or len(cert) < 600:
        bad('%s does not hold a hex DER certificate (expected "30..." hex, got %d characters)' % (path, len(cert)))
    if cert in known: bad('the certificate of %s is already a signer in the image (the POS Test app or the platform): use another key' % pkg)
    listed.add(pkg)
    if cert in mine:                                  # several apps signed with one key share its seinfo
        seinfo = mine[cert]
    else:
        seinfo = 'posclient%d' % n
        if seinfo in seinfos: bad('seinfo %s already defined' % seinfo)
        mine[cert] = seinfo; seinfos.add(seinfo)
        signers += '<signer signature="%s"><seinfo value="%s" /></signer>' % (cert, seinfo)
    lines += 'user=_app seinfo=%s name=%s domain=pos_client_app type=app_data_file levelFrom=all\n' % (seinfo, pkg)
    pkgs += pkg + '\n'
    rows.append((pkg, seinfo, hashlib.sha256(bytes.fromhex(cert)).hexdigest(), path))
end = xml.rindex('</policy>')
new = xml[:end] + signers + xml[end:]
r2 = ET.fromstring(new.encode('iso-8859-1'))
for pkg, seinfo, sha, path in rows:
    if len([sg for sg in r2.findall('signer') if [x.get('value') for x in sg.findall('seinfo')] == [seinfo]]) != 1:
        bad('the signer of %s does not round-trip' % pkg)
open(mac, 'w', encoding='iso-8859-1').write(new)
open(seapp, 'a').write('# extra POS apps (build_artifacts.sh --pos-app): one seinfo per signing certificate\n' + lines)
open(allow, 'a').write('# extra POS apps (build_artifacts.sh --pos-app)\n' + pkgs)
open(report, 'w').write(''.join('%s\t%s\t%s\t%s\n' % r for r in rows))
for pkg, seinfo, sha, path in rows:
    print('pos app %s: seinfo %s, signing cert sha256 %s' % (pkg, seinfo, sha))
PY
  while IFS=$'\t' read -r pa_pkg pa_seinfo pa_sha pa_file; do
    log "NOTE: extra POS app $pa_pkg (seinfo $pa_seinfo, cert sha256 $pa_sha): may use the readers through posrelay"
    printf 'pos_app_cert_der:%s\t%s\t%s\n' "$pa_pkg" "$pa_sha" "$pa_file" >>"$INPUTS"
  done <"$S/pos_apps.tsv"
  xmllint --noout "$S/plat_mac_permissions.xml" || die "plat_mac_permissions.xml is not well-formed after --pos-app"
fi
# The IMS telephony feature (K49): always installed. The GSI must not have the file already.
cp "$HERE/config/android.hardware.telephony.ims.xml" "$S/android.hardware.telephony.ims.xml"; xmllint --noout "$S/android.hardware.telephony.ims.xml"
debugfs -R 'stat /system/etc/permissions/android.hardware.telephony.ims.xml' "$GSI" 2>&1 | grep -q 'File not found' \
  || die "the GSI already has /system/etc/permissions/android.hardware.telephony.ims.xml"
FIX_ARGS=(--extra-file "$S/android.hardware.telephony.ims.xml:/system/etc/permissions/android.hardware.telephony.ims.xml:0644:0:0:u:object_r:system_file:s0")
# --corner-padding DP (K50): a static overlay on 'android', built against the GSI's framework-res.apk.
if [ -n "$CORNER_PAD" ]; then
  [[ "$CORNER_PAD" =~ ^[0-9]+$ ]] && [ "$CORNER_PAD" -ge 1 ] && [ "$CORNER_PAD" -le 96 ] || die "--corner-padding: want a whole number of dp, 1..96 (got '$CORNER_PAD')"
  for t in aapt2 zipalign apksigner; do command -v $t >/dev/null || die "--corner-padding: missing tool: $t"; done
  CK=${TOTAL3_APP_KEYSTORE:-${XDG_CONFIG_HOME:-$HOME/.config}/total3/app-signing.keystore}
  [ -f "$CK" ] || die "--corner-padding: no app key at $CK (./kit setup builds the app and creates it)"
  [ -s "$WORK/framework-res.apk" ] || debugfs -R "dump /system/framework/framework-res.apk $WORK/framework-res.apk" "$GSI" >/dev/null 2>&1
  [ -s "$WORK/framework-res.apk" ] || die "--corner-padding: cannot read /system/framework/framework-res.apk from the GSI"
  aapt2 dump resources "$WORK/framework-res.apk" >"$WORK/framework-res.txt" 2>/dev/null || die "--corner-padding: aapt2 cannot read the GSI's framework-res.apk"
  grep -q 'dimen/rounded_corner_content_padding' "$WORK/framework-res.txt" \
    || die "--corner-padding: the GSI's framework has no dimen/rounded_corner_content_padding"
  debugfs -R 'stat /system/product/overlay/ClipCorners' "$GSI" 2>&1 | grep -q 'File not found' || die "the GSI already has /system/product/overlay/ClipCorners"
  CO=$WORK/corner_overlay; rm -rf "$CO"; mkdir -p "$CO/res/values"
  printf '<?xml version="1.0" encoding="utf-8"?>\n<resources>\n  <dimen name="rounded_corner_content_padding">%sdp</dimen>\n</resources>\n' "$CORNER_PAD" >"$CO/res/values/dimens.xml"
  aapt2 compile --dir "$CO/res" -o "$CO/res.zip" && aapt2 link -o "$CO/unsigned.apk" -I "$WORK/framework-res.apk" \
      --manifest "$HERE/config/corner_overlay/AndroidManifest.xml" "$CO/res.zip" \
    && zipalign -f 4 "$CO/unsigned.apk" "$CO/aligned.apk" \
    && apksigner sign --ks "$CK" --ks-pass pass:android --ks-key-alias debug --out "$S/ClipCorners.apk" "$CO/aligned.apk" \
    || die "--corner-padding: building the overlay failed"
  aapt2 dump resources "$S/ClipCorners.apk" >"$CO/dump.txt" || die "--corner-padding: aapt2 cannot read the overlay it built"
  grep -A1 'dimen/rounded_corner_content_padding' "$CO/dump.txt" | grep -q " ${CORNER_PAD}\.0*dp" \
    || die "--corner-padding: the overlay does not carry ${CORNER_PAD}dp"
  log "NOTE: corner padding ${CORNER_PAD} dp (static overlay ClipCorners on the framework)"
  printf 'corner_padding_dp\t%s\t-\n' "$CORNER_PAD" >>"$INPUTS"
  FIX_ARGS+=(--mkdir "/system/product/overlay/ClipCorners:0755:0:0:u:object_r:system_file:s0"
    --extra-file "$S/ClipCorners.apk:/system/product/overlay/ClipCorners/ClipCorners.apk:0644:0:0:u:object_r:system_file:s0")
fi
xmllint --noout "$S/default-permissions-com.clip.postest.xml"
cp "$HERE/config/clip_renderengine.rc" "$S/clip_renderengine.rc"
cp "$HERE/config/clip_frontdisplay.rc" "$S/clip_frontdisplay.rc"
debugfs -R 'cat /system/product/etc/build.prop' "$GSI" >/dev/null 2>&1 || die "GSI lacks /system/product/etc/build.prop"
if [ "$UIWA" = 1 ]; then
  cp "$HERE/config/overlay-config-navbar.xml" "$S/overlay-config.xml"; xmllint --noout "$S/overlay-config.xml"
  debugfs -R 'stat /system/product/overlay/config/config.xml' "$GSI" 2>&1 | grep -q 'File not found' \
    || die "the GSI already has /system/product/overlay/config/config.xml; merge instead of overwriting"
  for o in NavigationBarMode3Button NavigationBarModeGestural; do
    debugfs -R "stat /system/product/overlay/$o" "$GSI" 2>/dev/null | grep -q 'Type: directory' || die "GSI lacks /system/product/overlay/$o"
  done
  cp "$HERE/config/clip_ui_workarounds.rc" "$HERE/config/clip_ui_workarounds.sh" "$S/"
fi
# the factory rc must not re-open posild to everyone
! grep -qE '^\s*chmod\s+0?666\s+/dev/socket/posild' "$S/xc-posild.rc" || die "xc-posild.rc still chmods /dev/socket/posild 0666"

BUILD_ARGS=(--src "$GSI" --out "$OUT/system" --name system --no-default
  --compat-cil "$S/202404.compat.cil"
  --append-file "$SEPOL/compat_file_contexts:/system/etc/selinux/plat_file_contexts"
  --append-file "$POSRELAY/sepolicy/file_contexts:/system/etc/selinux/plat_file_contexts"
  --append-file "$SEPOL/compat_service_contexts:/system/etc/selinux/plat_service_contexts"
  --append-file "$S/seapp_contexts:/system/etc/selinux/plat_seapp_contexts"
  --replace-file "$S/plat_mac_permissions.xml:/system/etc/selinux/plat_mac_permissions.xml"
  --extra-file "$OEM_POS_DIR/bin/xc-posild:/system/bin/xc-posild:0755:0:2000:u:object_r:xc-posild_exec:s0"
  --extra-file "$OEM_POS_DIR/lib/lib-xc-libposil.so:/system/lib/lib-xc-libposil.so:0644:0:0:u:object_r:system_lib_file:s0"
  --extra-file "$OEM_POS_DIR/lib/lib-xc-posil.so:/system/lib/lib-xc-posil.so:0644:0:0:u:object_r:system_lib_file:s0"
  --extra-file "$S/xc-posild.rc:/system/etc/init/xc-posild.rc:0644:0:0:u:object_r:system_file:s0"
  --extra-file "$POSRELAY/out/posrelay:/system/bin/posrelay:0755:0:2000:u:object_r:posrelay_exec:s0"
  --extra-file "$S/posrelay.rc:/system/etc/init/posrelay.rc:0644:0:0:u:object_r:system_file:s0"
  --extra-file "$S/posrelay.allow:/system/etc/posrelay.allow:0644:0:0:u:object_r:system_file:s0"
  --mkdir "/system/app/PosTest:0755:0:0:u:object_r:system_file:s0"
  --extra-file "$APP:/system/app/PosTest/PosTest.apk:0644:0:0:u:object_r:system_file:s0"
  --mkdir "/system/etc/default-permissions:0755:0:0:u:object_r:system_file:s0"
  --extra-file "$S/default-permissions-com.clip.postest.xml:/system/etc/default-permissions/default-permissions-com.clip.postest.xml:0644:0:0:u:object_r:system_file:s0"
  "${APN_ARGS[@]}"
  --set-prop "/system/product/etc/build.prop:debug.renderengine.backend=skiaglthreaded"
  --extra-file "$S/clip_renderengine.rc:/system/etc/init/clip_renderengine.rc:0644:0:0:u:object_r:system_file:s0"
  --extra-file "$S/clip_frontdisplay.rc:/system/etc/init/clip_frontdisplay.rc:0644:0:0:u:object_r:system_file:s0")
BUILD_ARGS+=("${FIX_ARGS[@]}")   # IMS feature (K49), --corner-padding (K50)
if [ "$UIWA" = 1 ]; then   # ---- UI WORKAROUNDS (superseded stopgaps; only with --ui-workarounds)
  BUILD_ARGS+=(
    --mkdir "/system/product/overlay/config:0755:0:0:u:object_r:system_file:s0"
    --extra-file "$S/overlay-config.xml:/system/product/overlay/config/config.xml:0644:0:0:u:object_r:system_file:s0"
    --extra-file "$S/clip_ui_workarounds.rc:/system/etc/init/clip_ui_workarounds.rc:0644:0:0:u:object_r:system_file:s0"
    --extra-file "$S/clip_ui_workarounds.sh:/system/etc/clip_ui_workarounds.sh:0644:0:0:u:object_r:system_file:s0")
fi
if [ "$MICROG" = 1 ]; then   # ---- microG + Aurora Store (only with --microg)
  log "preparing microG"
  "$HERE/microg/prepare_microg.sh" --gsi "$GSI" --cache "$CACHE" --out "$WORK/microg" | sed 's/^/  /'
  mapfile -t MICROG_ARGS <"$WORK/microg/build_args.txt"
  [ ${#MICROG_ARGS[@]} -gt 10 ] || die "microG preparation gave no build arguments"
  BUILD_ARGS+=("${MICROG_ARGS[@]}"); cat "$WORK/microg/inputs.tsv" >>"$INPUTS"
fi
if [ "$PROFILE" = lab ]; then
  : >"$S/adb_keys"
  for k in "${ADBKEYS[@]}"; do
    [ -f "$k" ] || die "--lab-adbkey $k not found"
    grep -q 'PRIVATE KEY' "$k" && die "$k looks like a PRIVATE key; pass the .pub file"
    while IFS= read -r line || [ -n "$line" ]; do   # the .pub file usually lacks a final newline
      [ -z "$line" ] && continue
      [[ "$line" =~ ^[A-Za-z0-9+/]{300,}={0,2}(\ .*)?$ ]] || die "$k: not an adb public key line"
      echo "$line" >>"$S/adb_keys"
    done <"$k"
    rec lab_adbkey "$k"
  done
  [ -s "$S/adb_keys" ] || die "no adb public key given"
  cp "$HERE/config/lab_adb.rc" "$S/lab_adb.rc"
  log "building su (lab)"; "$HERE/lib/build_su.sh" "$S/su" | sed 's/^/  /'; rec su_binary "$S/su"
  BUILD_ARGS+=(
    --mkdir "/system/etc/lab:0755:0:0:u:object_r:system_file:s0"
    --extra-file "$S/adb_keys:/system/etc/lab/adb_keys:0644:0:0:u:object_r:system_file:s0"
    --extra-file "$S/lab_adb.rc:/system/etc/init/lab_adb.rc:0644:0:0:u:object_r:system_file:s0"
    --mkdir "/system/xbin:0755:0:2000:u:object_r:system_file:s0"
    --extra-file "$S/su:/system/xbin/su:4750:0:2000:u:object_r:su_exec:s0"
    --set-prop "/system/build.prop:ro.debuggable=1")
fi

# ---------------------------------------------------------------- 4. system image
log "building system image"
"$HERE/lib/build_gsi_system.sh" "${BUILD_ARGS[@]}" | sed 's/^/  /'
SYSIMG=$OUT/system/system.img; SYSSPARSE=$OUT/system/system.sparse.img
[ -f "$SYSIMG" ] && [ -f "$SYSSPARSE" ] || die "system build produced no image"

# ---------------------------------------------------------------- 5. SELinux verification (fatal)
log "verifying SELinux policy as init compiles it"
"$HERE/lib/verify_policy.sh" --system "$SYSIMG" --vendor "$STOCK_VENDOR" --profile "$PROFILE" --out "$OUT/policy" \
  --apk-cert "$WORK/apk_cert.hex" \
  | sed 's/^/  /' || die "SELinux verification FAILED (see $OUT/policy/policy_report.txt)"

# ---------------------------------------------------------------- 6. image content checks
log "image content checks"
chk_file() {  # path mode uid gid label
  local st; st=$(debugfs -R "stat $1" "$SYSIMG" 2>/dev/null)
  local mode uid gid lab
  mode=$(sed -n 's/.*Mode:  *\([0-7]*\).*/\1/p' <<<"$st" | head -1); uid=$(sed -n 's/^User: *\([0-9]*\) .*/\1/p' <<<"$st")
  gid=$(sed -n 's/.*Group: *\([0-9]*\) .*/\1/p' <<<"$st")
  debugfs -R "ea_get -f $WORK/lbl $1 security.selinux" "$SYSIMG" >/dev/null 2>&1 || true
  lab=$(tr -d '\0' <"$WORK/lbl" 2>/dev/null); rm -f "$WORK/lbl"
  [ -n "$mode" ] && [ $((8#$mode)) = $((8#$2)) ] && [ "$uid" = "$3" ] && [ "$gid" = "$4" ] && [ "$lab" = "$5" ] \
    && echo "  ok $1 $2 $3:$4 $5" || die "image check: $1 is mode=$mode $uid:$gid $lab (want $2 $3:$4 $5)"
}
{
  chk_file /system/bin/xc-posild 0755 0 2000 u:object_r:xc-posild_exec:s0
  chk_file /system/lib/lib-xc-libposil.so 0644 0 0 u:object_r:system_lib_file:s0
  chk_file /system/lib/lib-xc-posil.so 0644 0 0 u:object_r:system_lib_file:s0
  chk_file /system/etc/init/xc-posild.rc 0644 0 0 u:object_r:system_file:s0
  chk_file /system/bin/posrelay 0755 0 2000 u:object_r:posrelay_exec:s0
  chk_file /system/etc/init/posrelay.rc 0644 0 0 u:object_r:system_file:s0
  chk_file /system/etc/posrelay.allow 0644 0 0 u:object_r:system_file:s0
  if [ -s "$S/pos_apps.tsv" ]; then   # --pos-app: the three entries of each extra app are in the image
    debugfs -R 'cat /system/etc/posrelay.allow' "$SYSIMG" 2>/dev/null >"$WORK/img_allow"
    debugfs -R 'cat /system/etc/selinux/plat_seapp_contexts' "$SYSIMG" 2>/dev/null >"$WORK/img_seapp"
    debugfs -R 'cat /system/etc/selinux/plat_mac_permissions.xml' "$SYSIMG" 2>/dev/null >"$WORK/img_mac"
    while IFS=$'\t' read -r pa_pkg pa_seinfo pa_sha pa_file; do
      grep -qx "$pa_pkg" "$WORK/img_allow" || die "$pa_pkg is not in the image's posrelay.allow"
      grep -qx "user=_app seinfo=$pa_seinfo name=$pa_pkg domain=pos_client_app type=app_data_file levelFrom=all" "$WORK/img_seapp" \
        || die "the seapp line of $pa_pkg is not in the image"
      [ "$(grep -o "<seinfo value=\"$pa_seinfo\" />" "$WORK/img_mac" | wc -l)" = 1 ] || die "seinfo $pa_seinfo is not defined exactly once in the image"
      echo "  ok extra POS app $pa_pkg: posrelay.allow, seapp ($pa_seinfo -> pos_client_app), signer $(echo "$pa_sha" | cut -c1-16)"
    done <"$S/pos_apps.tsv"
  fi
  chk_file /system/etc/permissions/android.hardware.telephony.ims.xml 0644 0 0 u:object_r:system_file:s0
  debugfs -R 'cat /system/etc/permissions/android.hardware.telephony.ims.xml' "$SYSIMG" 2>/dev/null | cmp -s - "$S/android.hardware.telephony.ims.xml" \
    || die "android.hardware.telephony.ims.xml in the image differs from the staged one"
  if [ -n "$CORNER_PAD" ]; then
    chk_file /system/product/overlay/ClipCorners/ClipCorners.apk 0644 0 0 u:object_r:system_file:s0
    debugfs -R 'cat /system/product/overlay/ClipCorners/ClipCorners.apk' "$SYSIMG" 2>/dev/null | cmp -s - "$S/ClipCorners.apk" \
      || die "ClipCorners.apk in the image differs from the staged one"
    echo "  ok corner padding ${CORNER_PAD} dp: /system/product/overlay/ClipCorners/ClipCorners.apk"
  fi
  chk_file /system/app/PosTest/PosTest.apk 0644 0 0 u:object_r:system_file:s0
  chk_file /system/etc/default-permissions/default-permissions-com.clip.postest.xml 0644 0 0 u:object_r:system_file:s0
  chk_file /system/etc/selinux/mapping/202404.compat.cil 0644 0 0 u:object_r:system_file:s0
  chk_file /system/etc/selinux/plat_mac_permissions.xml 0644 0 0 u:object_r:mac_perms_file:s0
  chk_file /system/etc/selinux/plat_seapp_contexts 0644 0 0 u:object_r:seapp_contexts_file:s0
  chk_file /system/etc/init/clip_renderengine.rc 0644 0 0 u:object_r:system_file:s0
  chk_file /system/etc/init/clip_frontdisplay.rc 0644 0 0 u:object_r:system_file:s0
  debugfs -R 'cat /system/product/etc/build.prop' "$SYSIMG" 2>/dev/null | grep -qx 'debug.renderengine.backend=skiaglthreaded' \
    && echo "  ok /system/product/etc/build.prop debug.renderengine.backend=skiaglthreaded (overrides vendor skiagl)" \
    || die "product build.prop lacks debug.renderengine.backend=skiaglthreaded"
  if [ "$UIWA" = 1 ]; then
    chk_file /system/product/overlay/config/config.xml 0644 0 0 u:object_r:system_file:s0
    chk_file /system/etc/init/clip_ui_workarounds.rc 0644 0 0 u:object_r:system_file:s0
    chk_file /system/etc/clip_ui_workarounds.sh 0644 0 0 u:object_r:system_file:s0
  else
    for p in /system/product/overlay/config/config.xml /system/etc/init/clip_ui_workarounds.rc /system/etc/clip_ui_workarounds.sh; do
      debugfs -R "stat $p" "$SYSIMG" 2>&1 | grep -q 'File not found' || die "UI workarounds disabled but $p is present"
    done
    echo "  ok UI workarounds not installed (default)"
  fi
  if [ "$MICROG" = 1 ]; then
    for p in priv-app/GmsCore/GmsCore.apk priv-app/Phonesky/Phonesky.apk app/AuroraStore/AuroraStore.apk framework/services.jar \
             etc/permissions/privapp-permissions-microg.xml etc/default-permissions/default-permissions-microg.xml etc/sysconfig/microg.xml; do
      chk_file "/system/$p" 0644 0 0 u:object_r:system_file:s0; done
  else
    for p in /system/priv-app/GmsCore /system/priv-app/Phonesky /system/app/AuroraStore /system/etc/permissions/privapp-permissions-microg.xml; do
      debugfs -R "stat $p" "$SYSIMG" 2>&1 | grep -q 'File not found' || die "microG not asked for but $p is present"; done
    echo "  ok microG not installed (default)"
  fi
  if [ "$PROFILE" = lab ]; then
    chk_file /system/xbin/su 4750 0 2000 u:object_r:su_exec:s0
    chk_file /system/etc/init/lab_adb.rc 0644 0 0 u:object_r:system_file:s0
    chk_file /system/etc/lab/adb_keys 0644 0 0 u:object_r:system_file:s0
    debugfs -R 'cat /system/etc/init/lab_adb.rc' "$SYSIMG" 2>/dev/null >"$WORK/lab_adb.chk"
    grep -qx '    setprop logd.logpersistd.enable true' "$WORK/lab_adb.chk" || die "lab: logd.logpersistd.enable is not set (Settings would loop, K52)"
    echo "  ok lab: logd.logpersistd.enable=true"
    debugfs -R 'cat /system/build.prop' "$SYSIMG" 2>/dev/null | grep -qx 'ro.debuggable=1' || die "lab: ro.debuggable is not 1"
    echo "  ok /system/build.prop ro.debuggable=1 (ro.secure/ro.adb.secure/ro.build.type unchanged)"
    debugfs -R 'cat /system/etc/posrelay.allow' "$SYSIMG" 2>/dev/null | grep -qxF '*' || die "lab: posrelay.allow does not admit every app"
    debugfs -R 'cat /system/etc/init/posrelay.rc' "$SYSIMG" 2>/dev/null | grep -qx 'service posrelay /system/bin/posrelay -P' || die "lab: posrelay runs without -P"
    echo "  ok lab: posrelay admits every installed app, PED commands forwarded"
  else
    for p in /system/xbin/su /system/etc/init/lab_adb.rc /system/etc/lab; do
      debugfs -R "stat $p" "$SYSIMG" 2>&1 | grep -q 'File not found' || die "clean image contains $p"
    done
    debugfs -R 'cat /system/build.prop' "$SYSIMG" 2>/dev/null | grep -qx 'ro.debuggable=0' || die "clean: ro.debuggable is not 0"
    grep -q 'lab_debug.cil' "$S/202404.compat.cil" && die "clean compat cil contains lab rules"
    ! debugfs -R 'cat /system/etc/posrelay.allow' "$SYSIMG" 2>/dev/null | grep -qxF '*' || die "clean: posrelay.allow admits every app"
    debugfs -R 'cat /system/etc/init/posrelay.rc' "$SYSIMG" 2>/dev/null | grep -qx 'service posrelay /system/bin/posrelay' || die "clean: unexpected posrelay options"
    echo "  ok clean: no su, no lab rc/keys, ro.debuggable=0, no lab policy, posrelay restricted to listed apps"
  fi
  for a in /system/etc/apns-conf.xml /system/product/etc/apns-conf.xml; do
    debugfs -R "cat $a" "$SYSIMG" 2>/dev/null >"$WORK/apn.xml"
    python3 -I - "$WORK/apn.xml" "$a" "$APN_EXPECT" <<'PY'
import json, sys, xml.etree.ElementTree as ET
r = ET.parse(sys.argv[1]).getroot(); e = json.loads(sys.argv[3])
m = [x.attrib for x in r.findall('apn') if x.get('carrier_id') in e['drop_carrier_id'] or (x.get('mcc') or '') + (x.get('mnc') or '') in e['drop_numeric']]
ok = len(m) == 1 and m[0].get('apn') == e['apn'] and m[0].get('carrier_id') == e['carrier_id']
print('  %s %s: %d <apn> entries; entries for carrier_id %s / %s: %s' % ('ok' if ok else 'BAD', sys.argv[2], len(r.findall('apn')),
      ' '.join(e['drop_carrier_id']) or '-', ' / '.join(e['drop_numeric']), [x.get('apn') for x in m]))
sys.exit(0 if ok else 1)
PY
  done
} | tee "$OUT/image_checks.txt"

# ---------------------------------------------------------------- 7. super.img
log "building super.img (slot _$SLOT populated, _$OTHER_SLOT empty)"
SW=$OUT/super; rm -rf "$SW"; mkdir -p "$SW"
declare -A SRCIMG=([system]=$SYSIMG [vendor]=$STOCK_VENDOR [product]=$STOCK_PRODUCT [system_ext]=$STOCK_SYSTEM_EXT
                   [vendor_dlkm]=$STOCK_VENDOR_DLKM [odm_dlkm]=$STOCK_ODM_DLKM [system_dlkm]=$STOCK_SYSTEM_DLKM)
LPARGS=(--device-size="$LP_DEVICE_SIZE" --metadata-size="$LP_METADATA_MAX" --metadata-slots="$LP_METADATA_SLOTS"
        --super-name="$LP_SUPER_NAME" --block-size="$LP_BLOCK_SIZE" --alignment="$LP_ALIGNMENT"
        --alignment-offset="$LP_ALIGNMENT_OFFSET"
        --group="main_$SLOT:$LP_GROUP_SIZE" --group="main_$OTHER_SLOT:$LP_GROUP_SIZE")
[ "$LP_VIRTUAL_AB" = 1 ] && LPARGS+=(--virtual-ab)
for p in "${LP_PARTS[@]}"; do
  sz=$(stat -c %s "${SRCIMG[$p]}"); [ $((sz % LP_BLOCK_SIZE)) = 0 ] || die "$p image size $sz is not a multiple of $LP_BLOCK_SIZE"
  LPARGS+=(--partition="${p}_$SLOT:readonly:$sz:main_$SLOT" --image="${p}_$SLOT=${SRCIMG[$p]}")
done
for p in "${LP_PARTS[@]}"; do LPARGS+=(--partition="${p}_$OTHER_SLOT:readonly:0:main_$OTHER_SLOT"); done
printf '%s\n' "lpmake ${LPARGS[*]} --output=$WORK/super_full.img" >"$SW/lpmake_command.txt"
lpmake "${LPARGS[@]}" --output="$WORK/super_full.img" >"$SW/lpmake.log" 2>&1 || { cat "$SW/lpmake.log"; die "lpmake failed"; }
[ "$(stat -c %s "$WORK/super_full.img")" = "$LP_DEVICE_SIZE" ] || die "lpmake output is not the device size"
$PY lp "$WORK/super_full.img" --all >"$SW/metadata.json"
USED=$(python3 -I -c 'import json,sys;print(max(m["used_end_bytes"] for m in json.load(open(sys.argv[1]))))' "$SW/metadata.json")
log "super: device $LP_DEVICE_SIZE bytes, used region 0..$USED ($((USED / 1048576)) MiB)"
# nothing may live beyond USED in the full image (holes or zeros only)
python3 -I - "$WORK/super_full.img" "$USED" <<'PY' || die "super_full has data after the last extent"
import os, sys
p, used = sys.argv[1], int(sys.argv[2])
fd = os.open(p, os.O_RDONLY); size = os.fstat(fd).st_size; off = used
while off < size:
    try: d = os.lseek(fd, off, os.SEEK_DATA)
    except OSError: break
    h = os.lseek(fd, d, os.SEEK_HOLE)
    os.lseek(fd, d, os.SEEK_SET)
    left = h - d
    while left:
        b = os.read(fd, min(left, 1 << 20))
        if b.strip(b'\0'): sys.exit('non-zero data at %d' % d)
        left -= len(b)
    off = h
print('tail after %d is empty' % used)
PY
cp --sparse=always "$WORK/super_full.img" "$ART/super.img"; truncate -s "$USED" "$ART/super.img"
cmp -n "$USED" "$WORK/super_full.img" "$ART/super.img" || die "trimmed super differs from the full image prefix"
img2simg "$ART/super.img" "$ART/super.sparse.img"
simg2img "$ART/super.sparse.img" "$WORK/super_rt.img"; cmp "$ART/super.img" "$WORK/super_rt.img" || die "super sparse round trip mismatch"
rm -f "$WORK/super_rt.img"
lpdump -a "$ART/super.img" >"$SW/lpdump_all.txt" 2>&1 || { cat "$SW/lpdump_all.txt"; die "lpdump rejects the trimmed super.img"; }
$PY lp "$ART/super.img" --all >"$SW/metadata_trimmed.json"
python3 -I - "$SW/metadata_trimmed.json" "$SLOT" "$OTHER_SLOT" "$LP_VIRTUAL_AB" "${LP_PARTS[@]}" <<'PY' | tee "$SW/layout.txt" || die "super metadata check failed"
import json, sys
meta, s, o, vab, parts = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3], sys.argv[4] == '1', sys.argv[5:]
ok = True
first = json.dumps({k: v for k, v in meta[0].items() if k not in ('slot', 'file')}, sort_keys=True)
for m in meta[1:]:
    if json.dumps({k: v for k, v in m.items() if k not in ('slot', 'file')}, sort_keys=True) != first:
        print('metadata slot %d differs from slot 0' % m['slot']); ok = False
m = meta[0]
print('LP metadata %s, %d metadata slots x %d bytes, virtual_ab=%s, groups=%s' % (m['version'], m['geometry']['metadata_slot_count'], m['geometry']['metadata_max_size'], m['virtual_ab'], [(g['name'], g['maximum_size']) for g in m['groups']]))
print('block device %s' % m['block_devices'][0])
if m['virtual_ab'] != vab: print('virtual_ab flag mismatch'); ok = False
names = {p['name']: p for p in m['partitions']}
for p in parts:
    a, b = names.get('%s_%s' % (p, s)), names.get('%s_%s' % (p, o))
    if not a or not a['extents']: print('%s_%s missing' % (p, s)); ok = False; continue
    ext = ', '.join('%d+%d' % (e['start_sector'], e['num_sectors']) for e in a['extents'])
    print('  %-14s %-8s %12d bytes  sectors %s  attrs=%s' % (a['name'], a['group'], a['bytes'], ext, ','.join(a['attributes'])))
    if b is None or b['extents'] or b['bytes']: print('%s_%s should exist and be empty' % (p, o)); ok = False
cow = [n for n in names if n.endswith('-cow')]
if cow: print('unexpected COW partitions: %s' % cow); ok = False
print('  other slot _%s: %s declared empty in main_%s' % (o, len([n for n in names if n.endswith('_' + o)]), o))
print('used end: %d bytes' % m['used_end_bytes'])
sys.exit(0 if ok else 1)
PY
log "super: lpunpack + sha256 compare"
mkdir -p "$WORK/unpack"
SIDX=$([ "$SLOT" = a ] && echo 0 || echo 1)
lpunpack --slot=$SIDX "$ART/super.img" "$WORK/unpack" >"$SW/lpunpack.log" 2>&1 || { cat "$SW/lpunpack.log"; die "lpunpack of trimmed super.img failed"; }
{
  for p in "${LP_PARTS[@]}"; do
    a=$(sha256sum "$WORK/unpack/${p}_$SLOT.img" | cut -d' ' -f1); b=$(sha256sum "${SRCIMG[$p]}" | cut -d' ' -f1)
    [ "$a" = "$b" ] && echo "  ok ${p}_$SLOT $a" || { echo "  MISMATCH ${p}_$SLOT $a != $b"; exit 1; }
    rm -f "$WORK/unpack/${p}_$SLOT.img"
  done
  for p in "${LP_PARTS[@]}"; do
    f=$WORK/unpack/${p}_$OTHER_SLOT.img
    if [ -e "$f" ] && [ -s "$f" ]; then echo "  MISMATCH ${p}_$OTHER_SLOT is not empty"; exit 1; fi
  done
  echo "  ok other slot partitions empty"
} | tee "$SW/unpack_compare.txt" || die "super content mismatch"

# ---------------------------------------------------------------- 8. assemble artifacts
log "assembling artifacts"
for v in vbmeta vbmeta_system vbmeta_vendor; do for s in "$SLOT" "$OTHER_SLOT"; do
  if [ -f "$VBMETA_DIR/${v}_$s.img" ]; then cp "$VBMETA_DIR/${v}_$s.img" "$ART/${v}_$s.img"
  elif [ "$s" = "${EMPTY_SLOT:-}" ]; then :     # unused slot: its vbmeta stays as it is on the unit (all zeros)
  else die "no vbmeta image ${v}_$s"; fi
done; done
cp "$MISC" "$ART/misc.img"
cp "$INIT_BOOT" "$ART/init_boot_$SLOT.img"
ln -f "$SYSIMG" "$ART/system.img" 2>/dev/null || cp --sparse=always "$SYSIMG" "$ART/system.img"
ln -f "$SYSSPARSE" "$ART/system.sparse.img" 2>/dev/null || cp "$SYSSPARSE" "$ART/system.sparse.img"
cp "$OUT/unit/misc_diff.txt" "$ART/misc_diff.txt"
cp "$OUT/unit/slot_detect.txt" "$ART/slot_detect.txt"
cp "$SW/layout.txt" "$ART/super_layout.txt"
cp "$OUT/policy/policy_report.txt" "$ART/policy_report.txt"
[ -f "$OUT/system/system.apn_changes.txt" ] && cp "$OUT/system/system.apn_changes.txt" "$ART/apn_changes.txt"
cp "$OUT/system/system.manifest.txt" "$ART/system_manifest.txt"
LOGO_NOTE=""
if [ -n "$LOGO" ]; then   # ---- LK boot logo (both slots, each from the unit's own image of that slot)
  log "boot logo: $([ "$LOGO" = stock ] && echo "the unit's own stock logos" || echo "$LOGO (background $LOGO_BG)")"
  for s in "$SLOT" "$OTHER_SLOT"; do
    [ -f "$BK/logo_$s.bin" ] || die "the unit backup has no logo_$s.bin"
    if [ "$s" = "${EMPTY_SLOT:-}" ]; then
      log "  logo_$s: slot _$s is empty (never used): not built, not written"; continue
    fi
    LARGS=(--stock); [ "$LOGO" = stock ] || LARGS=(--png "$LOGO" --bg "$LOGO_BG")
    [ "$s" != "$SLOT" ] || [ "$LOGO" = stock ] || LARGS+=(--preview "$ART/logo_preview.png")
    $PY logo "$BK/logo_$s.bin" "$ART/logo_$s.img" "${LARGS[@]}" >"$OUT/logo_$s.json" || die "logo_$s build failed"
    python3 -I - "$OUT/logo_$s.json" "$s" <<'PY' || die "logo_$s result unreadable"
import json, sys
r = json.load(open(sys.argv[1]))
if r['mode'] == 'stock':
    print("  logo_%s: the unit's own stock image (%d entries), sha256 %s" % (sys.argv[2], r['entries'], r['sha256'][:16]))
else:
    print('  logo_%s: entries %s replaced by %s (%s at %s on %s, background %s, %d alpha-blended px); %d entries, '
          'signature blocks kept (%d bytes; LK skips them while unlocked); sha256 %s' % (
          sys.argv[2], ','.join(map(str, r['replaced'])), r['png'], r['png_size'], r['placed_at'], r['screen'],
          r['background'], r['alpha_blended_pixels'], r['entries'], r['signature_blocks_kept'], r['sha256'][:16]))
PY
  done
  cp "$OUT/logo_$SLOT.json" "$ART/logo_info.json"
  if [ "$LOGO" = stock ]; then LOGO_NOTE="the unit's own stock logo (back to stock)"
  else LOGO_NOTE="boot logo entries $(python3 -I -c 'import json,sys;print(",".join(map(str,json.load(open(sys.argv[1]))["replaced"])))' "$OUT/logo_$SLOT.json") = $(basename "$LOGO") sha256=$(sha256sum "$LOGO" | cut -c1-16); rest of the unit's own image kept (its signature no longer matches: needs seccfg unlocked)"; fi
  [ ! -f "$ART/logo_preview.png" ] || log "boot logo preview (decoded back from logo_$SLOT.img): $ART/logo_preview.png"
fi

sha() { sha256sum "$1" | cut -d' ' -f1; }
size() { stat -c %s "$1"; }
gpt_size() { awk -F'\t' -v n="$1" '$1==n{print $3}' "$OUT/unit/gpt.tsv"; }
M=$ART/artifacts.manifest
{
  echo "# artifacts.manifest - Clip Total 3 (Kozen K1352 / MT6768) image factory output"
  echo "# generated_utc        $(date -u +%FT%TZ)"
  echo "# factory              build_artifacts.sh sha256=$(sha "$0") extract_unit_parts.sh sha256=$(sha "$HERE/extract_unit_parts.sh")"
  echo "# profile              $PROFILE$([ "$PROFILE" = lab ] && echo '  (DEBUG OVERLAY: every app may use the POS hardware, PED included; adb root + /system/xbin/su; root for anyone with adb; NEVER for production)')"
  echo "# unit_backup          $BK"
  echo "# slot                 _$SLOT ($SLOT_REASON); other slot _$OTHER_SLOT left empty"
  echo "# gsi_source           $GSI sha256=$(sha "$GSI")"
  echo "# gsi_fingerprint      $GSI_FP"
  echo "# gsi_build_type       $GSI_TYPE (ro.build.id=$GSI_ID, security_patch=$GSI_SPL, source ro.debuggable=$GSI_DEBUGGABLE)"
  [ "$PROFILE" = lab ] && echo "# lab_overlay          /system/build.prop ro.debuggable 0->1 (ro.build.type stays $GSI_TYPE, ro.secure=1, ro.adb.secure=1); /system/xbin/su 04750 0:2000 su_exec; /system/etc/init/lab_adb.rc + /system/etc/lab/adb_keys; lab_debug.cil appended to mapping/202404.compat.cil"
  echo "# renderengine_fix     debug.renderengine.backend=skiaglthreaded in /system/product/etc/build.prop (product loads after vendor/build.prop, which sets skiagl) + fallback /system/etc/init/clip_renderengine.rc (on early-init setprop)"
  if [ "$UIWA" = 1 ]; then
    echo "# ui_workarounds       SUPERSEDED SurfaceFlinger-crash stopgaps, installed because of --ui-workarounds:"
    echo "#                        /system/product/overlay/config/config.xml: navbar threebutton enabled + gestural disabled, both immutable"
    echo "#                        /system/etc/init/clip_ui_workarounds.rc + /system/etc/clip_ui_workarounds.sh: window/transition/animator scales -> 0 after every boot (uid shell, u:r:shell:s0)"
  else echo "# ui_workarounds       not installed (default; --ui-workarounds adds 3-button nav + animation scales 0)"; fi
  if [ "$MICROG" = 1 ]; then echo "# microg               microG Services + Companion + Aurora Store; services.jar patched (microG-only signature spoofing), docs/MICROG.md"
  else echo "# microg               not installed (default; --microg adds it)"; fi
  echo "# init_boot            $INIT_BOOT_NOTE (AVB hash vs vbmeta_$SLOT: $INIT_BOOT_AVB)"
  [ -z "${EMPTY_SLOT:-}" ] || echo "# empty_slot           _$EMPTY_SLOT was never used (all-zero vbmeta): no vbmeta/logo images for it, the flasher leaves it alone"
  if [ -n "$LOGO" ]; then echo "# boot_logo            $(cd "$ART" && ls logo_?.img 2>/dev/null | sed 's/\.img//' | tr '\n' ' '): $LOGO_NOTE"
  else echo "# boot_logo            not built (no --logo): logo_a/logo_b are not written"; fi
  echo "# super_device         $LP_DEVICE_SIZE bytes; metadata $LP_METADATA_MAX x $LP_METADATA_SLOTS slots; virtual_ab=$LP_VIRTUAL_AB; groups main_$SLOT/main_$OTHER_SLOT=$LP_GROUP_SIZE"
  echo "#"
  echo "# Preconditions (flasher): full unit backup taken; seccfg lock_state=3 AND seccfg+0x10=0 (never via"
  echo "#   'mtkp da seccfg unlock'); the factory never writes seccfg/lk/preloader."
  echo "# After writing: erase/format userdata AND metadata (fresh first boot: APN DB from apns-conf.xml,"
  echo "#   default-permission grants for com.clip.postest, no stale VAB snapshot state in /metadata/ota)."
  echo "# super.img is the used PREFIX of super: write its bytes to super offset 0 and leave the rest of the"
  echo "#   partition as it is (nothing references it). super.sparse.img = the same bytes, Android sparse format."
  echo "#"
  printf '#%s\t%s\t%s\t%s\t%s\t%s\t%s\n' order file target_partition bytes sha256 write_mode note
  n=0
  for f in vbmeta_$SLOT vbmeta_system_$SLOT vbmeta_vendor_$SLOT vbmeta_$OTHER_SLOT vbmeta_system_$OTHER_SLOT vbmeta_vendor_$OTHER_SLOT; do
    [ -f "$ART/$f.img" ] || continue                     # an empty unused slot has no vbmeta images
    n=$((n + 1)); printf '%d\t%s\t%s\t%s\t%s\t%s\t%s\n' $n "$f.img" "$f" "$(size "$ART/$f.img")" "$(sha "$ART/$f.img")" full-partition "unit's own vbmeta, header flags=3 (descriptors kept; 1 byte changed)"
  done
  n=$((n + 1)); printf '%d\t%s\t%s\t%s\t%s\t%s\t%s\n' $n "init_boot_$SLOT.img" "init_boot_$SLOT" "$(size "$ART/init_boot_$SLOT.img")" "$(sha "$ART/init_boot_$SLOT.img")" full-partition "stock, no Magisk"
  n=$((n + 1)); printf '%d\t%s\t%s\t%s\t%s\t%s\t%s\n' $n super.img super "$(size "$ART/super.img")" "$(sha "$ART/super.img")" "prefix (write exactly $(size "$ART/super.img") bytes at offset 0 of the $(gpt_size super)-byte partition)" "slot _$SLOT: system=GSI($PROFILE) + stock vendor/product/system_ext/vendor_dlkm/odm_dlkm/system_dlkm"
  if [ -n "$LOGO" ]; then
    for s in "$SLOT" "$OTHER_SLOT"; do
      [ -f "$ART/logo_$s.img" ] || continue               # an empty unused slot gets no logo
      n=$((n + 1)); printf '%d\t%s\t%s\t%s\t%s\t%s\t%s\n' $n "logo_$s.img" "logo_$s" "$(size "$ART/logo_$s.img")" "$(sha "$ART/logo_$s.img")" full-partition "LK boot logo: $LOGO_NOTE"
    done
  fi
  n=$((n + 1)); printf '%d\t%s\t%s\t%s\t%s\t%s\t%s\n' $n misc.img misc "$(size "$ART/misc.img")" "$(sha "$ART/misc.img")" full-partition "LAST: slot _$SLOT active (prio 15, tries 7, successful), _$OTHER_SLOT unbootable, no command, VAB merge NONE, 0x1000=0"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' alt super.sparse.img super "$(size "$ART/super.sparse.img")" "$(sha "$ART/super.sparse.img")" sparse "same content as super.img (Android sparse); unsparsed length $(size "$ART/super.img")"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' alt system.img "system_$SLOT" "$(size "$ART/system.img")" "$(sha "$ART/system.img")" "not in the order" "the system image inside super.img; ext4 raw"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' alt system.sparse.img "system_$SLOT" "$(size "$ART/system.sparse.img")" "$(sha "$ART/system.sparse.img")" "not in the order" "same, sparse (fastbootd 'fastboot flash system' path)"
  while IFS=$'\t' read -r part bsha avb; do
    case "$part" in \#*|init_boot*) continue;; esac
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' verify - "$part" "$(gpt_size "$part")" "$bsha" "do not write" "must equal the unit backup (AVB vs vbmeta_$SLOT: $avb)"
  done <"$OUT/unit/bootchain.tsv"
} >"$M"
(cd "$ART" && sha256sum -- *.img >SHA256SUMS)
UNIT_ID=""
if [ -f "$BK/BACKUP_INFO" ]; then UNIT_ID=$(sed -n 's/^unit_id=//p' "$BK/BACKUP_INFO" | head -1); fi
python3 -I "$HERE/lib/write_artifacts_json.py" "$OUT" "$ART" "$SLOT" "$PROFILE" "$UNIT_ID" | sed 's/^/  /'
[ -z "$UNIT_DIR" ] || log "unit dir (flasher): $UNIT_DIR"
{
  echo "# inputs (role, sha256, path)"; cat "$INPUTS"
} >"$ART/inputs.tsv"
log "artifacts:"
column -t -s $'\t' <(grep -v '^# ' "$M") | sed 's/^/  /'
du -sh "$ART" | sed 's/^/  total /'
log "done: $ART"
