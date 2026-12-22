#!/usr/bin/env python3
"""
explored_dates.py - adds WHEN to the explored map (month by month). Preview page: /dates.html
The normal map (index.html, roads.bin, lit_segments.npy) is only read, never changed.

Put this file and dates.html in ~/explored on the Pi, then:
    python3 explored_dates.py            build (runs in the background; later runs only add new drives)
    python3 explored_dates.py status     show progress - share this if you ask for help
"""
import argparse, fcntl, glob, json, os, sys, time, datetime as dt

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
SITE = os.path.expanduser("~/docker/explored/site")
LOG = os.path.join(BASE, "dates.log")
PAIRS = os.path.join(DATA, "dates_pairs.npy")     # rows: lat1, lon1, lat2, lon2, month (year*12 + month-1)
DONE = os.path.join(DATA, "dates_done.json")

VENV = os.path.join(BASE, "venv", "bin", "python")
if os.path.isfile(VENV) and os.path.abspath(sys.prefix) != os.path.join(BASE, "venv"):
    os.execv(VENV, [VENV, "-u", os.path.abspath(__file__)] + sys.argv[1:])

if sys.argv[1:] == ["status"]:
    if os.path.isfile(LOG):
        print("".join(open(LOG, errors="replace").readlines()[-25:]), end="")
    else:
        print("Nothing has run yet.")
    sys.exit(0)

sys.path.insert(0, BASE)
import numpy as np
import explored_roads as R
import explored_update as EU


def month_of(t):
    """Month number, or -1 when there is no usable date."""
    if t is None or t != t:
        return -1
    try:
        d = EU.to_utc(t)
    except (OverflowError, ValueError):
        return -1
    if d.year < 2015 or d > dt.datetime.now() + dt.timedelta(days=2):
        return -1
    return d.year * 12 + d.month - 1


class Recorder:
    """Stands in for net.lit: remembers which road pieces the current file/month touched."""
    def __init__(self):
        self.ids = set()

    def __setitem__(self, e, v):
        self.ids.add(e)


def quantize(net, ids):
    ids = np.fromiter(ids, dtype=np.int64, count=len(ids))
    a, b = net.ea[ids], net.eb[ids]
    s = np.column_stack([np.rint(net.nlat[a] * 1e6), np.rint(net.nlon[a] * 1e6),
                         np.rint(net.nlat[b] * 1e6), np.rint(net.nlon[b] * 1e6)]).astype(np.int64)
    return R.norm_segments(s)


def view(a):
    """(n,4) int32 rows as one comparable value each."""
    a = np.ascontiguousarray(a, dtype=np.int32)
    return a.view([("a", "<i4"), ("b", "<i4"), ("c", "<i4"), ("d", "<i4")]).ravel()


def collect_dates(args, data, pairs, done):
    prov = R.RegionProvider(data, lambda net: None)
    prov.cap = 60                                  # keep memory low on the Pi
    real_get = prov.get
    used = []

    def get(key):
        net = real_get(key)
        if net is not None:
            if not isinstance(net.lit, Recorder):
                net.lit = Recorder()
            used.append(net)
        return net
    prov.get = get

    cache = os.path.join(data, "gps_cache")
    todo = sorted(p for p in glob.glob(os.path.join(cache, "*.npz")) if not p.endswith(".tmp.npz"))
    for root in (os.path.join(args.base, "done"), os.path.join(args.base, "inbox")):
        for dp, _, names in os.walk(root):
            todo += sorted(os.path.join(dp, n) for n in names if n.lower().endswith(".gpx"))
    todo = [p for p in todo if os.path.basename(p) not in done]
    R.log("%d drive files to read (%d already done)" % (len(todo), len(done)))

    new, failed, t0 = [], 0, time.time()
    T = {k: 0 for k in ("drives", "glitch", "flight", "points", "snapped", "offroad", "bridged", "unbridged", "rows")}

    def save():
        nonlocal pairs, new
        if new:
            pairs = np.unique(np.concatenate([pairs] + new), axis=0)
            new = []
        np.save(PAIRS + ".tmp.npy", pairs)
        os.replace(PAIRS + ".tmp.npy", PAIRS)
        with open(DONE, "w") as f:
            json.dump(sorted(done), f)

    for i, p in enumerate(todo, 1):
        try:
            if p.endswith(".gpx"):
                rows = R.read_gpx(p)
            else:
                z = R.npz_read(p)
                rows = []
                for a, b, y, x in zip(z["tf"].tolist(), z["tl"].tolist(), z["lat"].tolist(), z["lon"].tolist()):
                    a = None if a != a else a
                    b = None if b != b else b
                    rows.append((a, y, x, "?", None))
                    if a is not None and b is not None and b != a:
                        rows.append((b, y, x, "?", None))
            by_month = {}
            for r in rows:
                by_month.setdefault(month_of(r[0]), []).append(r)
            for m, part in sorted(by_month.items()):
                del used[:]
                R.match_file(prov, part, args, T, {}, [])
                for net in {id(n): n for n in used}.values():
                    if net.lit.ids:
                        if m >= 0:
                            seg = quantize(net, net.lit.ids)
                            new.append(np.column_stack([seg, np.full(len(seg), m, dtype=np.int32)]).astype(np.int32))
                        net.lit.ids = set()
            done.add(os.path.basename(p))
        except R.FetchFailed:
            failed += 1
        except Exception as e:
            failed += 1
            R.log("skipped %s (%s)" % (os.path.basename(p), e))
        if i % 200 == 0:
            save()
            left = (time.time() - t0) / i * (len(todo) - i)
            R.log("%d/%d files, about %.0f min left" % (i, len(todo), left / 60))
    save()
    if failed:
        R.log("%d files could not be read (no saved road data or bad file); they are retried next run" % failed)
    return pairs


