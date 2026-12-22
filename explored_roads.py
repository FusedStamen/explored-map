#!/usr/bin/env python3
"""
explored_roads.py (v3 test) - road-snapped "explored" map, Biscuit style.

Instead of lighting ~30 m cells, this snaps your GPS points onto OpenStreetMap roads and lights ONLY
the road segments you actually drove. Gaps are never bridged with straight lines: two snapped points
are only joined when there is a short real road route between them (small detour, short time gap,
short distance). Anything longer stays dark (your Mass Ave case).

It is a SEPARATE test pipeline. It does not touch explored_update.py, your cells, or the Pi.

NEEDS (once):   py -m pip install osmium numpy scipy
ROAD DATA (automatic): with no --pbf, the script works out which ~5 km tiles your GPS points are in, downloads
                only those roads from the free Overpass (OpenStreetMap) servers, and saves every tile in
                <data>/road_tiles, so each place is downloaded once, worldwide. The first full run takes a while
                (about 1-2 seconds per new tile); later runs only download tiles for new places.
                If a download fails, that file is simply retried next run. Optional: --pbf FILE uses a Geofabrik
                state/country file instead (repeat for more); --no-download uses only tiles already saved.

RUN (Windows):
  py explored_roads.py "E:\\TECH_PROJECTS\\Wardriving_Tools\\WiGLE-Vault-Windows-v1.1.0\\vault"
  - the arguments are vault folder(s) / files. Biscuit .gpx files and CSVs with lat/lon work too.
  - add --limit 300 to test on only the first 300 files.
  - a new file for the map: put it in the vault folder (or any folder you pass) and run again.
    Only GPS is used (time, lat, lon). No thinning step is needed; points are thinned internally.

OUTPUT (default <Desktop>/explored_roads_data):
  roads_report.txt     read this first
  site/                the test web page: index.html + roads.bin + meta.json (+ cells.bin if found)
  lit_segments.npy     master state (all lit road segments), roads_manifest.json = files done. Back up.

VIEW IT LOCALLY (no Pi, no login):
  cd to the site folder, then:  py -m http.server 8099
  open http://localhost:8099   (your live map is untouched)

OPTIONS
  --pbf FILE          use a .osm.pbf road file instead of automatic tile downloads (repeatable)        --data DIR   output folder
  --snap-m N          max distance from a road to count as on it (default 25)
  --fill-m N          longest gap that may be joined along a road (default 2000)
  --fill-s N          longest time gap that may be joined (default 180 s)
  --detour X          route may be at most X * straight distance + 100 m (default 1.5)
  --spur-m N          hide dead-end stubs shorter than N m from the drawn map, e.g. junction nubs (default 60, 0 = show all)
  --cells FILE        old cells.bin to show for comparison (default: <Desktop>/explored_data/cells.bin)
  --reprocess         re-read every file but KEEP the saved state (use this when you add another state's .osm.pbf)
  (CSV files are reduced to GPS-only once and cached in <data>/gps_cache, so reruns are fast)
  --overpass          get tiles from the Overpass servers instead of region files (slow: only for a handful of tiles)
  --keep-pbf          keep the downloaded region files in <data>/regions instead of deleting them after use
  --plan              scan ALL files, write tile_plan.txt (how many road tiles you need, where, rough time) and exit
  --workers N         parallel road downloads (default 2; the free servers allow about 2)
  --test-overpass     check that road downloads work on this PC (one small tile), then exit
  --rebuild           forget the saved state and redo every file
  --limit N           only process the first N new files
"""
import argparse
import array
import csv
import datetime as dt
import heapq
import json
import math
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import numpy as np
    from scipy.spatial import cKDTree
except ImportError:
    print("Missing numpy/scipy. Run:  py -m pip install osmium numpy scipy")
    sys.exit(2)
try:
    import explored_update as EU
except ImportError:
    print("explored_update.py must be in the same folder as this script.")
    sys.exit(2)

VERSION = 3
SAMPLE_M = 15.0          # spacing of the snapping sample points along every road
THIN_M = 8.0             # keep a GPS point only every ~8 m of travel
SWITCH_PENALTY_M = 12.0  # prefer staying on the connected road over jumping to a close parallel one
MAX_SEARCH_NODES = 6000
SKIP_HIGHWAY = {"footway", "path", "cycleway", "steps", "pedestrian", "bridleway", "corridor", "platform",
                "construction", "proposed", "raceway", "bus_guideway", "elevator", "escape", "via_ferrata"}


def npz_read(path):
    """Read a .npz completely and close the file right away (Windows will not replace a file that is still open)."""
    with np.load(path) as z:
        return {k: z[k] for k in z.files}


def safe_replace(src, dst):
    """os.replace with retries: on Windows an antivirus or indexer can hold a file for a moment."""
    for attempt in range(40):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.5)


def log(msg):
    print(msg, flush=True)


# ----------------------------------------------------------------------------- roads from OSM
def load_roads(pbfs):
    """Return dict with node lat/lon (deg) and edges (a,b node idx) from the .osm.pbf files."""
    import osmium
    refs = array.array("q")
    lats = array.array("d")
    lons = array.array("d")
    wstart = array.array("q")      # index into refs where each way starts
    nways = 0
    t0 = time.time()
    for path in pbfs:
        log("Reading roads from %s (this takes a few minutes for a whole state) ..." % path)
        fp = osmium.FileProcessor(path).with_locations().with_filter(osmium.filter.KeyFilter("highway"))
        for o in fp:
            if not o.is_way():
                continue
            hw = o.tags.get("highway")
            if hw is None or hw in SKIP_HIGHWAY:
                continue
            if o.tags.get("area") == "yes":
                continue
            pts = []
            for n in o.nodes:
                if n.location.valid():
                    pts.append((n.ref, n.lat, n.lon))
            if len(pts) < 2:
                continue
            wstart.append(len(refs))
            for r, la, lo in pts:
                refs.append(r)
                lats.append(la)
                lons.append(lo)
            nways += 1
            if nways % 200000 == 0:
                log("  %d ways ..." % nways)
    wstart.append(len(refs))
    log("  %d road ways, %d node references (%.0f s)" % (nways, len(refs), time.time() - t0))
    return roads_from_arrays(np.frombuffer(refs, dtype=np.int64), np.frombuffer(lats, dtype=np.float64),
                             np.frombuffer(lons, dtype=np.float64), np.frombuffer(wstart, dtype=np.int64), verbose=True)


def roads_from_arrays(refs, lats, lons, wstart, verbose=False):
    """refs/lats/lons = every node of every way in order; wstart = start index of each way (+ final end)."""
    if len(refs) < 2:
        return None
    uniq, first, inv = np.unique(refs, return_index=True, return_inverse=True)
    nlat, nlon = lats[first], lons[first]
    # edges = consecutive node pairs within a way
    idx = np.arange(len(refs) - 1)
    ok = np.ones(len(idx), dtype=bool)
    ends = wstart[1:-1] - 1                 # last point of each way (except the final) is not a start of an edge
    ok[ends[(ends >= 0) & (ends < len(idx))]] = False
    ea = inv[idx[ok]].astype(np.int32)
    eb = inv[idx[ok] + 1].astype(np.int32)
    keep = ea != eb
    ea, eb = ea[keep], eb[keep]
    # drop duplicate edges (same pair in either direction)
    lo_ = np.minimum(ea, eb).astype(np.int64)
    hi_ = np.maximum(ea, eb).astype(np.int64)
    key = lo_ * (len(uniq) + 1) + hi_
    _, ui = np.unique(key, return_index=True)
    ea, eb = ea[ui], eb[ui]
    if verbose:
        log("  %d nodes, %d road segments" % (len(uniq), len(ea)))
    return {"nlat": nlat, "nlon": nlon, "ea": ea, "eb": eb}


