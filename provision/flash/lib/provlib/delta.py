"""Partial reflash support: what is on the unit, and which slices of a new build differ.

Device model = the latest verified write per byte range, rebuilt from EVERY journal under
~/clip_units/<unit>/sessions/*/journal*.jsonl (written by 'da wslice' after its in-session readback
compare, so each 'ok' line is a proven device content hash). Rotated journals of older plans stay in
place and still count. Later writes replace any overlapping older range. 'da wslice' journals a
'writing' intent before it writes: a range whose write never got its 'ok' (session dropped mid-write,
torn slice) becomes UNKNOWN, so no later delta can skip it. A failed run that wrote nothing leaves
the model (and flashed_build.json, which is only rewritten after a successful flash) unchanged. An 'invalidate' record (e.g.
after fastbootd rewrote system inside super) drops a whole partition from the model.

flashed_build.json (per unit) is a snapshot of that model plus the identity of the build that was
flashed and a history. The delta itself is computed from the journal model, so it stays correct even
when the factory rebuilds into the same artifacts dir and the previous images are gone.
"""
import glob
import hashlib
import json
import os
import time

from .common import append_jsonl, now_iso, read_json, read_jsonl, write_json_atomic

ALWAYS_WRITE = ("misc",)          # boot control changes on the device after every boot: rewrite it
WIPES = ("metadata", "userdata")


def _int(x):
    return int(str(x), 0)


def journal_records(unit):
    recs = []
    for j in glob.glob(unit.p("sessions", "*", "journal*.jsonl")):
        for r in read_jsonl(j):
            if r.get("status") in ("ok", "invalidate", "writing", "fail") and "time" in r and "part" in r:
                r = dict(r, _journal=os.path.relpath(j, unit.dir))
                recs.append(r)
    recs.sort(key=lambda r: float(r["time"]))
    return recs


def device_model(unit):
    """{part: {offset: (length, sha256, journal)}} of proven device content."""
    model = {}
    for r in journal_records(unit):
        part = r["part"]
        if r["status"] == "invalidate":
            model.pop(part, None)
            continue
        off, ln = _int(r["part_off"]), _int(r["length"])
        m = model.setdefault(part, {})
        for o in [o for o, v in m.items() if o < off + ln and off < o + v[0]]:
            del m[o]
        if r["status"] == "ok":       # 'writing'/'fail' without a later 'ok': the range is unknown now
            m[off] = (ln, r["sha256"], r["_journal"])
    return model


def base_from_ops(ops):
    out = {}
    for o in ops:
        out.setdefault(o["part"], {})[o["part_off"]] = (o["length"], o["sha256"], "explicit base")
    return out


def overlay(model, explicit):
    m = {p: dict(v) for p, v in model.items()}
    for p, v in explicit.items():
        m[p] = dict(v)                      # an explicit base is authoritative for the parts it gives
    return m


def same(base, op):
    b = base.get(op["part"], {}).get(op["part_off"])
    return bool(b) and b[0] == op["length"] and b[1] == op["sha256"]


def filter_ops(ops, base, no_wipe=False):
    """Split a full plan into (to_write, skipped). misc is always rewritten; wipes unless no_wipe."""
    keep, skipped = [], []
    for o in ops:
        if o["part"] in WIPES:
            if not no_wipe:
                keep.append(o)
        elif o["part"] in ALWAYS_WRITE:
            keep.append(o)
        elif same(base, o):
            skipped.append(o)
        else:
            keep.append(o)
    return keep, skipped


def assume_skipped(journal_path, skipped, source, t):
    """--delta-from: the skipped slices were ASSERTED equal to an explicit base, not read back.
    Record them (marked assumed) just before the session so the next delta has a complete model."""
    for o in skipped:
        append_jsonl(journal_path, {"tag": o["tag"], "part": o["part"], "part_off": hex(o["part_off"]),
                                    "length": hex(o["length"]), "sha256": o["sha256"], "status": "ok",
                                    "assumed": True, "source": source, "time": t})


def invalidate(journal_path, part, why):
    append_jsonl(journal_path, {"part": part, "status": "invalidate", "why": why, "time": time.time()})


def match_report(full_ops, model):
    """How many slices of a build equal the device model (misc and wipes excluded)."""
    rel = [o for o in full_ops if o["part"] not in WIPES + ALWAYS_WRITE]
    bad = [o for o in rel if not same(model, o)]
    return len(rel), bad


def write_flashed_build(unit, mode, arts, full_ops, slot, session=None, extra=None):
    """Snapshot of the device model + the identity of the build now on the unit."""
    model = device_model(unit)
    total, bad = match_report(full_ops, model)
    path = unit.p("flashed_build.json")
    old = read_json(path, {}) or {}
    ajs = os.path.join(arts["dir"], "artifacts.json") if arts else None
    build = {"artifacts_dir": arts["dir"] if arts else None,
             "artifacts_json_sha256": hashlib.sha256(open(ajs, "rb").read()).hexdigest()
             if ajs and os.path.exists(ajs) else None,
             "images": {k: v[1] for k, v in (arts or {}).get("images", {}).items()}}
    build.update(extra or {})
    hist = old.get("history", [])
    hist.append({"time": now_iso(), "mode": mode, "session": session, "slices_checked": total,
                 "slices_not_matching": len(bad), "build_super_sha256": build["images"].get("super")})
    rec = {"schema": "clip-total3-flashed/1", "unit_id": unit.id, "updated": now_iso(), "slot": slot,
           "mode": mode, "device_matches_build": not bad, "build": build if not bad else None,
           "last_attempted_build": build, "history": hist[-50:],
           "parts": {p: {hex(o): [v[0], v[1]] for o, v in sorted(m.items())} for p, m in model.items()}}
    write_json_atomic(path, rec)
    return rec, bad


def note_logo(unit, shas):
    """After the 'logo' stage: refresh flashed_build.json, if there is one. SHAS: {logo_x: image sha256}."""
    path = unit.p("flashed_build.json")
    rec = read_json(path, None)
    if not rec:
        return
    imgs = (rec.get("build") or {}).get("images", {})
    if any(imgs.get(n) not in (None, h) for n, h in shas.items()):
        rec.update(device_matches_build=False, build=None)       # last_attempted_build keeps its identity
    rec["parts"] = {p: {hex(o): [v[0], v[1]] for o, v in sorted(m.items())} for p, m in device_model(unit).items()}
    rec["history"] = (rec.get("history", []) + [{"time": now_iso(), "mode": "logo", "session": "logo",
                                                 "images": shas}])[-50:]
    rec["updated"] = now_iso()
    write_json_atomic(path, rec)