def write_site(args, pairs, data, site):
    state = np.load(os.path.join(data, "lit_segments.npy"))
    R.log("Drawing lines ...")
    # which pieces the normal map actually draws (it hides short junction stubs)
    shown = []
    for pl in R.build_polylines(state, 60.0):
        for p, q in zip(pl, pl[1:]):
            shown.append((p[0], p[1], q[0], q[1]))
    shown = R.norm_segments(np.array(shown, dtype=np.int64))

    # month bit mask per drawn piece; pieces with no date stay 0 and only show under "All time"
    valid = pairs[pairs[:, 4] >= 0]
    base = int(valid[:, 4].min()) if len(valid) else 0
    nmonths = int(valid[:, 4].max()) - base + 1 if len(valid) else 1
    words = (nmonths + 31) // 32
    mask = np.zeros((len(shown), words), dtype=np.uint32)
    sv = view(shown)
    order = np.argsort(sv, order=("a", "b", "c", "d"))
    sorted_sv = sv[order]
    if len(valid):
        pv = view(valid[:, :4])
        pos = np.minimum(np.searchsorted(sorted_sv, pv), len(sorted_sv) - 1)
        hit = sorted_sv[pos] == pv
        rows = order[pos[hit]]
        m = valid[hit, 4] - base
        np.bitwise_or.at(mask, (rows, m // 32), np.left_shift(np.uint32(1), (m % 32).astype(np.uint32)))

    masks, inv = np.unique(mask, axis=0, return_inverse=True)
    inv = np.asarray(inv).ravel()
    by = np.argsort(inv, kind="stable")
    cuts = np.searchsorted(inv[by], np.arange(len(masks) + 1))
    polys, idx = [], []
    for k in range(len(masks)):
        for pl in R.build_polylines(shown[by[cuts[k]:cuts[k + 1]]], 0.0):
            # same splitting rule as write_roads_bin, so line number -> month mask stays in step
            cur = [pl[0]]
            for p in pl[1:]:
                if abs(p[0] - cur[-1][0]) > 32000 or abs(p[1] - cur[-1][1]) > 32000 or len(cur) >= 50000:
                    if len(cur) >= 2:
                        polys.append(cur)
                        idx.append(k)
                    cur = [p]
                else:
                    cur.append(p)
            if len(cur) >= 2:
                polys.append(cur)
                idx.append(k)
    os.makedirs(site, exist_ok=True)
    n = R.write_roads_bin(polys, os.path.join(site, "dates.bin"))
    assert n == len(idx)
    info = {"base": base, "months": nmonths, "masks": masks.tolist(), "idx": idx,
            "updated": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}
    with open(os.path.join(site, "dates.json.tmp"), "w") as f:
        json.dump(info, f, separators=(",", ":"))
    os.replace(os.path.join(site, "dates.json.tmp"), os.path.join(site, "dates.json"))
    with open(os.path.join(args.base, "dates.html"), "rb") as f:
        page = f.read()
    with open(os.path.join(site, "dates.html"), "wb") as f:
        f.write(page)

    bits = np.zeros(len(shown), dtype=np.int64)
    for w in range(words):
        for b in range(32):
            bits += (mask[:, w] >> np.uint32(b)) & 1

    def km(sel):
        return R.seg_km(shown[sel])
    total = km(slice(None))
    R.log("RESULT: %.0f km drawn, %s to %s" % (total, "%d-%02d" % (base // 12, base % 12 + 1),
          "%d-%02d" % ((base + nmonths - 1) // 12, (base + nmonths - 1) % 12 + 1)))
    R.log("  no date found: %.0f km" % km(bits == 0))
    R.log("  driven in 1 month only: %.0f km | 2-3 months: %.0f km | 4-6: %.0f km | 7 or more: %.0f km" % (
        km(bits == 1), km((bits >= 2) & (bits <= 3)), km((bits >= 4) & (bits <= 6)), km(bits >= 7)))
    R.log("DONE. Open /dates.html on your explored map site")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--data", default=DATA)
    ap.add_argument("--site", default=SITE)
    ap.add_argument("--foreground", action="store_true")
    a = ap.parse_args()
    global PAIRS, DONE
    PAIRS = os.path.join(a.data, "dates_pairs.npy")
    DONE = os.path.join(a.data, "dates_done.json")
    for need in (os.path.join(a.base, "dates.html"), os.path.join(a.data, "lit_segments.npy"), os.path.join(a.data, "gps_cache")):
        if not os.path.exists(need):
            sys.exit("Missing: %s" % need)
    lock = open(os.path.join(a.base, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)     # same lock as the 10 minute inbox check
    except OSError:
        sys.exit("The map updater (or this script) is running right now. Try again in a few minutes.")
    if not a.foreground:
        print("Started in the background; you can close PuTTY. Check with:  python3 explored_dates.py status")
        if os.fork():
            os._exit(0)
        os.setsid()
        log = open(LOG, "a")
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    R.log("=== %s start" % dt.datetime.now().strftime("%Y-%m-%d %H:%M"))
    args = argparse.Namespace(base=a.base, snap_m=25.0, fill_m=2000.0, fill_s=180.0, detour=1.5, gap=600.0,
                              max_alt=3000.0, max_acc=100.0)
    pairs = np.load(PAIRS) if os.path.isfile(PAIRS) else np.zeros((0, 5), dtype=np.int32)
    done = set(json.load(open(DONE))) if os.path.isfile(DONE) and os.path.isfile(PAIRS) else set()
    pairs = collect_dates(args, a.data, pairs, done)
    write_site(args, pairs, a.data, a.site)


if __name__ == "__main__":
    main()
