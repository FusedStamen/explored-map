#!/usr/bin/env python3
"""
explored_update.py (v2) - ONE script that scans your WiGLE vault, thins the drives, and updates the
explored map data. Run it after you download new files into the vault.

Python 3 standard library only. Works on Windows, Mac and Linux. It never modifies your vault files.

WHAT ONE RUN DOES (only for files it has not seen before)
  1. SCAN   reads every .csv / .csv.gz under the folder(s) you give it (subfolders included).
  2. FILTER drops airborne rows (altitude), poor-GPS rows, 0,0 positions, lone GPS jumps, and flights.
  3. SPLIT  cuts each file into separate drives where the device was silent for a long time AND moved.
            A pause at one place (gas stop, parked) stays inside the same drive.
  4. THIN   writes each drive as a small WigleWifi-1.6 CSV, keeping one row per type (WIFI, BLE...) for
            every --min-dist meters of travel. Same layout as the old splitter output.
            A drive is only written if it adds at least --min-new new ~500 m coverage cells.
  5. MAP    snaps every kept position to a ~30 m cell, fills the gaps between points so roads are
            continuous, and merges it all into one saved cell set that the web page draws.
  The map always gets every drive. --min-new only decides which drives also get a thinned CSV copy.

TYPICAL USE (Windows):
  py explored_update.py "E:\\TECH_PROJECTS\\Wardriving_Tools\\WiGLE-Vault-Windows-v1.1.0\\vault"
  Mac/Linux:  python3 explored_update.py /path/to/vault
  Put index.html (the map page) in the same folder as this script. It is copied into the site folder.

OUTPUT (all in one folder, default <Desktop>/explored_data) - this folder is what you move to the Pi5:
  explored_report.txt   <- read this first; share it if you ask for help
  explored_history.txt  one line per run
  site/                 the web app: index.html + cells.bin + meta.json (serve this folder)
  thin/                 the thinned drive CSVs + drives_index.csv (your coverage archive)
  cells.bin             master cell set, manifest.json = which vault files are done. Back these up.
  The last lines the script prints show the exact paths.

MOVING IT TO THE PI5 (scp is built into Windows 10/11, Mac and Linux):
  --push pi@pi5:/srv/explored/          copies site/ files (the map) to the Pi after the update
  --push-thin pi@pi5:/srv/explored_thin/  copies the thin/ folder too (optional archive)

OPTIONS
  --data DIR        where to keep everything (default <Desktop>/explored_data)
  --site DIR        web app folder (default <data>/site)       --thin-dir DIR  thin folder (default <data>/thin)
  --no-thin         map only, do not write thinned CSV copies
  --min-new N       a drive needs N new ~500 m cells to get a thinned copy (default 10, 0 = keep all)
  --gap S           silence in seconds that can end a drive (default 600)
  --min-dist M      meters between kept rows of the same type (default 10)
  --fill-km N       fill gaps between points up to N km (default 3)
  --max-alt N       drop rows above N meters altitude (default 3000)
  --max-acc N       drop rows with GPS accuracy worse than N meters (default 100)
  --rebuild         ignore the manifest and saved cells, redo everything (delete the thin folder first
                    for a clean slate)
  --dry-run         list what would be processed and exit
"""
import argparse
import array
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import shutil
import subprocess
import sys
import time

LEVEL = 20                      # cells are Web Mercator tiles at zoom 20 (about 29 m at 40 N)
N = 1 << LEVEL
COARSE_SHIFT = 4                # zoom-16 cells (about 500 m) are used for the --min-new test
MAX_SPEED = 70.0                # m/s (252 km/h); anything faster is treated as a jump
MAX_LINK_S = 600                # do not connect points more than 10 minutes apart...
HOLD_M = 100.0                  # ...unless they are within this distance (a pause at one place)
MAX_LINK_M = 15000
STEP_M = 12.0                   # interpolation step along a segment
SPLIT_MOVED_M = 500.0           # a long silence only ends a drive if the device also moved this far
SPLIT_HARD_S = 7200             # ...or if the silence is longer than this
VERSION = 2