class RoadNet:
    def __init__(self, R, verbose_tree=True):
        self.nlat, self.nlon, self.ea, self.eb = R["nlat"], R["nlon"], R["ea"], R["eb"]
        self.lat0 = float(np.mean(self.nlat))
        self.lon0 = float(np.mean(self.nlon))
        self.kx = 111320.0 * math.cos(math.radians(self.lat0))
        self.ky = 110540.0
        self.nx = (self.nlon - self.lon0) * self.kx
        self.ny = (self.nlat - self.lat0) * self.ky
        n_e = len(self.ea)
        self.ax, self.ay = self.nx[self.ea], self.ny[self.ea]
        self.bx, self.by = self.nx[self.eb], self.ny[self.eb]
        self.elen = np.hypot(self.bx - self.ax, self.by - self.ay)
        # sample points along every edge for the nearest-road lookup
        k = np.maximum(1, np.ceil(self.elen / SAMPLE_M)).astype(np.int64)
        tot = int((k + 1).sum())
        eid = np.repeat(np.arange(n_e, dtype=np.int32), k + 1)
        starts = np.cumsum(k + 1) - (k + 1)
        within = np.arange(tot, dtype=np.int64) - np.repeat(starts, k + 1)
        t = within / np.repeat(k, k + 1)
        sx = self.ax[eid] + (self.bx[eid] - self.ax[eid]) * t
        sy = self.ay[eid] + (self.by[eid] - self.ay[eid]) * t
        self.samp_edge = eid
        if verbose_tree:
            log("  building lookup tree (%d sample points) ..." % tot)
        self.tree = cKDTree(np.column_stack([sx, sy]), leafsize=32, balanced_tree=False, compact_nodes=False)
        del sx, sy, t, within
        # graph (CSR) for short route searches
        src = np.concatenate([self.ea, self.eb])
        dst = np.concatenate([self.eb, self.ea])
        eidx = np.concatenate([np.arange(n_e, dtype=np.int32)] * 2)
        w = np.concatenate([self.elen, self.elen]).astype(np.float32)
        order = np.argsort(src, kind="stable")
        src, dst, eidx, w = src[order], dst[order], eidx[order], w[order]
        indptr = np.zeros(len(self.nlat) + 1, dtype=np.int64)
        np.add.at(indptr, src + 1, 1)
        indptr = np.cumsum(indptr)
        self.ip = memoryview(indptr.astype(np.int64))
        self.ix = memoryview(dst.astype(np.int32))
        self.ie = memoryview(eidx.astype(np.int32))
        self.iw = memoryview(w)
        self.a_l = memoryview(self.ea)
        self.b_l = memoryview(self.eb)
        self.lit = bytearray(n_e)
        self.route_cache = {}

    def xy(self, lat, lon):
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky

    def snap(self, px, py, snap_m):
        """Candidates per point: arrays (n,K) of edge ids and exact distances (inf if none)."""
        K = 4
        d, i = self.tree.query(np.column_stack([px, py]), k=K, distance_upper_bound=snap_m + SAMPLE_M)
        n = len(self.samp_edge)
        bad = i >= n
        i = np.where(bad, 0, i)
        e = self.samp_edge[i]
        ax, ay, bx, by = self.ax[e], self.ay[e], self.bx[e], self.by[e]
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        u = np.where(L2 > 0, ((px[:, None] - ax) * dx + (py[:, None] - ay) * dy) / np.where(L2 > 0, L2, 1), 0)
        u = np.clip(u, 0, 1)
        cx, cy = ax + u * dx, ay + u * dy
        dd = np.hypot(px[:, None] - cx, py[:, None] - cy)
        dd = np.where(bad, np.inf, dd)
        return e, dd

    def route(self, ei, ej, limit):
        """Edges strictly between edge ei and edge ej along the shortest road route (<= limit m), or None."""
        key = (ei, ej, int(limit // 50))
        r = self.route_cache.get(key)
        if r is not None or key in self.route_cache:
            return r
        srcs = (self.a_l[ei], self.b_l[ei])
        tg = {self.a_l[ej], self.b_l[ej]}
        dist = {srcs[0]: 0.0, srcs[1]: 0.0}
        prev = {}
        heap = [(0.0, srcs[0]), (0.0, srcs[1])]
        ip, ix, ie, iw = self.ip, self.ix, self.ie, self.iw
        found = None
        pops = 0
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, 1e18):
                continue
            if u in tg:
                found = u
                break
            pops += 1
            if pops > MAX_SEARCH_NODES:
                break
            for k in range(ip[u], ip[u + 1]):
                nd = d + iw[k]
                if nd > limit:
                    continue
                v = ix[k]
                if nd < dist.get(v, 1e18):
                    dist[v] = nd
                    prev[v] = (u, ie[k])
                    heapq.heappush(heap, (nd, v))
        res = None
        if found is not None:
            path = []
            u = found
            while u in prev:
                u, e = prev[u]
                path.append(e)
            res = (path, dist[found])
        if len(self.route_cache) > 400000:
            self.route_cache.clear()
        self.route_cache[key] = res
        return res

    def share_node(self, e1, e2):
        a1, b1, a2, b2 = self.a_l[e1], self.b_l[e1], self.a_l[e2], self.b_l[e2]
        return a1 == a2 or a1 == b2 or b1 == a2 or b1 == b2

    def lit_segments(self):
        """Quantized (lat1,lon1,lat2,lon2) microdegree rows for every lit edge."""
        ids = np.nonzero(np.frombuffer(self.lit, dtype=np.uint8))[0]
        if len(ids) == 0:
            return np.zeros((0, 4), dtype=np.int32)
        la = np.rint(self.nlat[self.ea[ids]] * 1e6).astype(np.int64)
        lo = np.rint(self.nlon[self.ea[ids]] * 1e6).astype(np.int64)
        lb = np.rint(self.nlat[self.eb[ids]] * 1e6).astype(np.int64)
        ob = np.rint(self.nlon[self.eb[ids]] * 1e6).astype(np.int64)
        return norm_segments(np.column_stack([la, lo, lb, ob]))


def norm_segments(s):
    s = np.asarray(s, dtype=np.int64)
    swap = (s[:, 0] > s[:, 2]) | ((s[:, 0] == s[:, 2]) & (s[:, 1] > s[:, 3]))
    s = np.where(swap[:, None], s[:, [2, 3, 0, 1]], s)
    s = s[(s[:, 0] != s[:, 2]) | (s[:, 1] != s[:, 3])]
    return np.unique(s, axis=0).astype(np.int32)


# ----------------------------------------------------------------------------- road providers
TILE = 0.05              # degrees (about 5 km) per automatic road tile
PADF = 0.06             # TILE_PAD as a fraction of a tile
TILE_PAD = 0.003         # extra margin fetched around every tile so roads crossing the edge are complete
MIN_TILE_POINTS = 20     # a tile is only fetched when it has at least this many GPS fixes
OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]
SKIP_RE = "^(" + "|".join(sorted(SKIP_HIGHWAY)) + ")$"


class FetchFailed(Exception):
    pass


_SSL = []


def ssl_context():
    """TLS with certificate checking ON, using the certifi bundle when available (Windows' own store can be stale)."""
    if not _SSL:
        import ssl
        try:
            import certifi
            _SSL.append(ssl.create_default_context(cafile=certifi.where()))
        except Exception:
            _SSL.append(ssl.create_default_context())
    return _SSL[0]


class PbfProvider:
    """One big net from .osm.pbf files; every point uses it."""
    min_points = 1

    def __init__(self, pbfs, collect):
        R = load_roads(pbfs)
        self.net = RoadNet(R)
        self.collect = collect

    def key(self, lat, lon):
        return 0

    def sticky(self, key, lat, lon):
        return True

    def get(self, key):
        return self.net

    def trim(self, keep):
        pass

    def all_nets(self):
        return [self.net]

    def stats(self):
        return "road data: .osm.pbf files"


