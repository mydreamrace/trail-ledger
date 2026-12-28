"""One-time import of a Strava export (the zip from strava.com > Settings > My Account > Download your data).

Writes history/strava.json: one compact row per activity, so the site's records and lifetime totals can
reach back before Intervals.icu's history starts. Kept small and private on purpose: the local date only
(no time of day, no GPS, no routes), sport, distance, moving and elapsed time, climbing, and for GPS runs
the fastest time over each record distance. Names are kept only for runs that hold a top-3 time.

Best efforts are worked out from each file's own time/distance stream, the way Strava's Best Efforts are:
the fastest stretch of the run that covers the distance. GPS jumps (any step faster than 10 m/s, which no
runner manages) are cut out first, since they are what make fake records. A run that is one race distance
(up to 6% long, as GPS tends to measure races) takes the run's own clock time for that distance instead, so a
long-measured 10K race counts as its real finish time, not a GPS-shortened one. Treadmill and other runs without
GPS get no best efforts, as on Strava.

usage: python3 -I scripts/strava_import.py <export folder with activities.csv and activities/> history/strava.json
"""
import csv, gzip, io, json, math, struct, sys, xml.etree.ElementTree as ET
from pathlib import Path

TARGETS = {"1K": 1000, "5K": 5000, "10K": 10000, "Half": 21097.5, "Marathon": 42195, "50K": 50000, "100K": 100000}
FIT_EPOCH = 631065600


def read_fit(b):
    """Minimal FIT reader: returns [(unix_ts, distance_m or None, has_gps)] from record messages."""
    hdr = b[0]
    end = struct.unpack("<I", b[4:8])[0] + hdr
    i, defs, out, last_ts = hdr, {}, [], None
    while i < end and i < len(b):
        h = b[i]; i += 1
        if h & 0x80:  # compressed timestamp header
            local = (h >> 5) & 3
            off = h & 0x1F
            d = defs.get(local)
            if d is None: break
            vals = parse_fields(b, i, d)
            i += d["size"]
            if last_ts is not None:
                ts = (last_ts & ~0x1F) + off
                if off < (last_ts & 0x1F): ts += 0x20
                last_ts = ts
                if d["gnum"] == 20: out.append(rec(ts, vals))
            continue
        local = h & 0x0F
        if h & 0x40:  # definition
            dev = h & 0x20
            arch = b[i + 1]; endian = ">" if arch else "<"
            gnum = struct.unpack(endian + "H", b[i + 2:i + 4])[0]
            nf = b[i + 4]; i += 5
            fields = []; size = 0
            for _ in range(nf):
                num, sz, bt = b[i], b[i + 1], b[i + 2]; i += 3
                fields.append((num, sz, bt, size)); size += sz
            if dev:
                nd = b[i]; i += 1
                for _ in range(nd):
                    size += b[i + 1]; i += 3
            defs[local] = {"gnum": gnum, "fields": fields, "size": size, "endian": endian}
        else:
            d = defs.get(local)
            if d is None: break
            vals = parse_fields(b, i, d)
            i += d["size"]
            if 253 in vals and vals[253] is not None:
                last_ts = vals[253]
            if d["gnum"] == 20 and last_ts is not None:
                out.append(rec(last_ts, vals))
    return out


def parse_fields(b, i, d):
    vals = {}
    e = d["endian"]
    for num, sz, bt, off in d["fields"]:
        if num not in (253, 5, 0, 1): continue
        raw = b[i + off:i + off + sz]
        base = bt & 0x1F
        if num in (253, 5) and sz == 4:
            v = struct.unpack(e + "I", raw)[0]; vals[num] = None if v == 0xFFFFFFFF else v
        elif num in (0, 1) and sz == 4:
            v = struct.unpack(e + "i", raw)[0]; vals[num] = None if v == 0x7FFFFFFF else v
    return vals


def rec(ts, vals):
    dist = vals.get(5)
    return (ts + FIT_EPOCH, dist / 100.0 if dist is not None else None, vals.get(0) is not None)


def hav(a, b):
    R = 6371008.8
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def read_xml(b):
    """GPX/TCX: returns [(ts, distance, has_gps)], using TCX DistanceMeters when present, else summed GPS."""
    from datetime import datetime
    root = ET.fromstring(b)
    def iso(s):
        s = s.strip().replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    pts = []
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag == "Trackpoint":
            t = d = la = lo = None
            for c in el.iter():
                ct = c.tag.split("}")[-1]
                if ct == "Time": t = iso(c.text)
                elif ct == "DistanceMeters": d = float(c.text)
                elif ct == "LatitudeDegrees": la = float(c.text)
                elif ct == "LongitudeDegrees": lo = float(c.text)
            if t is not None: pts.append((t, d, (la, lo) if la is not None else None))
        elif tag == "trkpt":
            t = None
            for c in el:
                if c.tag.split("}")[-1] == "time": t = iso(c.text)
            if t is not None: pts.append((t, None, (float(el.get("lat")), float(el.get("lon")))))
    out, cum, prev = [], 0.0, None
    for t, d, g in pts:
        if d is None and g is not None:
            if prev is not None: cum += hav(prev, g)
            prev = g; d = cum
        out.append((t, d, g is not None))
    return out