LAT_NAMES = ("currentlatitude", "latitude", "lat")
LON_NAMES = ("currentlongitude", "longitude", "lon", "lng")
TIME_NAMES = ("firstseen", "time", "timestamp", "seen")
ALT_NAMES = ("altitudemeters", "altitude", "alt")
ACC_NAMES = ("accuracymeters", "accuracy", "acc")
TYPE_NAMES = ("type",)


def log(msg=""):
    print(msg, flush=True)


def cell_of(lat, lon):
    lat = max(-85.0511, min(85.0511, lat))
    x = (lon + 180.0) / 360.0 * N
    s = math.sin(math.radians(lat))
    y = (0.5 - math.log((1.0 + s) / (1.0 - s)) / (4.0 * math.pi)) * N
    xi, yi = int(x), int(y)
    xi = 0 if xi < 0 else (N - 1 if xi >= N else xi)
    yi = 0 if yi < 0 else (N - 1 if yi >= N else yi)
    return (xi << LEVEL) | yi


def coarse_of(key):
    return (((key >> LEVEL) >> COARSE_SHIFT) << 16) | ((key & (N - 1)) >> COARSE_SHIFT)


def dist_m(lat1, lon1, lat2, lon2):
    dy = (lat2 - lat1) * 110540.0
    dx = (lon2 - lon1) * 111320.0 * math.cos(math.radians((lat1 + lat2) * 0.5))
    return math.hypot(dx, dy)


def parse_time(s):
    """Seconds as a float, or None. Handles 'YYYY-MM-DD HH:MM:SS', ISO 'T', and epoch s/ms."""
    s = s.strip()
    if not s:
        return None
    try:
        if len(s) >= 19 and s[4] == "-" and s[7] == "-":
            y, mo, d = int(s[0:4]), int(s[5:7]), int(s[8:10])
            h, mi, se = int(s[11:13]), int(s[14:16]), int(s[17:19])
            return dt.date(y, mo, d).toordinal() * 86400.0 + h * 3600 + mi * 60 + se
        v = float(s)
        if v > 1e11:
            v /= 1000.0
        return v
    except Exception:
        return None


def to_utc(t):
    if t < 1e10:                       # epoch seconds
        return dt.datetime(1970, 1, 1) + dt.timedelta(seconds=t)
    return dt.datetime(1, 1, 1) + dt.timedelta(seconds=t - 86400.0)


def open_text(path):
    if path.lower().endswith(".gz"):
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", errors="replace", newline="")
    return open(path, "r", encoding="utf-8", errors="replace", newline="")


def find_col(header, names):
    low = [h.strip().lower() for h in header]
    for n in names:
        if n in low:
            return low.index(n)
    return -1