class OverpassProvider:
    """Downloads roads tile by tile from Overpass, caches every tile on disk, keeps a few nets in memory."""
    min_points = MIN_TILE_POINTS

    def __init__(self, cache_dir, collect, cap=300, pause=1.5):
        self.dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.collect = collect
        self.cap = cap
        self.pause = pause
        self.nets = {}                   # key -> RoadNet or None (empty tile)
        self.order = []
        self.fetched = 0
        self.from_cache = 0
        self.failed = set()
        self.ep = 0
        self.last_req = 0.0
        import threading
        self.lock = threading.Lock()

    def key(self, lat, lon):
        return (int(math.floor(lat / TILE)), int(math.floor(lon / TILE)))

    def sticky(self, key, lat, lon):
        """True if the point is still inside the (padded) road data of tile `key`, so a drive does not
        flip between tiles right at the border."""
        m = TILE_PAD - 0.0010
        return (key[0] * TILE - m <= lat <= (key[0] + 1) * TILE + m) and (key[1] * TILE - m <= lon <= (key[1] + 1) * TILE + m)


    def cached(self, key):
        return key in self.nets or os.path.isfile(self._path(key))

    def prefetch(self, tile_counts, min_fixes, workers=2):
        """Download every tile that has at least min_fixes GPS fixes and is not saved yet, workers at a time."""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        need = [k for k, c in sorted(tile_counts.items(), key=lambda kv: -kv[1]) if c >= min_fixes and not self.cached(k)]
        have = sum(1 for k, c in tile_counts.items() if c >= min_fixes) - len(need)
        log("Road tiles needed: %d (already saved: %d, to download: %d)" % (have + len(need), have, len(need)))
        if not need:
            return
        t0 = time.time()
        done = [0]

        def work(k):
            if k in self.failed:
                return k, False
            try:
                js = self.fetch_tile(k)
                arrs = self._arrays_from_json(js)
                path = self._path(k)
                tmp = path + ".tmp.npz"
                np.savez_compressed(tmp, refs=arrs[0], lats=arrs[1], lons=arrs[2], wstart=arrs[3])
                safe_replace(tmp, path)
                return k, True
            except FetchFailed:
                self.failed.add(k)
                return k, False

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(work, k) for k in need]
            for f in as_completed(futs):
                k, ok = f.result()
                done[0] += 1
                if ok:
                    self.fetched += 1
                el = time.time() - t0
                rate = el / done[0]
                left = (len(need) - done[0]) * rate
                log("  tiles %d/%d done, about %.0f min left (%.0f s per tile). You can stop with Ctrl+C and rerun; saved tiles are kept." % (
                    done[0], len(need), left / 60.0, rate))
        if self.failed:
            log("  %d tiles failed to download; files that need them will be retried next run" % len(self.failed))

    def _path(self, key):
        return os.path.join(self.dir, "t_%d_%d.npz" % key)

    def _query_bbox(self, south, west, north, east, timeout=120):
        return ('[out:json][timeout:%d][maxsize:536870912];'
                'way["highway"]["highway"!~"%s"]["area"!="yes"](%.5f,%.5f,%.5f,%.5f);out geom qt;' % (timeout, SKIP_RE, south, west, north, east))

    def _post(self, q, label):
        """One query, several tries over the servers. Raises FetchFailed. Every failure is printed."""
        import urllib.request
        import urllib.parse
        import urllib.error
        body = urllib.parse.urlencode({"data": q}).encode("utf-8")
        last_err = "unknown"
        for attempt in range(6):
            with self.lock:
                wait = self.pause - (time.time() - self.last_req)
                if wait > 0:
                    time.sleep(wait)
                url = OVERPASS[self.ep % len(OVERPASS)]
                self.last_req = time.time()
            host = url.split("/")[2]
            t0 = time.time()
            try:
                req = urllib.request.Request(url, data=body, headers={"User-Agent": "explored-roads/4 (personal wardriving map)"})
                with urllib.request.urlopen(req, timeout=150, context=ssl_context()) as r:
                    raw = r.read()
                self.last_req = time.time()
                js = json.loads(raw.decode("utf-8"))
                if js.get("remark") and not js.get("elements"):
                    raise ValueError("server remark: %s" % str(js.get("remark"))[:120])
                return js
            except urllib.error.HTTPError as e:
                last_err = "HTTP %d" % e.code
                pause = 20 if e.code in (429, 503, 504) else 5
            except Exception as e:
                last_err = str(e)[:120]
                pause = 5
            log("    %s: %s on %s after %.0f s (try %d/6)" % (label, last_err, host, time.time() - t0, attempt + 1))
            time.sleep(pause)
            with self.lock:
                self.ep += 1
        raise FetchFailed(last_err)

    def fetch_tile(self, key):
        """Overpass JSON for a tile. If the whole tile fails (very dense areas can time out), fetch it as four quarters."""
        s0, w0 = key[0] * TILE - TILE_PAD, key[1] * TILE - TILE_PAD
        n0, e0 = (key[0] + 1) * TILE + TILE_PAD, (key[1] + 1) * TILE + TILE_PAD
        label = "tile %.3f,%.3f" % (key[0] * TILE, key[1] * TILE)
        log("  fetching %s ..." % label)
        t0 = time.time()
        try:
            js = self._post(self._query_bbox(s0, w0, n0, e0), label)
            log("    ok, %d roads in %.0f s" % (len(js.get("elements", [])), time.time() - t0))
            return js
        except FetchFailed:
            log("    whole tile failed, trying it in 4 pieces")
        ms, mw = (s0 + n0) / 2.0, (w0 + e0) / 2.0
        seen, els = set(), []
        for (a, b, c, d) in ((s0, w0, ms, mw), (s0, mw, ms, e0), (ms, w0, n0, mw), (ms, mw, n0, e0)):
            js = self._post(self._query_bbox(a, b, c, d), label + " piece")
            for el in js.get("elements", []):
                if el.get("id") not in seen:
                    seen.add(el.get("id"))
                    els.append(el)
        log("    ok in pieces, %d roads in %.0f s" % (len(els), time.time() - t0))
        return {"elements": els}

    def _arrays_from_json(self, js):
        refs, lats, lons, wstart = [], [], [], []
        for el in js.get("elements", []):
            if el.get("type") != "way":
                continue
            tags = el.get("tags") or {}
            hw = tags.get("highway")
            if hw is None or hw in SKIP_HIGHWAY or tags.get("area") == "yes":
                continue
            nodes, geom = el.get("nodes") or [], el.get("geometry") or []
            if len(nodes) < 2 or len(nodes) != len(geom):
                continue
            wstart.append(len(refs))
            for r, g in zip(nodes, geom):
                refs.append(r)
                lats.append(g["lat"])
                lons.append(g["lon"])
        wstart.append(len(refs))
        return (np.array(refs, dtype=np.int64), np.array(lats, dtype=np.float64),
                np.array(lons, dtype=np.float64), np.array(wstart, dtype=np.int64))

    def get(self, key):
        if key in self.nets:
            return self.nets[key]
        if key in self.failed:
            raise FetchFailed("earlier failure")
        path = self._path(key)
        if os.path.isfile(path):
            try:
                z = npz_read(path)
                arrs = (z["refs"], z["lats"], z["lons"], z["wstart"])
                self.from_cache += 1
            except Exception:
                arrs = None
        else:
            arrs = None
        if arrs is None:
            try:
                js = self.fetch_tile(key)
            except FetchFailed:
                self.failed.add(key)
                raise
            arrs = self._arrays_from_json(js)
            tmp = path + ".tmp.npz"
            np.savez_compressed(tmp, refs=arrs[0], lats=arrs[1], lons=arrs[2], wstart=arrs[3])
            safe_replace(tmp, path)
            self.fetched += 1
            if self.fetched % 25 == 0:
                log("  downloaded %d road tiles so far (%d from cache)" % (self.fetched, self.from_cache))
        R = roads_from_arrays(*arrs)
        net = RoadNet(R, verbose_tree=False) if R is not None else None
        self.nets[key] = net
        self.order.append(key)
        return net

    def trim(self, keep):
        """Between files: drop old tiles from memory (their lit segments are collected first)."""
        if len(self.nets) <= self.cap:
            return
        for k in list(self.order):
            if len(self.nets) <= self.cap // 2:
                break
            if k in keep:
                continue
            n = self.nets.pop(k, None)
            self.order.remove(k)
            if n is not None:
                self.collect(n)

    def all_nets(self):
        return [n for n in self.nets.values() if n is not None]

    def stats(self):
        return "road tiles: %d downloaded this run, %d loaded from cache, %d failed" % (self.fetched, self.from_cache, len(self.failed))


# ----------------------------------------------------------------------------- regional extracts (Geofabrik)
GEOFABRIK_INDEX = "https://download.geofabrik.de/index-v1.json"


def http_get_to_file(url, dest, label):
    """Download url to dest (resumable, certifi TLS). file:// URLs work too (used for tests)."""
    import urllib.request
    part = dest + ".part"
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    headers = {"User-Agent": "explored-roads/4 (personal wardriving map)"}
    if have and not url.startswith("file:"):
        headers["Range"] = "bytes=%d-" % have
    req = urllib.request.Request(url, headers=headers)
    ctx = None if url.startswith("file:") else ssl_context()
    with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
        code = getattr(r, "status", 200)
        total = r.headers.get("Content-Length")
        total = int(total) if total else 0
        mode = "ab" if (have and code == 206) else "wb"
        if mode == "wb":
            have = 0
        done = have
        last_pct = -1
        with open(part, mode) as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if total:
                    pct = int(100.0 * done / (total + have))
                    if pct // 10 != last_pct // 10:
                        log("    %s: %d%% (%d MB)" % (label, pct, done >> 20))
                        last_pct = pct
    safe_replace(part, dest)


def load_geofabrik_index(data_dir):
    """Regions with their pbf URL and outline polygons. Cached for 30 days."""
    path = os.path.join(data_dir, "geofabrik_index.json")
    if not (os.path.isfile(path) and time.time() - os.path.getmtime(path) < 30 * 86400):
        log("Downloading the Geofabrik region list (one time, cached) ...")
        http_get_to_file(GEOFABRIK_INDEX, path, "region list")
    with open(path, "r", encoding="utf-8") as f:
        js = json.load(f)
    regions = []
    for ft in js.get("features", []):
        pr = ft.get("properties", {})
        url = (pr.get("urls") or {}).get("pbf")
        g = ft.get("geometry")
        if not url or not g:
            continue
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]] if g["type"] == "Polygon" else []
        rings = [np.array(p[0], dtype=np.float64) for p in polys if p and p[0]]
        if not rings:
            continue
        allp = np.concatenate(rings)
        bb = (allp[:, 1].min(), allp[:, 0].min(), allp[:, 1].max(), allp[:, 0].max())    # south, west, north, east
        regions.append({"id": pr.get("id", url), "parent": pr.get("parent"), "name": pr.get("name", pr.get("id", "?")), "url": url, "rings": rings,
                        "bbox": bb, "area": (bb[2] - bb[0]) * (bb[3] - bb[1])})
    regions.sort(key=lambda r: r["area"])
    parents = {r["parent"] for r in regions if r.get("parent")}
    for r in regions:
        r["leaf"] = r["id"] not in parents
    # A region is also composite (a union of other extracts, e.g. "US Midwest") when 3+ smaller regions sit inside its bbox.
    # Matching tiles to those would pull a multi-GB file in addition to the state files, so they are never used.
    for r in regions:
        if not r["leaf"]:
            continue
        bs, bw, bn, be = r["bbox"]
        inside = 0
        for q in regions:
            if q is r or q["area"] >= r["area"] * 0.6:
                continue
            qs, qw, qn, qe = q["bbox"]
            if qs >= bs - 1e-6 and qw >= bw - 1e-6 and qn <= bn + 1e-6 and qe <= be + 1e-6:
                inside += 1
                if inside >= 3:
                    break
        if inside >= 3:
            r["leaf"] = False
    if not regions:
        raise RuntimeError("could not read any regions from the Geofabrik list")
    return regions


def points_in_ring(px, py, ring):
    """Vectorized ray casting: px=lon, py=lat arrays; ring = (n,2) lon/lat."""
    x, y = ring[:, 0], ring[:, 1]
    x2, y2 = np.roll(x, -1), np.roll(y, -1)
    inside = np.zeros(len(px), dtype=bool)
    for a, b, c, d in zip(x, y, x2, y2):
        if b == d:
            continue
        cond = ((b > py) != (d > py))
        xint = a + (py - b) * (c - a) / (d - b)
        inside ^= cond & (px < xint)
    return inside