MAX_SPEED = 10.0  # m/s; faster than any human between two points, so a GPS jump


def best_efforts(stream):
    s = [(t, d) for t, d, _ in stream if d is not None]
    s.sort()
    clean, cut, prev = [], 0.0, None
    for t, d in s:  # distance must not go backwards; GPS jumps are cut out of the distance
        if prev is not None:
            if d < prev[1] or t <= prev[0]: continue
            if (d - prev[1]) / (t - prev[0]) > MAX_SPEED: cut += d - prev[1]
        prev = (t, d)
        clean.append((t, d - cut))
    res = {}
    for name, target in TARGETS.items():
        if not clean or clean[-1][1] - clean[0][1] < target: continue
        best, j = None, 0
        for k in range(len(clean)):
            while j < k and clean[k][1] - clean[j + 1][1] >= target: j += 1
            if clean[k][1] - clean[j][1] >= target:
                dt = clean[k][0] - clean[j][0]
                # scale the overshoot back to the exact distance
                over = clean[k][1] - clean[j][1]
                dt = dt * target / over if over > 0 else dt
                if best is None or dt < best: best = dt
        if best: res[name] = round(best, 1)
    # GPS-jump check: fastest 200 m in the run
    fast, j = None, 0
    for k in range(len(clean)):
        while j < k and clean[k][1] - clean[j + 1][1] >= 200: j += 1
        if clean[k][1] - clean[j][1] >= 200 and clean[k][0] > clean[j][0]:
            v = (clean[k][1] - clean[j][1]) / (clean[k][0] - clean[j][0])
            if fast is None or v > fast: fast = v
    return res, fast, (clean[-1][1] - clean[0][1]) if clean else 0


CATS = {"Run": "run", "Ride": "ride", "Virtual Ride": "ride", "E-Bike Ride": "ride", "Swim": "swim"}


def main():
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Vancouver")
    export, outp = Path(sys.argv[1]), Path(sys.argv[2])
    rows = list(csv.DictReader(open(export / "activities.csv", encoding="utf-8-sig")))
    num = lambda x: float(x) if x else 0.0
    out = []
    for r in rows:
        when = datetime.strptime(r["Activity Date"], "%b %d, %Y, %I:%M:%S %p").replace(tzinfo=timezone.utc).astimezone(tz)
        a = {"date": when.date().isoformat(), "type": r["Activity Type"].replace(" ", ""),
             "cat": CATS.get(r["Activity Type"], "other"),
             "dist_m": round(num(r["Distance"])), "moving_s": round(num(r["Moving Time"])),
             "elapsed_s": round(num(r["Elapsed Time"])), "elev_m": round(num(r["Elevation Gain"])),
             "_name": r["Activity Name"].strip()}
        fn = r["Filename"].strip()
        if a["cat"] == "run" and fn and (export / fn).exists():
            try:
                b = (export / fn).read_bytes()
                if fn.endswith(".gz"): b = gzip.decompress(b)
                name = fn[:-3] if fn.endswith(".gz") else fn
                st = read_fit(b) if name.endswith(".fit") else read_xml(b.strip()) if name.endswith((".gpx", ".tcx")) else []
                if any(g for _, _, g in st):
                    eff, _, _ = best_efforts(st)
                    for k, target in TARGETS.items():
                        # also when the stream lost distance (a tunnel, a GPS gap): the clock still counts
                        if target <= a["dist_m"] <= target * 1.06 and a["elapsed_s"]:
                            eff[k] = max(eff.get(k, 0), float(a["elapsed_s"]))
                    if eff: a["efforts"] = eff
            except Exception as e:
                print("skipped", fn, type(e).__name__)
        out.append(a)
    # names only for runs that hold a top-3 time, or the longest/biggest days
    keep = set()
    for k in TARGETS:
        for a in sorted((a for a in out if a.get("efforts", {}).get(k)), key=lambda a: a["efforts"][k])[:3]:
            keep.add(id(a))
    for key, cat in (("dist_m", "run"), ("elev_m", None), ("dist_m", "ride"), ("dist_m", "swim")):
        for a in sorted((a for a in out if cat is None or a["cat"] == cat), key=lambda a: -a[key])[:3]:
            keep.add(id(a))
    for a in out:
        n = a.pop("_name")
        if id(a) in keep:
            import re
            a["name"] = re.sub(r"^\d{2}/\d{2}/\d{4}\s*", "", n).strip() or n
    out.sort(key=lambda a: a["date"])
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps({"source": "strava export", "to": out[-1]["date"], "activities": out}, separators=(",", ":")))
    print(f"{len(out)} activities, {sum(1 for a in out if 'efforts' in a)} runs with best efforts -> {outp}")


main()