def read_rows(path, max_alt, max_acc):
    """Return (pre_row, header, rows, stats). rows = [(t, lat, lon, type, original_row_list)]."""
    st = {"rows": 0, "bad": 0, "airborne": 0, "poor_gps": 0}
    rows = []
    with open_text(path) as f:
        first = f.readline()
        if not first:
            raise ValueError("empty file")
        pre = None
        if first.lower().startswith("wiglewifi"):
            pre = next(csv.reader([first]))
            header_line = f.readline()
        else:
            header_line = first
        header = next(csv.reader([header_line]), None)
        if not header:
            raise ValueError("no header row")
        ilat, ilon = find_col(header, LAT_NAMES), find_col(header, LON_NAMES)
        if ilat < 0 or ilon < 0:
            raise ValueError("no latitude/longitude columns")
        itime, ialt = find_col(header, TIME_NAMES), find_col(header, ALT_NAMES)
        iacc, ity = find_col(header, ACC_NAMES), find_col(header, TYPE_NAMES)
        need = max(ilat, ilon, itime, ialt, iacc, ity)
        last_ts, last_t = None, None
        for row in csv.reader(f):
            st["rows"] += 1
            if len(row) <= need:
                st["bad"] += 1
                continue
            try:
                lat, lon = float(row[ilat]), float(row[ilon])
            except ValueError:
                st["bad"] += 1
                continue
            if (lat == 0.0 and lon == 0.0) or abs(lat) > 90 or abs(lon) > 180:
                st["bad"] += 1
                continue
            if ialt >= 0 and row[ialt]:
                try:
                    if float(row[ialt]) > max_alt:
                        st["airborne"] += 1
                        continue
                except ValueError:
                    pass
            if iacc >= 0 and row[iacc]:
                try:
                    if float(row[iacc]) > max_acc:
                        st["poor_gps"] += 1
                        continue
                except ValueError:
                    pass
            if itime >= 0:
                ts = row[itime]
                if ts != last_ts:
                    last_ts, last_t = ts, parse_time(ts)
                t = last_t
            else:
                t = None
            rows.append((t, lat, lon, row[ity] if ity >= 0 else "?", row))
    return pre, header, rows, st


def group_rows(rows):
    """Merge consecutive rows at the exact same position into one group [t, lat, lon, rows]."""
    groups, cur = [], None
    for r in rows:
        if cur is not None and r[1] == cur[1] and r[2] == cur[2]:
            cur[3].append(r)
        else:
            cur = [r[0], r[1], r[2], [r]]
            groups.append(cur)
    return groups


def split_groups(groups, gap_s):
    """Cut into drives. A silence longer than gap_s ends a drive only if the device also moved a
    real distance, or the silence is very long. A pause at one place stays in the same drive."""
    drives, cur = [], []
    for g in groups:
        if cur:
            pg = cur[-1]
            t_prev = pg[3][-1][0]
            if g[0] is not None and t_prev is not None:
                dtt = g[0] - t_prev
                if dtt > gap_s and (dtt > SPLIT_HARD_S or dist_m(pg[1], pg[2], g[1], g[2]) > SPLIT_MOVED_M):
                    drives.append(cur)
                    cur = []
        cur.append(g)
    if cur:
        drives.append(cur)
    return drives


def link_ok(la, lo, ta, lb, ob, tb):
    d = dist_m(la, lo, lb, ob)
    if d <= HOLD_M:
        return True, d
    if d > MAX_LINK_M:
        return False, d
    if ta is not None and tb is not None:
        dtt = tb - ta
        if dtt > MAX_LINK_S or d / max(dtt, 1.0) > MAX_SPEED:
            return False, d
    return True, d


def fill(la, lo, lb, ob, d, fill_m, cells):
    """Add the end cell and the cells along the straight line between two points.
    Returns True if the gap was too long to fill."""
    cells.add(cell_of(lb, ob))
    if d > fill_m:
        return True
    if d >= STEP_M:
        n = int(d / STEP_M)
        dla, dlo = lb - la, ob - lo
        for i in range(1, n):
            f = i / n
            cells.add(cell_of(la + dla * f, lo + dlo * f))
    return False


def clean_groups(groups, fill_m, cells):
    """Drop lone GPS jumps, fill cells along the path. Returns (accepted_groups, stats)."""
    st = {"glitch": 0, "unfilled": 0}
    acc, last, pend = [], None, None
    for g in groups:
        if last is None:
            last = g
            acc.append(g)
            cells.add(cell_of(g[1], g[2]))
            continue
        ok, d = link_ok(last[1], last[2], last[3][-1][0], g[1], g[2], g[0])
        if ok:
            if pend is not None:
                st["glitch"] += 1
                pend = None
            if fill(last[1], last[2], g[1], g[2], d, fill_m, cells):
                st["unfilled"] += 1
            acc.append(g)
            last = g
        elif pend is None:
            pend = g
        else:
            ok2, d2 = link_ok(pend[1], pend[2], pend[3][-1][0], g[1], g[2], g[0])
            if ok2:
                acc.append(pend)
                cells.add(cell_of(pend[1], pend[2]))
                if fill(pend[1], pend[2], g[1], g[2], d2, fill_m, cells):
                    st["unfilled"] += 1
                acc.append(g)
                last = g
                pend = None
            else:
                st["glitch"] += 1
                pend = g
    if pend is not None:
        st["glitch"] += 1
    return acc, st