def assign_regions(tile_keys, regions):
    """{tile_key: region} using the smallest region that contains the tile centre (or a corner, for coastal tiles)."""
    samples = [(0.5, 0.5), (0.1, 0.1), (0.9, 0.9), (0.1, 0.9), (0.9, 0.1)]
    out = {}
    pending = list(tile_keys)
    for fx, fy in samples:
        if not pending:
            break
        lat = np.array([(k[0] + fx) * TILE for k in pending])
        lon = np.array([(k[1] + fy) * TILE for k in pending])
        got = np.zeros(len(pending), dtype=bool)
        for r in regions:
            bs, bw, bn, be = r["bbox"]
            cand = (~got) & (lat >= bs) & (lat <= bn) & (lon >= bw) & (lon <= be)
            if not cand.any():
                continue
            idx = np.nonzero(cand)[0]
            ins = np.zeros(len(idx), dtype=bool)
            for ring in r["rings"]:
                ins |= points_in_ring(lon[idx], lat[idx], ring)
            for j in idx[ins]:
                out[pending[j]] = r
                got[j] = True
        pending = [k for j, k in enumerate(pending) if not got[j]]
    return out


def regions_touching(tile_keys, regions):
    """{tile_key: [leaf regions that contain any of 9 sample points over the padded tile]}. Tiles on a state line get 2+."""
    fr = (-0.05, 0.5, 1.05)
    keys = list(tile_keys)
    pts = []
    for k in keys:
        for fx in fr:
            for fy in fr:
                pts.append(((k[0] + fx) * TILE, (k[1] + fy) * TILE))
    lat = np.array([p[0] for p in pts])
    lon = np.array([p[1] for p in pts])
    hit = [set() for _ in keys]
    for r in regions:
        if not r.get("leaf", True):
            continue
        bs, bw, bn, be = r["bbox"]
        cand = (lat >= bs) & (lat <= bn) & (lon >= bw) & (lon <= be)
        if not cand.any():
            continue
        idx = np.nonzero(cand)[0]
        ins = np.zeros(len(idx), dtype=bool)
        for ring in r["rings"]:
            ins |= points_in_ring(lon[idx], lat[idx], ring)
        for j in idx[ins]:
            hit[j // 9].add(r["id"])
    byid = {r["id"]: r for r in regions}
    return {k: [byid[i] for i in sorted(h)] for k, h in zip(keys, hit)}


def extract_tiles(pbf, needed, cache_dir, region_id="?", extra_old=None):
    extra_old = extra_old or {}
    """Read a region .osm.pbf once and write one tile file for each needed tile key. Ways are stored whole."""
    import osmium
    acc = {k: ([], [], [], []) for k in needed}        # refs, lats, lons, wstart per tile
    idx_file = None
    if os.path.getsize(pbf) > 120 * 1024 * 1024:           # big file: keep the node-location index on disk, not in RAM
        idx_file = pbf + ".nodeidx"
        fp = osmium.FileProcessor(pbf).with_locations("sparse_file_array," + idx_file).with_filter(osmium.filter.KeyFilter("highway"))
    else:
        fp = osmium.FileProcessor(pbf).with_locations().with_filter(osmium.filter.KeyFilter("highway"))
    nways = 0
    t0 = time.time()
    for o in fp:
        if not o.is_way():
            continue
        hw = o.tags.get("highway")
        if hw is None or hw in SKIP_HIGHWAY or o.tags.get("area") == "yes":
            continue
        pts = [(n.ref, n.lat, n.lon) for n in o.nodes if n.location.valid()]
        if len(pts) < 2:
            continue
        tiles = set()
        for _, la, lo in pts:
            fl, fo = la / TILE, lo / TILE
            ti, tj = int(math.floor(fl)), int(math.floor(fo))
            tiles.add((ti, tj))
            rl, ro = fl - ti, fo - tj
            dl = (-1,) if rl < PADF else ((1,) if rl > 1 - PADF else ())
            do = (-1,) if ro < PADF else ((1,) if ro > 1 - PADF else ())
            if dl or do:                                   # node is near a tile edge: neighbours get this road too
                for a_ in (0,) + dl:
                    for b_ in (0,) + do:
                        if a_ or b_:
                            tiles.add((ti + a_, tj + b_))
        for k in tiles:
            a = acc.get(k)
            if a is None:
                continue
            a[3].append(len(a[0]))
            for r, la, lo in pts:
                a[0].append(r)
                a[1].append(la)
                a[2].append(lo)
        nways += 1
        if nways % 300000 == 0:
            log("    read %d ways (%.0f s)" % (nways, time.time() - t0))
    del fp
    if idx_file:
        try:
            os.remove(idx_file)
        except OSError:
            pass
    for k, a in acc.items():
        path = os.path.join(cache_dir, "t_%d_%d.npz" % k)
        refs, lats, lons = np.array(a[0], dtype=np.int64), np.array(a[1]), np.array(a[2])
        wst = np.array(a[3] + [len(a[0])], dtype=np.int64)
        src = [region_id]
        if os.path.isfile(path):                                   # tile already has roads from another region: merge
            try:
                z = npz_read(path)
                er, ela, elo, ew = z["refs"], z["lats"], z["lons"], z["wstart"]
                esrc = [str(x) for x in z["src"]] if "src" in z else []
                if len(er):
                    refs = np.concatenate([er, refs])
                    lats = np.concatenate([ela, lats])
                    lons = np.concatenate([elo, lons])
                    wst = np.concatenate([ew[:-1], wst + len(er)])
                src = sorted((set(esrc) - {"?"}) | set(src) | set(extra_old.get(k, [])))
            except Exception:
                pass
        tmp = path + ".tmp.npz"
        np.savez_compressed(tmp, refs=refs, lats=lats, lons=lons, wstart=wst, src=np.array(src))
        safe_replace(tmp, path)
    log("    wrote %d tiles from %d roads (%.0f s)" % (len(acc), nways, time.time() - t0))


class RegionProvider(OverpassProvider):
    """Road tiles built from Geofabrik regional extracts. Same tile cache as before; a region file is downloaded,
    the tiles you need are cut out of it, and the big file is deleted again."""

    def __init__(self, data_dir, collect, keep_pbf=False):
        OverpassProvider.__init__(self, os.path.join(data_dir, "road_tiles"), collect)
        self.data_dir = data_dir
        self.regions_dir = os.path.join(data_dir, "regions")
        self.keep_pbf = keep_pbf
        self.regions = None

    def fetch_tile(self, key):
        raise FetchFailed("no road data saved for this tile and the region download did not complete")

    def _src_of(self, key):
        """Region ids a saved tile was built from, or None if the tile is not saved. Old tiles (no record) -> ['?']."""
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        try:
            z = npz_read(path)
            return [str(x) for x in z["src"]] if "src" in z else ["?"]
        except Exception:
            return None

    def prefetch(self, tile_counts, min_fixes, workers=1):
        wanted = [k for k, c in tile_counts.items() if c >= min_fixes]
        if self.regions is None:
            self.regions = load_geofabrik_index(self.data_dir)
        self.composite_ids = {r["id"] for r in self.regions if not r.get("leaf", True)}
        touch = regions_touching(wanted, self.regions)
        primary = None
        self.old_prim = {}
        by_region, orphan, saved_ok, nwork = {}, 0, 0, 0
        for k in wanted:
            rs = touch.get(k, [])
            have = self._src_of(k)
            if not rs:
                if have is None:
                    orphan += 1
                    self.failed.add(k)
                continue
            if have is not None and "?" in have:           # saved by an older version: it holds the smallest region at its centre
                if primary is None:
                    primary = assign_regions([x for x in wanted], self.regions)
                pr = primary.get(k)
                have = [pr["id"]] if pr else []
                self.old_prim[k] = list(have)
            if have is not None and any(h in self.composite_ids for h in have):
                saved_ok += 1                              # built earlier from a composite extract (complete for every state)
                continue
            missing = [r for r in rs if have is None or r["id"] not in have]
            if not missing:
                saved_ok += 1
                continue
            nwork += 1
            for r in missing:
                by_region.setdefault(r["id"], (r, []))[1].append(k)
        log("Road tiles needed: %d (complete: %d, to build or complete: %d)" % (len(wanted) - orphan, saved_ok, nwork))
        if orphan:
            log("  %d tiles are not inside any Geofabrik region (open water, GPS errors); skipped" % orphan)
        if not by_region:
            return
        order = sorted(by_region.values(), key=lambda v: -len(v[1]))
        log("Regions to download: %s" % "; ".join("%s (%d tiles)" % (r["name"], len(ks)) for r, ks in order))
        os.makedirs(self.regions_dir, exist_ok=True)
        for n, (r, ks) in enumerate(order, 1):
            log("[region %d/%d] %s: %d tiles" % (n, len(order), r["name"], len(ks)))
            dest = os.path.join(self.regions_dir, os.path.basename(r["url"]))
            try:
                if not os.path.isfile(dest):
                    t0 = time.time()
                    http_get_to_file(r["url"], dest, r["name"])
                    log("    downloaded in %.0f s" % (time.time() - t0))
                extract_tiles(dest, set(ks), self.dir, region_id=r["id"], extra_old=self.old_prim)
                self.fetched += len(ks)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log("    FAILED (%s); its tiles will be retried next run" % str(e)[:150])
                for k in ks:
                    self.failed.add(k)
                continue
            if not self.keep_pbf:
                try:
                    os.remove(dest)
                except OSError:
                    pass
        if self.failed:
            log("  %d tiles could not be built; files that need them will be retried next run" % len(self.failed))


# ----------------------------------------------------------------------------- GPX (Biscuit tracks)
def read_gpx(path):
    import xml.etree.ElementTree as ET
    rows = []
    for _, el in ET.iterparse(path, events=("end",)):
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "trkpt" or tag == "rtept":
            try:
                lat, lon = float(el.get("lat")), float(el.get("lon"))
            except (TypeError, ValueError):
                el.clear()
                continue
            t = None
            for ch in el:
                if ch.tag.rsplit("}", 1)[-1] == "time" and ch.text:
                    t = EU.parse_time(ch.text.replace("T", " ").replace("Z", "")[:19])
            rows.append((t, lat, lon, "GPX", None))
            el.clear()
    return rows


# ----------------------------------------------------------------------------- GPS-only cache
def load_gps(path, args, cache_dir, stats):
    """Rows for one file. CSVs are reduced once to just their GPS fixes (time + lat + lon, one per distinct
    position) and cached, so later runs (new states, new settings) skip the big WiFi columns completely."""
    if path.lower().endswith(".gpx"):
        return read_gpx(path)
    base = "%s_%d_a%d_c%d.npz" % (os.path.basename(path).replace("|", "_"), os.path.getsize(path), args.max_alt, args.max_acc)
    cp = os.path.join(cache_dir, base)
    if os.path.isfile(cp):
        try:
            z = npz_read(cp)
            tf, tl, la, lo = z["tf"].tolist(), z["tl"].tolist(), z["lat"].tolist(), z["lon"].tolist()
            rows = []
            for a, b, y, x in zip(tf, tl, la, lo):
                a = None if a != a else a
                b = None if b != b else b
                rows.append((a, y, x, "?", None))
                if b is not None and a is not None and b != a:
                    rows.append((b, y, x, "?", None))
            stats["cached"] = stats.get("cached", 0) + 1
            return rows
        except Exception:
            pass
    pre, header, rows, rs = EU.read_rows(path, args.max_alt, args.max_acc)
    stats["rows"] = stats.get("rows", 0) + rs["rows"]
    groups = EU.group_rows(rows)
    nan = float("nan")
    tf = np.array([g[0] if g[0] is not None else nan for g in groups], dtype=np.float64)
    tl = np.array([g[3][-1][0] if g[3][-1][0] is not None else nan for g in groups], dtype=np.float64)
    la = np.array([g[1] for g in groups], dtype=np.float64)
    lo = np.array([g[2] for g in groups], dtype=np.float64)
    os.makedirs(cache_dir, exist_ok=True)
    tmp = cp + ".tmp.npz"
    np.savez_compressed(tmp, tf=tf, tl=tl, lat=la, lon=lo)
    safe_replace(tmp, cp)
    return rows


def gps_positions(path, args, cache_dir):
    """lat/lon arrays of the distinct GPS fixes in a file (built from the GPS-only cache)."""
    if path.lower().endswith(".gpx"):
        rows = read_gpx(path)
        return np.array([r[1] for r in rows]), np.array([r[2] for r in rows])
    base = "%s_%d_a%d_c%d.npz" % (os.path.basename(path).replace("|", "_"), os.path.getsize(path), args.max_alt, args.max_acc)
    cp = os.path.join(cache_dir, base)
    if not os.path.isfile(cp):
        load_gps(path, args, cache_dir, {})
    z = npz_read(cp)
    return z["lat"], z["lon"]


def count_tiles(paths, args, data_dir):
    """{(tile_lat, tile_lon): number of distinct GPS fixes} over the given files."""
    log("Reading GPS positions of %d files to see which road tiles are needed ..." % len(paths))
    tile_counts = {}
    for j, p in enumerate(paths, 1):
        try:
            la, lo = gps_positions(p, args, os.path.join(data_dir, "gps_cache"))
        except Exception:
            continue
        if len(la) == 0:
            continue
        ok_ = np.isfinite(la) & np.isfinite(lo)
        ti = np.floor(la[ok_] / TILE).astype(np.int64)
        tj = np.floor(lo[ok_] / TILE).astype(np.int64)
        tk, cnt = np.unique(np.column_stack([ti, tj]), axis=0, return_counts=True)
        for (a_, b_), n_ in zip(tk.tolist(), cnt.tolist()):
            tile_counts[(a_, b_)] = tile_counts.get((a_, b_), 0) + n_
        if j % 500 == 0:
            log("  planned %d/%d files" % (j, len(paths)))
    return tile_counts


def plan_report(tile_counts, data_dir):
    need = {k: c for k, c in tile_counts.items() if c >= MIN_TILE_POINTS}
    cache = os.path.join(data_dir, "road_tiles")
    saved = sum(1 for k in need if os.path.isfile(os.path.join(cache, "t_%d_%d.npz" % k)))
    lines = ["ROAD TILE PLAN (5 km tiles with at least %d GPS fixes)" % MIN_TILE_POINTS,
             "tiles in total: %d   already saved: %d   still to download: %d" % (len(need), saved, len(need) - saved),
             "tiles skipped as stray points (fewer than %d fixes): %d" % (MIN_TILE_POINTS, len(tile_counts) - len(need)),
             "Roads come from Geofabrik region files (each downloaded once, cut into tiles, then deleted). See the region list below.",
             "", "where the tiles are (1 degree squares, about 111 x 80 km: tiles needed):"]
    grid = {}
    for (a, b), c in need.items():
        g = (int(math.floor(a * TILE)), int(math.floor(b * TILE)))
        grid[g] = grid.get(g, 0) + 1
    for g, n in sorted(grid.items(), key=lambda kv: -kv[1])[:40]:
        lines.append("  lat %d..%d, lon %d..%d : %d tiles" % (g[0], g[0] + 1, g[1], g[1] + 1, n))
    if len(grid) > 40:
        lines.append("  ... and %d more squares" % (len(grid) - 40))
    return "\n".join(lines)


# ----------------------------------------------------------------------------- matching
def match_file(prov, rows, args, T, unsnapped_tiles, offroad_sample):
    """Snap one file. Raises FetchFailed if road data for a needed tile could not be downloaded."""
    if rows and all(r[0] is not None for r in rows):
        rows.sort(key=lambda r: r[0])
    drives = EU.split_groups(EU.group_rows(rows), args.gap)
    drive_pts = []
    for dg in drives:
        T["drives"] += 1
        acc, cs = EU.clean_groups(dg, 0.0, set())
        T["glitch"] += cs["glitch"]
        if len(dg) >= 20 and cs["glitch"] / float(len(dg)) > 0.4:
            T["flight"] += 1
            continue
        pts = []
        for g in acc:
            if pts and EU.dist_m(pts[-1][0], pts[-1][1], g[1], g[2]) < THIN_M:
                continue
            pts.append((g[1], g[2], g[0]))
        if len(pts) >= 2:
            drive_pts.append(pts)
    if not drive_pts:
        return
    allp = [p for pts in drive_pts for p in pts]
    keys = [prov.key(p[0], p[1]) for p in allp]
    counts = {}
    for k in keys:
        counts[k] = counts.get(k, 0) + 1
    nets = {}
    for k, c in counts.items():
        nets[k] = prov.get(k) if c >= prov.min_points else None
    prov.trim(set(counts))
    # keep the previous tile's road data across tile borders (avoids small gaps at every border)
    pos0 = 0
    for pts in drive_pts:
        pk = None
        for j in range(len(pts)):
            k = keys[pos0 + j]
            if pk is not None and k != pk and nets.get(pk) is not None and prov.sticky(pk, pts[j][0], pts[j][1]):
                keys[pos0 + j] = pk
            else:
                pk = k
        pos0 += len(pts)
    T["points"] += len(allp)
    # snap all points, one vectorized call per tile
    cand = [None] * len(allp)
    by_key = {}
    for i, k in enumerate(keys):
        if nets[k] is not None:
            by_key.setdefault(k, []).append(i)
    for k, idxs in by_key.items():
        net = nets[k]
        la = np.array([allp[i][0] for i in idxs])
        lo = np.array([allp[i][1] for i in idxs])
        E, D = net.snap((lo - net.lon0) * net.kx, (la - net.lat0) * net.ky, args.snap_m)
        El, Dl = E.tolist(), D.tolist()
        for j, i in enumerate(idxs):
            cand[i] = [(e, d) for e, d in zip(El[j], Dl[j]) if d <= args.snap_m]
    pos = 0
    for pts in drive_pts:
        prev_e = -1
        last = None            # (edge, lat, lon, t) of the last snapped point
        cur_net = None
        for p in pts:
            cs_ = cand[pos]
            net = nets[keys[pos]]
            pos += 1
            if not cs_:
                T["offroad"] += 1
                t_ = (int(p[0] * 10), int(p[1] * 10))
                unsnapped_tiles[t_] = unsnapped_tiles.get(t_, 0) + 1
                if len(offroad_sample) < 25 and (T["offroad"] % 997 == 1):
                    offroad_sample.append((p[0], p[1]))
                prev_e = -1
                continue
            if net is not cur_net:
                prev_e = -1
                last = None
                cur_net = net
            best, bc = -1, 1e18
            for e, d in cs_:
                c = d
                if prev_e >= 0 and e != prev_e and not net.share_node(prev_e, e):
                    c += SWITCH_PENALTY_M
                if c < bc:
                    best, bc = e, c
            e = best
            T["snapped"] += 1
            net.lit[e] = 1
            if last is not None and e != last[0]:
                d = EU.dist_m(last[1], last[2], p[0], p[1])
                dt_ = (p[2] - last[3]) if (p[2] is not None and last[3] is not None) else None
                if net.share_node(last[0], e):
                    pass
                elif d > args.fill_m or (dt_ is not None and (dt_ > args.fill_s or d / max(dt_, 1.0) > 70.0)):
                    T["unbridged"] += 1
                else:
                    r = net.route(last[0], e, args.detour * d + 100.0)
                    if r is None:
                        T["unbridged"] += 1
                    else:
                        for pe in r[0]:
                            net.lit[pe] = 1
                        if r[0]:
                            T["bridged"] += 1
            prev_e = e
            last = (e, p[0], p[1], p[2])


# ----------------------------------------------------------------------------- output
def build_polylines(segs, spur_m=0.0):
    """Chain segments into polylines. Returns list of lists of (lat,lon) microdegree ints."""
    n = len(segs)
    if n == 0:
        return []
    a = (segs[:, 0].astype(np.int64) + 90_000_000) * 400_000_000 + (segs[:, 1].astype(np.int64) + 180_000_000)
    b = (segs[:, 2].astype(np.int64) + 90_000_000) * 400_000_000 + (segs[:, 3].astype(np.int64) + 180_000_000)
    allk = np.concatenate([a, b])
    uk, inv = np.unique(allk, return_inverse=True)
    va, vb = inv[:n], inv[n:]
    nv = len(uk)
    vlat = (uk // 400_000_000 - 90_000_000).astype(np.int64)
    vlon = (uk % 400_000_000 - 180_000_000).astype(np.int64)
    deg = np.bincount(np.concatenate([va, vb]), minlength=nv)
    ends = np.concatenate([va, vb])
    segs_of = np.concatenate([np.arange(n), np.arange(n)])
    order = np.argsort(ends, kind="stable")
    ends_s, segs_s = ends[order], segs_of[order]
    ptr = np.zeros(nv + 1, dtype=np.int64)
    np.add.at(ptr, ends_s + 1, 1)
    ptr = np.cumsum(ptr)
    ptr_l, segs_l = ptr.tolist(), segs_s.tolist()
    deg_l, va_l, vb_l = deg.tolist(), va.tolist(), vb.tolist()
    vlat_l, vlon_l = vlat.tolist(), vlon.tolist()
    seen = bytearray(n)
    out = []
    n_spur = [0]

    def walk(v, s):
        """Walk from vertex v along segment s while the next vertex has degree 2."""
        chain = []
        while True:
            seen[s] = 1
            w = vb_l[s] if va_l[s] == v else va_l[s]
            chain.append(w)
            if deg_l[w] != 2:
                break
            nxt = None
            for q in range(ptr_l[w], ptr_l[w + 1]):
                s2 = segs_l[q]
                if not seen[s2]:
                    nxt = s2
                    break
            if nxt is None:
                break
            v, s = w, nxt
        return chain

    for s0 in range(n):
        if seen[s0]:
            continue
        # a chain through degree-2 vertices: start from an endpoint/junction if possible, else anywhere (loop)
        v0 = va_l[s0]
        seen[s0] = 1
        fwd = [vb_l[s0]]
        cur_v, cur_s = vb_l[s0], s0
        while deg_l[cur_v] == 2:
            nxt = None
            for q in range(ptr_l[cur_v], ptr_l[cur_v + 1]):
                s2 = segs_l[q]
                if not seen[s2]:
                    nxt = s2
                    break
            if nxt is None:
                break
            seen[nxt] = 1
            cur_v = vb_l[nxt] if va_l[nxt] == cur_v else va_l[nxt]
            fwd.append(cur_v)
        back = []
        cur_v = v0
        while deg_l[cur_v] == 2:
            nxt = None
            for q in range(ptr_l[cur_v], ptr_l[cur_v + 1]):
                s2 = segs_l[q]
                if not seen[s2]:
                    nxt = s2
                    break
            if nxt is None:
                break
            seen[nxt] = 1
            cur_v = vb_l[nxt] if va_l[nxt] == cur_v else va_l[nxt]
            back.append(cur_v)
        chain = back[::-1] + [v0] + fwd
        if spur_m > 0 and len(chain) >= 2:
            d0, d1 = deg_l[chain[0]], deg_l[chain[-1]]
            if (d0 == 1 and d1 >= 3) or (d1 == 1 and d0 >= 3):
                ln = 0.0
                for q in range(len(chain) - 1):
                    u, w = chain[q], chain[q + 1]
                    ln += EU.dist_m(vlat_l[u] * 1e-6, vlon_l[u] * 1e-6, vlat_l[w] * 1e-6, vlon_l[w] * 1e-6)
                if ln < spur_m:
                    n_spur[0] += 1
                    continue
        out.append([(vlat_l[v], vlon_l[v]) for v in chain])
    build_polylines.spurs = n_spur[0]
    return out


def write_roads_bin(polys, path):
    """Binary: 'RDS1', npoly, ndelta, 0 | int32 start lat/lon per poly | uint32 count per poly | int16 deltas."""
    parts = []                                  # split polylines that are too long or have a delta > int16
    for pl in polys:
        cur = [pl[0]]
        for p in pl[1:]:
            dl, do = p[0] - cur[-1][0], p[1] - cur[-1][1]
            if abs(dl) > 32000 or abs(do) > 32000 or len(cur) >= 50000:
                if len(cur) >= 2:
                    parts.append(cur)
                cur = [p]
            else:
                cur.append(p)
        if len(cur) >= 2:
            parts.append(cur)
    npoly = len(parts)
    starts = np.zeros((npoly, 2), dtype=np.int32)
    counts = np.zeros(npoly, dtype=np.uint32)
    deltas = array.array("h")
    for i, pl in enumerate(parts):
        starts[i] = pl[0]
        counts[i] = len(pl)
        pl0 = pl[0]
        for p in pl[1:]:
            deltas.append(p[0] - pl0[0])
            deltas.append(p[1] - pl0[1])
            pl0 = p
    if sys.byteorder == "big":
        deltas.byteswap()
    hdr = np.array([npoly, len(deltas) // 2, 0], dtype="<u4").tobytes()
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(b"RDS1")
        f.write(hdr)
        f.write(starts.astype("<i4").tobytes())
        f.write(counts.astype("<u4").tobytes())
        f.write(deltas.tobytes())
    safe_replace(tmp, path)
    return npoly


def seg_km(segs):
    if len(segs) == 0:
        return 0.0
    la = (segs[:, 0] + segs[:, 2]) * 0.5e-6
    dy = (segs[:, 2] - segs[:, 0]) * 1e-6 * 110540.0
    dx = (segs[:, 3] - segs[:, 1]) * 1e-6 * 111320.0 * np.cos(np.radians(la))
    return float(np.hypot(dx, dy).sum() / 1000.0)


def test_overpass():
    """Quick check of the road download: one small tile in Watertown, MA."""
    prov = OverpassProvider(os.path.join(os.getcwd(), "road_tiles_test"), lambda n: None)
    key = prov.key(42.37, -71.18)
    t0 = time.time()
    log("Testing the Overpass road download with one small area ...")
    try:
        js = prov.fetch_tile(key)
    except FetchFailed as e:
        log("FAILED after %.0f s: %s" % (time.time() - t0, e))
        log("Share this output if you ask for help.")
        return 1
    log("WORKS: %d roads in %.0f s. The script can download road tiles on this PC." % (len(js.get("elements", [])), time.time() - t0))
    return 0


# ----------------------------------------------------------------------------- Places (where you stayed a while)
# A "stay" is a stretch where the device stayed within PLACE_R_M of where the stretch began for at least
# PLACE_DWELL_S. It is found from the GPS fixes alone (no road data needed), so it also catches buildings,
# garages and hotels. The gap between the end of one file and the start of the next counts too when both
# are at the same spot (device switched off while you stayed there).
PLACE_R_M = 75.0
PLACE_DWELL_S = 600.0      # shortest stay that is kept (the map page can hide the shorter ones: 10, 15, 20, 30 ... minutes)
PLACE_MAX_S = 86400.0      # one stay never counts for more than a day in the totals
PLACE_VISIT_M = 150.0      # overlapping stays this close together are one visit
PLACE_MERGE_M = 120.0      # visits this close together are one place
PLACES_VERSION = 1
ORD_1970 = 719163 * 86400.0


def to_epoch(t):
    """explored_update times are seconds since year 1 for text dates, epoch seconds otherwise."""
    return t - ORD_1970 if t >= 1e10 else t


def place_groups_from_rows(rows):
    """[(t_first, lat, lon, t_last)] in time order from load_gps rows (t, lat, lon, type, row)."""
    pts = [r for r in rows if r[0] is not None]
    if not pts:
        return []
    pts.sort(key=lambda r: r[0])
    out = []
    for g in EU.group_rows(pts):
        t0 = g[0]
        t1 = g[3][-1][0]
        if t0 is None:
            continue
        if t1 is None or t1 < t0:
            t1 = t0
        out.append((to_epoch(t0), g[1], g[2], to_epoch(t1)))
    return out


def place_groups_from_cache(z):
    """Same list, from a gps_cache .npz (arrays tf, tl, lat, lon)."""
    tf, tl, la, lo = z["tf"], z["tl"], z["lat"], z["lon"]
    ok = np.isfinite(tf) & np.isfinite(la) & np.isfinite(lo)
    if not ok.any():
        return []
    tf, tl, la, lo = tf[ok], tl[ok], la[ok], lo[ok]
    tl = np.where(np.isfinite(tl), tl, tf)
    tf = np.where(tf >= 1e10, tf - ORD_1970, tf)
    tl = np.where(tl >= 1e10, tl - ORD_1970, tl)
    tl = np.maximum(tl, tf)
    order = np.argsort(tf, kind="stable")
    return list(zip(tf[order].tolist(), la[order].tolist(), lo[order].tolist(), tl[order].tolist()))


def find_stays(groups):
    """[(lat, lon, t0, t1)] for every stay of PLACE_DWELL_S or more. A couple of stray GPS jumps do not break a stay."""
    n = len(groups)
    stays = []
    i = 0
    while i < n:
        a = groups[i]
        j = i
        k = i + 1
        miss = 0
        while k < n:
            g = groups[k]
            if EU.dist_m(a[1], a[2], g[1], g[2]) <= PLACE_R_M:
                j = k
                miss = 0
            else:
                miss += 1
                if miss > 2:
                    break
            k += 1
        t0, t1 = a[0], groups[j][3]
        if j > i or a[3] > a[0]:
            if t1 - t0 >= PLACE_DWELL_S:
                sw = sx = sy = 0.0
                for g in groups[i:j + 1]:
                    w = max(g[3] - g[0], 1.0)
                    sw += w
                    sx += w * g[1]
                    sy += w * g[2]
                stays.append((sx / sw, sy / sw, t0, t1))
                i = j + 1
                continue
        i += 1
    return stays


def cache_key(path, args):
    """Same name load_gps uses for the cache file of this input file."""
    return "%s_%d_a%d_c%d.npz" % (os.path.basename(path).replace("|", "_"), os.path.getsize(path), args.max_alt, args.max_acc)


class Places(object):
    def __init__(self):
        self.stays = []      # [lat, lon, t0, t1]
        self.ends = {}       # file key -> [t0, lat0, lon0, t1, lat1, lon1]

    @staticmethod
    def load(path):
        P = Places()
        try:
            with open(path, "r", encoding="utf-8") as f:
                js = json.load(f)
            if js.get("version") == PLACES_VERSION:
                P.stays = js.get("stays", [])
                P.ends = js.get("ends", {})
        except Exception:
            pass
        return P

    def save(self, path):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": PLACES_VERSION, "stays": self.stays, "ends": self.ends}, f)
        safe_replace(tmp, path)

    def add_file(self, key, groups):
        if not groups:
            return
        for s in find_stays(groups):
            self.stays.append([round(s[0], 6), round(s[1], 6), int(s[2]), int(s[3])])
        a, b = groups[0], groups[-1]
        self.ends[key] = [a[0], a[1], a[2], b[3], b[1], b[2]]


def bridge_stays(ends):
    """Stays between two files: the device was switched off and did not move (same spot within PLACE_R_M)."""
    out = []
    cur = None
    for e in sorted(ends.values(), key=lambda e: e[0]):
        if cur is None:
            cur = e
            continue
        if e[0] > cur[3]:
            if e[0] - cur[3] >= PLACE_DWELL_S and EU.dist_m(cur[4], cur[5], e[1], e[2]) <= PLACE_R_M:
                out.append([(cur[4] + e[1]) / 2.0, (cur[5] + e[2]) / 2.0, int(cur[3]), int(e[0])])
            cur = e
        elif e[3] > cur[3]:
            cur = e            # overlaps (for example a combined export): follow the one that ends last
    return out


def _cell(la, lo):
    return (int(math.floor(la * 200.0)), int(math.floor(lo * 150.0)))


def build_places(P):
    """Stays -> visits (copies of the same stay in two files merged) -> places (nearby visits merged)."""
    stays = sorted([s for s in P.stays if s[3] - s[2] >= PLACE_DWELL_S] + bridge_stays(P.ends), key=lambda s: s[2])
    visits, grid = [], {}
    for la, lo, t0, t1 in stays:
        c = _cell(la, lo)
        hit = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for vi in grid.get((c[0] + dx, c[1] + dy), ()):
                    v = visits[vi]
                    if t0 <= v[3] + 600 and t1 >= v[2] - 600 and EU.dist_m(la, lo, v[0], v[1]) <= PLACE_VISIT_M:
                        hit = v
                        break
                if hit:
                    break
            if hit:
                break
        if hit is not None:
            if (t1 - t0) > hit[4]:
                hit[0], hit[1], hit[4] = la, lo, t1 - t0
            hit[2] = min(hit[2], t0)
            hit[3] = max(hit[3], t1)
        else:
            visits.append([la, lo, t0, t1, t1 - t0])
            grid.setdefault(c, []).append(len(visits) - 1)
    places, pg = [], {}
    for v in sorted(visits, key=lambda v: -(v[3] - v[2])):
        c = _cell(v[0], v[1])
        hit = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for pi in pg.get((c[0] + dx, c[1] + dy), ()):
                    p = places[pi]
                    if EU.dist_m(v[0], v[1], p[0], p[1]) <= PLACE_MERGE_M:
                        hit = p
                        break
                if hit:
                    break
            if hit:
                break
        if hit is not None:
            hit[2].append((int(v[2]), int(v[3])))
        else:
            places.append([v[0], v[1], [(int(v[2]), int(v[3]))]])
            pg.setdefault(c, []).append(len(places) - 1)
    places.sort(key=lambda p: -sum(min(b - a, PLACE_MAX_S) for a, b in p[2]))
    return places


def write_places(P, data_dir, site_dir):
    """Save the state and write site/places.json. Returns the number of places."""
    P.save(os.path.join(data_dir, "places_state.json"))
    pl = build_places(P)
    # v2: every place carries its visits [start, end] (epoch seconds); the map page filters them by minimum stay
    out = {"v": 2, "n": len(pl),
           "p": [[round(p[0], 5), round(p[1], 5), [[a, b] for a, b in sorted(p[2])]] for p in pl]}
    tmp = os.path.join(site_dir, "places.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, separators=(",", ":"))
    safe_replace(tmp, os.path.join(site_dir, "places.json"))
    return len(pl)


def places_from_cache(data_dir):
    """Rebuild the stays of every file ever processed, from the GPS cache (no road data needed)."""
    P = Places()
    cdir = os.path.join(data_dir, "gps_cache")
    names = sorted(n for n in os.listdir(cdir) if n.endswith(".npz")) if os.path.isdir(cdir) else []
    log("Places: reading %d cached files ..." % len(names))
    t0 = time.time()
    for i, n in enumerate(names, 1):
        try:
            P.add_file(n, place_groups_from_cache(npz_read(os.path.join(cdir, n))))
        except Exception as e:
            log("Places: skipped %s (%s)" % (n, e))
        if i % 300 == 0:
            log("  places: %d/%d files, %d stays so far, %.0f s" % (i, len(names), len(P.stays), time.time() - t0))
    return P


def places_rebuild(data_dir, site_dir):
    """--places-rebuild: redo places from the whole cache, refresh meta.json and index.html in the site folder."""
    P = places_from_cache(data_dir)
    n = write_places(P, data_dir, site_dir)
    mp = os.path.join(site_dir, "meta.json")
    try:
        with open(mp, "r", encoding="utf-8") as f:
            meta = json.load(f)
        meta["places"] = n
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(meta, f)
    except Exception as e:
        log("Places: could not update meta.json (%s); run the normal update once" % e)
    page = os.path.join(HERE, "index_roads.html")
    if os.path.isfile(page):
        shutil.copyfile(page, os.path.join(site_dir, "index.html"))
    log("Places: %d places from %d stays in %d files. Written to %s" % (n, len(P.stays), len(P.ends), os.path.join(site_dir, "places.json")))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Road-snapped explored map (test pipeline).")
    ap.add_argument("vault", nargs="*")
    ap.add_argument("--pbf", action="append", default=None)
    ap.add_argument("--no-download", action="store_true")
    ap.add_argument("--test-overpass", action="store_true")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--overpass", action="store_true")
    ap.add_argument("--keep-pbf", action="store_true")
    ap.add_argument("--tile-pause", type=float, default=1.5)
    ap.add_argument("--data", default=None)
    ap.add_argument("--snap-m", type=float, default=25.0)
    ap.add_argument("--fill-m", type=float, default=2000.0)
    ap.add_argument("--fill-s", type=float, default=180.0)
    ap.add_argument("--detour", type=float, default=1.5)
    ap.add_argument("--gap", type=float, default=600.0)
    ap.add_argument("--max-alt", type=float, default=3000.0)
    ap.add_argument("--max-acc", type=float, default=100.0)
    ap.add_argument("--cells", default=None)
    ap.add_argument("--spur-m", type=float, default=60.0)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--reprocess", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--places-rebuild", action="store_true")
    args = ap.parse_args()

    if args.test_overpass:
        return test_overpass()

    desk = os.path.join(os.path.expanduser("~"), "Desktop")
    data_dir = os.path.abspath(args.data or os.path.join(desk if os.path.isdir(desk) else os.getcwd(), "explored_roads_data"))
    site_dir = os.path.join(data_dir, "site")
    os.makedirs(site_dir, exist_ok=True)
    t_start = time.time()

    if args.places_rebuild:
        return places_rebuild(data_dir, site_dir)

    if not args.vault:
        log("Give the vault folder (or files) to process.")
        return 2
    files = []
    for root in args.vault:
        if os.path.isfile(root):
            files.append(root)
        elif os.path.isdir(root):
            for dp, dn, fn in os.walk(root):
                dn.sort()
                for name in fn:
                    low = name.lower()
                    if low.endswith((".csv", ".csv.gz", ".gpx")):
                        files.append(os.path.join(dp, name))
        else:
            log("Not found: %s" % root)
    files.sort(key=lambda p: (os.path.basename(p), p))
    if not files:
        log("No .csv / .csv.gz / .gpx files found.")
        return 2

    man_path = os.path.join(data_dir, "roads_manifest.json")
    state_path = os.path.join(data_dir, "lit_segments.npy")
    manifest = {"version": VERSION, "files": {}, "last": None}
    if not args.rebuild and os.path.isfile(man_path):
        try:
            with open(man_path, "r", encoding="utf-8") as f:
                m = json.load(f)
            if m.get("version") == VERSION:
                manifest = m
        except Exception:
            log("roads_manifest.json unreadable, starting fresh")
    state = np.zeros((0, 4), dtype=np.int32)
    if not args.rebuild and os.path.isfile(state_path):
        state = np.load(state_path)

    def fkey(p):
        return "%s|%d" % (os.path.basename(p), os.path.getsize(p))

    todo = [p for p in files if args.reprocess or fkey(p) not in manifest["files"]]
    log("Found %d files: %d new, %d already done. Saved road segments so far: %d" % (len(files), len(todo), len(files) - len(todo), len(state)))
    if args.limit > 0:
        todo = todo[:args.limit]
        log("--limit: processing only %d files" % len(todo))

    if args.plan:
        counts = count_tiles(files, args, data_dir)
        rep = plan_report(counts, data_dir)
        try:
            need_ = [k for k, c in counts.items() if c >= MIN_TILE_POINTS and not os.path.isfile(os.path.join(data_dir, "road_tiles", "t_%d_%d.npz" % k))]
            regs = load_geofabrik_index(data_dir)
            amap = assign_regions(need_, regs)
            byr = {}
            for k in need_:
                r = amap.get(k)
                byr.setdefault(r["name"] if r else "(outside every region)", []).append(k)
            rep += "\n\nregion files that would be downloaded (tiles to build):\n" + "\n".join(
                "  %s : %d tiles" % (n_, len(v)) for n_, v in sorted(byr.items(), key=lambda kv: -len(kv[1])))
        except Exception as e:
            rep += "\n\n(could not read the Geofabrik region list: %s)" % str(e)[:150]
        os.makedirs(data_dir, exist_ok=True)
        with open(os.path.join(data_dir, "tile_plan.txt"), "w", encoding="utf-8") as f:
            f.write(rep + "\n")
        log("\n" + rep)
        log("\nSaved: %s" % os.path.join(data_dir, "tile_plan.txt"))
        return 0

    lit_acc = []

    def collect(net):
        seg = net.lit_segments()
        if len(seg):
            lit_acc.append(seg)

    def merged_state(st):
        if lit_acc:
            st = norm_segments(np.concatenate([st] + lit_acc))
            del lit_acc[:]
        return st

    if args.pbf:
        prov = PbfProvider(args.pbf, collect)
    else:
        if args.overpass:
            prov = OverpassProvider(os.path.join(data_dir, "road_tiles"), collect, pause=args.tile_pause)
            log("Roads: downloading ~5 km tiles from Overpass (slow, for a few tiles only; cached in %s)" % prov.dir)
        else:
            prov = RegionProvider(data_dir, collect, keep_pbf=args.keep_pbf)
            log("Roads: built from Geofabrik region files, cut into ~5 km tiles (cached in %s)" % prov.dir)
        if args.no_download:
            prov.fetch_tile = lambda key: (_ for _ in ()).throw(FetchFailed("--no-download is set"))

    if isinstance(prov, OverpassProvider) and not args.no_download and todo:
        tile_counts = count_tiles(todo, args, data_dir)
        prov.prefetch(tile_counts, MIN_TILE_POINTS, workers=args.workers)

    pl_path = os.path.join(data_dir, "places_state.json")
    PL = Places() if args.rebuild else Places.load(pl_path)
    if not args.rebuild and not os.path.isfile(pl_path):
        try:
            PL = places_from_cache(data_dir)       # first time: build the history from the GPS cache
        except Exception as e:
            log("Places: history could not be read (%s)" % e)
    T = {"drives": 0, "glitch": 0, "flight": 0, "points": 0, "snapped": 0, "offroad": 0, "bridged": 0, "unbridged": 0, "rows": 0}
    skipped, retry = [], []
    unsnapped_tiles, offroad_sample = {}, []
    last_pos = manifest.get("last")
    for i, p in enumerate(todo, 1):
        name = os.path.basename(p)
        try:
            gstats = {}
            rows = load_gps(p, args, os.path.join(data_dir, "gps_cache"), gstats)
            T["rows"] += gstats.get("rows", 0)
            try:
                PL.add_file(cache_key(p, args), place_groups_from_rows(rows))
            except Exception as e:
                log("Places: %s skipped (%s)" % (name, e))
            match_file(prov, rows, args, T, unsnapped_tiles, offroad_sample)
            if rows:
                last_pos = {"lat": rows[-1][1], "lon": rows[-1][2]}
        except FetchFailed as e:
            retry.append(p)
            log("[%d/%d] road data not available for %s (%s); it will be retried next run" % (i, len(todo), name, e))
            continue
        except Exception as e:
            skipped.append((p, str(e)))
            log("[%d/%d] SKIPPED %s (%s)" % (i, len(todo), name, e))
            continue
        manifest["files"][fkey(p)] = 1
        if i % 200 == 0 or i == len(todo):
            log("[%d/%d] %.0f s, snapped %d of %d points, %d route-bridged gaps" % (
                i, len(todo), time.time() - t_start, T["snapped"], T["points"], T["bridged"]))
        if i % 500 == 0:
            for n_ in prov.all_nets():
                collect(n_)
            state = merged_state(state)
            np.save(state_path, state)
            manifest["last"] = last_pos
            with open(man_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f)

    for n_ in prov.all_nets():
        collect(n_)
    state = merged_state(state)
    np.save(state_path, state)
    manifest["last"] = last_pos
    with open(man_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f)

    try:
        nplaces = write_places(PL, data_dir, site_dir)
    except Exception as ex:
        nplaces = 0
        log("Places: not written (%s)" % ex)
    log("Chaining %d segments into lines ..." % len(state))
    polys = build_polylines(state, args.spur_m)
    npoly = write_roads_bin(polys, os.path.join(site_dir, "roads.bin"))
    km = seg_km(state)
    if len(state):
        bbox = [state[:, [1, 3]].min() * 1e-6, state[:, [0, 2]].min() * 1e-6,
                state[:, [1, 3]].max() * 1e-6, state[:, [0, 2]].max() * 1e-6]
    else:
        bbox = None
    cells_src = args.cells or os.path.join(desk, "explored_data", "cells.bin")
    has_cells = os.path.isfile(cells_src)
    if has_cells:
        shutil.copyfile(cells_src, os.path.join(site_dir, "cells.bin"))
    meta = {"version": VERSION, "segments": int(len(state)), "lines": int(npoly), "km": round(km, 1),
            "bbox": bbox, "updated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "cells": bool(has_cells),
            "files": len(manifest["files"]), "places": nplaces,
            "last": [last_pos["lat"], last_pos["lon"]] if last_pos else None}
    with open(os.path.join(site_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    page = os.path.join(HERE, "index_roads.html")
    if os.path.isfile(page):
        shutil.copyfile(page, os.path.join(site_dir, "index.html"))
    else:
        log("WARNING: index_roads.html not found next to this script, so site/index.html was not written")

    tiles = sorted(unsnapped_tiles.items(), key=lambda kv: -kv[1])[:12]
    lines = []
    lines.append("explored_roads report  %s" % meta["updated"])
    lines.append(prov.stats())
    if retry:
        lines.append("%d files could not get road data (download problem) and will be retried next run, e.g. %s" % (len(retry), os.path.basename(retry[0])))
    lines.append("files processed this run: %d  (skipped: %d)   total files in state: %d" % (len(todo) - len(skipped) - len(retry), len(skipped), meta["files"]))
    lines.append("rows read %d, drives %d, glitch points dropped %d, flights skipped %d" % (T["rows"], T["drives"], T["glitch"], T["flight"]))
    lines.append("GPS points used %d: on a road %d (%.1f%%), no road within %.0f m %d" % (
        T["points"], T["snapped"], 100.0 * T["snapped"] / max(1, T["points"]), args.snap_m, T["offroad"]))
    lines.append("gaps joined along a real road route: %d   gaps left dark (too long / too slow / no short route): %d" % (T["bridged"], T["unbridged"]))
    lines.append("places (stays of %d min or more): %d" % (int(PLACE_DWELL_S // 60), nplaces))
    lines.append("RESULT: %d lit road segments, %.1f km of road, %d drawn lines" % (len(state), km, npoly))
    lines.append("short dead-end spurs hidden from the map (under %.0f m): %d" % (args.spur_m, getattr(build_polylines, "spurs", 0)))
    lines.append("settings: snap %.0f m, fill %.0f m / %.0f s, detour %.2f" % (args.snap_m, args.fill_m, args.fill_s, args.detour))
    if tiles:
        lines.append("most off-road points by 0.1 degree tile (lat, lon): " + "; ".join("%.1f,%.1f=%d" % (k[0] / 10.0, k[1] / 10.0, v) for k, v in tiles))
        lines.append("   (off-road points in tiles with very few GPS fixes are skipped on purpose: not worth downloading a tile for a stray point)")
    if offroad_sample:
        lines.append("sample off-road points: " + "; ".join("%.5f,%.5f" % s for s in offroad_sample[:12]))
    for p, why in skipped[:20]:
        lines.append("SKIPPED %s: %s" % (p, why))
    lines.append("elapsed %.0f s" % (time.time() - t_start))
    rep = "\n".join(lines)
    with open(os.path.join(data_dir, "roads_report.txt"), "w", encoding="utf-8") as f:
        f.write(rep + "\n")
    log("\n" + rep)
    log("\nSite folder (view locally):  %s" % site_dir)
    log("Report:                       %s" % os.path.join(data_dir, "roads_report.txt"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped. Everything saved so far is kept; run the same command again to continue.", flush=True)
        os._exit(130)