def thin_rows(acc, min_dist):
    """Keep one row per type for every min_dist meters of travel."""
    kept, last = [], {}
    for g in acc:
        for r in g[3]:
            l = last.get(r[3])
            if l is not None and dist_m(l[0], l[1], r[1], r[2]) < min_dist:
                continue
            last[r[3]] = (r[1], r[2])
            kept.append(r)
    return kept


def load_cells(path):
    cells = set()
    if os.path.isfile(path):
        a = array.array("I")
        with open(path, "rb") as f:
            a.frombytes(f.read())
        if sys.byteorder == "big":
            a.byteswap()
        for i in range(0, len(a) - 1, 2):
            cells.add((a[i] << LEVEL) | a[i + 1])
    return cells


def save_cells(path, cells):
    keys = sorted(cells)
    a = array.array("I")
    mask = N - 1
    for k in keys:
        a.append(k >> LEVEL)
        a.append(k & mask)
    if sys.byteorder == "big":
        a.byteswap()
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(a.tobytes())
    os.replace(tmp, path)
    return keys


def cell_lat(y):
    return math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 0.5) / N))))


def cell_lon(x):
    return (x + 0.5) / N * 360.0 - 180.0


def default_data_dir():
    desk = os.path.join(os.path.expanduser("~"), "Desktop")
    return os.path.join(desk if os.path.isdir(desk) else os.getcwd(), "explored_data")


def dir_size(path):
    tot = 0
    for dp, dn, fn in os.walk(path):
        for n in fn:
            try:
                tot += os.path.getsize(os.path.join(dp, n))
            except OSError:
                pass
    return tot


def main():
    ap = argparse.ArgumentParser(description="Scan the WiGLE vault, thin drives, and update the explored map data.")
    ap.add_argument("vault", nargs="+", help="folder(s) or file(s) with .csv / .csv.gz drives (subfolders searched)")
    ap.add_argument("--data", default=None)
    ap.add_argument("--site", default=None)
    ap.add_argument("--thin-dir", default=None)
    ap.add_argument("--no-thin", action="store_true")
    ap.add_argument("--min-new", type=int, default=10)
    ap.add_argument("--gap", type=float, default=600.0)
    ap.add_argument("--min-dist", type=float, default=10.0)
    ap.add_argument("--push", default=None, help="scp target for the site files, e.g. pi@pi5:/srv/explored/")
    ap.add_argument("--push-thin", default=None, help="scp target for the thin folder")
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--fill-km", type=float, default=3.0)
    ap.add_argument("--max-alt", type=float, default=3000.0)
    ap.add_argument("--max-acc", type=float, default=100.0)
    args = ap.parse_args()

    data_dir = os.path.abspath(args.data or default_data_dir())
    site_dir = os.path.abspath(args.site or os.path.join(data_dir, "site"))
    thin_dir = os.path.abspath(args.thin_dir or os.path.join(data_dir, "thin"))
    fill_m = args.fill_km * 1000.0
    t_start = time.time()

    files, other_ext = [], {}
    for root in args.vault:
        if os.path.isfile(root):
            files.append(root)
            continue
        if not os.path.isdir(root):
            log("Not found: %s" % root)
            continue
        for dp, dn, fn in os.walk(root):
            dn.sort()
            for name in fn:
                low = name.lower()
                if low.endswith(".csv") or low.endswith(".csv.gz"):
                    files.append(os.path.join(dp, name))
                else:
                    ext = os.path.splitext(low)[1] or "(none)"
                    other_ext[ext] = other_ext.get(ext, 0) + 1
    files.sort(key=lambda p: (os.path.basename(p), p))
    if not files:
        log("No .csv or .csv.gz files found in: %s" % ", ".join(args.vault))
        return 2

    manifest_path = os.path.join(data_dir, "manifest.json")
    cells_path = os.path.join(data_dir, "cells.bin")
    manifest = {"version": VERSION, "files": {}, "last": None}
    if not args.rebuild and os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                m = json.load(f)
            if m.get("version") == VERSION:
                manifest = m
        except Exception:
            log("manifest.json unreadable, starting a fresh manifest")
    cells = set() if args.rebuild else load_cells(cells_path)
    coarse = {coarse_of(k) for k in cells}
    if not manifest["files"] and cells and not args.rebuild:
        log("cells.bin exists but the manifest is empty; every file will be re-read (cells are only added, never lost)")

    def fkey(p):
        return "%s|%d" % (os.path.basename(p), os.path.getsize(p))

    todo = [p for p in files if fkey(p) not in manifest["files"]]
    already = len(files) - len(todo)
    log("Found %d drive files: %d new, %d already processed. Cells saved so far: %d" % (len(files), len(todo), already, len(cells)))
    if args.dry_run:
        for p in todo[:200]:
            log("  would process: %s" % p)
        if len(todo) > 200:
            log("  ... and %d more" % (len(todo) - 200))
        return 0

    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(site_dir, exist_ok=True)
    index_path = os.path.join(thin_dir, "drives_index.csv")
    index_file = index_writer = None
    if not args.no_thin:
        os.makedirs(thin_dir, exist_ok=True)
        fresh = args.rebuild or not os.path.isfile(index_path) or os.path.getsize(index_path) == 0
        index_file = open(index_path, "w" if args.rebuild else "a", newline="", encoding="utf-8")
        index_writer = csv.writer(index_file, lineterminator="\n")
        if fresh:
            index_writer.writerow(["file", "start_utc", "minutes", "rows", "km", "start_lat", "start_lon", "source", "new_cells_500m"])

    before_total = len(cells)
    skipped, results = [], []
    T = {"rows": 0, "air": 0, "poor": 0, "glitch": 0, "unfilled": 0, "drives": 0, "written": 0,
         "tiny": 0, "flight": 0, "lowvalue": 0, "rows_out": 0}
    for i, p in enumerate(todo, 1):
        name = os.path.basename(p)
        try:
            pre, header, rows, rs = read_rows(p, args.max_alt, args.max_acc)
        except Exception as e:
            skipped.append((p, str(e)))
            log("[%d/%d] SKIPPED %s (%s)" % (i, len(todo), name, e))
            continue
        if rows and all(r[0] is not None for r in rows):
            rows.sort(key=lambda r: r[0])
        drives = split_groups(group_rows(rows), args.gap)
        b = len(cells)
        f_written = f_rows_out = 0
        for n, dg in enumerate(drives, 1):
            T["drives"] += 1
            dcells = set()
            acc, cs = clean_groups(dg, fill_m, dcells)
            T["glitch"] += cs["glitch"]
            T["unfilled"] += cs["unfilled"]
            if len(dg) >= 20 and cs["glitch"] / float(len(dg)) > 0.4:
                T["flight"] += 1                        # mostly impossible jumps: a flight or bad GPS
                continue
            new_coarse = {coarse_of(k) for k in dcells} - coarse
            cells.update(dcells)
            coarse.update(new_coarse)
            if args.no_thin:
                continue
            kept = thin_rows(acc, args.min_dist)
            pts = [(r[1], r[2]) for r in kept]
            km = 0.0
            for a, c in zip(pts, pts[1:]):
                dd = dist_m(a[0], a[1], c[0], c[1])
                if dd < 2000:
                    km += dd / 1000.0
            if len(kept) < 20 or km < 0.3:
                T["tiny"] += 1
                continue
            if len(new_coarse) < args.min_new:
                T["lowvalue"] += 1
                continue
            t0, t1 = kept[0][0], kept[-1][0]
            if t0 is not None:
                fn = "Drive_%s_%s_%d.csv" % (to_utc(t0).strftime("%Y-%m-%d_%H_%M"), name.split(".")[0], n)
                start = to_utc(t0).strftime("%Y-%m-%d %H:%M")
                mins = round((t1 - t0) / 60.0, 1)
            else:
                fn = "Drive_notime_%s_%d.csv" % (name.split(".")[0], n)
                start, mins = "", ""
            with open(os.path.join(thin_dir, fn), "w", newline="", encoding="utf-8") as o:
                w = csv.writer(o, lineterminator="\n")
                if pre:
                    w.writerow(pre)
                w.writerow(header)
                for r in kept:
                    w.writerow(r[4])
            index_writer.writerow([fn, start, mins, len(kept), round(km, 1), round(pts[0][0], 5), round(pts[0][1], 5), name, len(new_coarse)])
            f_written += 1
            f_rows_out += len(kept)
        added = len(cells) - b
        T["rows"] += rs["rows"]
        T["air"] += rs["airborne"]
        T["poor"] += rs["poor_gps"]
        T["written"] += f_written
        T["rows_out"] += f_rows_out
        last_t = max((g[3][-1][0] for d in drives for g in d if g[3][-1][0] is not None), default=None)
        if last_t is not None:
            if manifest["last"] is None or last_t > manifest["last"]["t"]:
                lp = None
                for d in drives:
                    for g in d:
                        if g[3][-1][0] == last_t:
                            lp = g
                if lp:
                    manifest["last"] = {"t": last_t, "lat": lp[1], "lon": lp[2], "file": name}
        manifest["files"][fkey(p)] = {"rows": rs["rows"], "drives": len(drives), "thin_drives": f_written,
                                      "new_cells": added, "when": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}
        results.append((added, name, rs["rows"], len(drives), f_written))
        log("[%d/%d] %s rows=%d drives=%d thin_written=%d +%d cells" % (i, len(todo), name, rs["rows"], len(drives), f_written, added))
        if i % 25 == 0:
            if index_file:
                index_file.flush()
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            save_cells(cells_path, cells)
    if index_file:
        index_file.close()

    keys = save_cells(cells_path, cells)
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f)

    area = 0.0
    minx = miny = N
    maxx = maxy = 0
    unit = 40075016.7 / N
    for k in keys:
        x, y = k >> LEVEL, k & (N - 1)
        minx, maxx = min(minx, x), max(maxx, x)
        miny, maxy = min(miny, y), max(maxy, y)
        area += (unit * math.cos(math.radians(cell_lat(y)))) ** 2
    area_km2 = area / 1e6
    meta = {"version": VERSION, "level": LEVEL, "count": len(keys), "area_km2": round(area_km2, 1),
            "bbox": [cell_lon(minx), cell_lat(maxy), cell_lon(maxx + 1), cell_lat(miny - 1)] if keys else None,
            "updated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "last": [manifest["last"]["lat"], manifest["last"]["lon"]] if manifest.get("last") else None,
            "files": len(manifest["files"])}
    with open(os.path.join(site_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    shutil.copyfile(cells_path, os.path.join(site_dir, "cells.bin"))
    page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.isfile(page):
        shutil.copyfile(page, os.path.join(site_dir, "index.html"))
    else:
        log("NOTE: index.html is not next to this script, so it was not copied into the site folder.")

    elapsed = time.time() - t_start
    L = ["explored_update v%d report  %s  (%.0f s)" % (VERSION, dt.datetime.now().strftime("%Y-%m-%d %H:%M"), elapsed),
         "vault: %s" % "; ".join(args.vault),
         "files found=%d  already processed=%d  processed now=%d  skipped=%d" % (len(files), already, len(results), len(skipped)),
         "rows read=%d  dropped: airborne=%d poor-GPS=%d  GPS-glitch groups=%d  gaps too long to fill=%d" % (T["rows"], T["air"], T["poor"], T["glitch"], T["unfilled"]),
         "settings: gap=%ds  min-dist=%dm  min-new=%d cells  fill<=%.1f km" % (args.gap, args.min_dist, args.min_new, args.fill_km)]
    if args.no_thin:
        L.append("drives found=%d  flight-like skipped=%d   (thinned copies disabled)" % (T["drives"], T["flight"]))
    else:
        L.append("drives found=%d  thinned copies written=%d (rows out=%d)  skipped: tiny=%d flight-like=%d low-value(<%d new cells)=%d" % (
            T["drives"], T["written"], T["rows_out"], T["tiny"], T["flight"], args.min_new, T["lowvalue"]))
        L.append("thin folder: %s  (%.1f MB)" % (thin_dir, dir_size(thin_dir) / 1e6))
    L.append("map cells: before=%d  after=%d  new=%d  (cell ~30 m)   explored area ~ %.1f km2   cells.bin = %.2f MB" % (
        before_total, len(keys), len(keys) - before_total, area_km2, os.path.getsize(cells_path) / 1e6))
    if other_ext:
        L.append("other file types in the vault (ignored): " + ", ".join("%s x%d" % kv for kv in sorted(other_ext.items())))
    if results:
        L.append("")
        L.append("top files by new map cells this run:")
        for added, name, rows_, nd, nw in sorted(results, reverse=True)[:15]:
            L.append("  +%-6d %s (%d rows, %d drives, %d thinned)" % (added, name, rows_, nd, nw))
        L.append("files that added 0 new cells: %d" % sum(1 for r in results if r[0] == 0))
    if skipped:
        L.append("")
        L.append("skipped files (not readable as WiGLE-style CSV):")
        for p, why in skipped[:100]:
            L.append("  %s  (%s)" % (p, why))
    report = "\n".join(L) + "\n"
    with open(os.path.join(data_dir, "explored_report.txt"), "w", encoding="utf-8") as f:
        f.write(report)
    with open(os.path.join(data_dir, "explored_history.txt"), "a", encoding="utf-8") as f:
        f.write("%s files=%d drives=%d thin=%d new_cells=%d total=%d area_km2=%.1f\n" % (
            meta["updated"], len(results), T["drives"], T["written"], len(keys) - before_total, len(keys), area_km2))
    log("")
    log(report)

    def scp(paths, target, what, recursive=False):
        cmd = ["scp", "-q"] + (["-r"] if recursive else []) + paths + [target]
        log("Pushing %s to %s ..." % (what, target))
        try:
            r = subprocess.run(cmd)
            log("push OK" if r.returncode == 0 else "push FAILED (scp exit code %d)" % r.returncode)
        except FileNotFoundError:
            log("push FAILED: scp not found on this computer")

    if args.push:
        scp([os.path.join(site_dir, n) for n in ("cells.bin", "meta.json", "index.html") if os.path.isfile(os.path.join(site_dir, n))], args.push, "the map files")
    if args.push_thin and not args.no_thin:
        scp([thin_dir], args.push_thin, "the thin folder", recursive=True)

    log("Report:      %s" % os.path.join(data_dir, "explored_report.txt"))
    log("Map folder:  %s   (serve this on the Pi5)" % site_dir)
    if not args.no_thin:
        log("Thin folder: %s" % thin_dir)
    log("Master data: %s and manifest.json   (back these up)" % cells_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
