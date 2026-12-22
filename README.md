# Explored map

A self-hosted "explored" map built from your own wardrive logs. Your GPS tracks are snapped to real roads and drawn as green coverage. A second layer marks places where you stayed 10 minutes or more (venues, hotels, home). New drives arrive on their own from the Biscuit app and the map updates within about 10 minutes.

It runs on a Raspberry Pi (tested on a Pi 5, Debian trixie, Python 3.13) and needs no cloud account beyond a free Cloudflare tunnel if you want to reach it from outside your home.

![Explored map: green coverage snapped to roads](explored-map.png)

Inspired by Biscuit's explored map and by Hedge's idea of seeing everywhere you have been.

## How it works

```
Biscuit (phone)
   |  HTTP POST, secret token in a header
   v
Cloudflare tunnel  ->  explored_receiver.py (on the Pi, port 8787)
                          |  checks token, rejects duplicates
                          v
                       ~/explored/inbox            (WiGLE CSV / GPX)
                       ~/explored/inbox_json       (Biscuit JSON, saved only)
                          |  every 10 minutes (cron): explored_pi.sh run
                          v
                       explored_roads.py  -> snaps GPS to OpenStreetMap roads,
                          |                  finds stays, writes the map files
                          v
                       site/  (index.html, roads.bin, meta.json, places.json)
                          |  served by any static web server behind a login
                          v
                       your browser
```

Processed files move to `~/explored/done`. Nothing is deleted.

## Files

| File | What it does |
|---|---|
| `explored_pi.sh` | One script for the Pi: `setup`, `run`, `status`, `places`, `receiver-install`, `receiver-status` |
| `explored_roads.py` | Reads the logs, snaps them to roads, finds stays, writes the site files |
| `explored_update.py` | Log parsing helpers used by `explored_roads.py` |
| `index_roads.html` | The map page (Leaflet, one file) |
| `explored_receiver.py` | Upload receiver for Biscuit's Custom Endpoint (standard library only) |
| `explored_dates.py`, `dates.html` | Optional date page: month sliders, repeat coloring and a monthly chart |
| `explored_cron.sh` | Optional: pause, resume or check the 10 minute cron line |

## Install on the Pi

1. Put `explored_pi.sh`, `explored_roads.py`, `explored_update.py`, `index_roads.html` and `explored_receiver.py` in `~/explored/`.
2. `bash ~/explored/explored_pi.sh setup` installs the Python packages, makes the folders and adds the 10 minute cron check.
3. Serve the folder `~/docker/explored/site` (or change `SITE` at the top of `explored_pi.sh`) with any static web server **behind a login**. The map shows where you live and travel.
4. Put your existing logs in `~/explored/inbox`. The first run downloads road data for the areas you drove, which can take a while. Each region is downloaded once and cached.
5. After the first run, `bash ~/explored/explored_pi.sh places` builds the Places layer from your whole history.

## Date page (optional)

`/dates.html` shows your roads by month: From and To sliders, a "Show repeats" mode that colors each road by the number of months you drove it, and a Months chart of first-time and repeat distance.

1. Copy `explored_dates.py` and `dates.html` to `~/explored/`.
2. After the main map has been built, run `cd ~/explored && python3 explored_dates.py`. `python3 explored_dates.py status` shows progress.

It does not update by itself. Run it again after new drives; it reads only new files. It only reads the main map's data.

## Receive drives from Biscuit

1. Copy `explored_receiver.py` to `~/explored/`, then run `bash ~/explored/explored_pi.sh receiver-install`. It creates a random token in `~/explored/receiver_token`, starts a systemd service, and prints the token.
2. Give the receiver a public HTTPS address, for example a Cloudflare tunnel public hostname pointing to `http://<pi address>:8787`.
3. In Biscuit, add a Custom Endpoint:
   - URL `https://<your host>/upload`, method POST, body multipart, file field `file`
   - Payloads: WiGLE CSV on. Biscuit JSON on if you want it saved (see below)
   - Extra header `Authorization` with value `Bearer <your token>`, authentication type None
4. Tap Send test upload (it should report 200, nothing is saved), then turn on Auto-upload.

The receiver answers 200 (saved or test), 400 (unrecognised file), 401 (wrong token), 409 (exact duplicate), 413 (over 200 MB). `bash ~/explored/explored_pi.sh receiver-status` shows its last log lines.

## Places layer

A stay is 10 minutes or more within about 75 m of the same spot. It is found from GPS fixes alone, so it also catches buildings, garages and hotels. If one file ends and the next starts at the same spot after a gap, that counts as a stay too. The Stay button on the map hides short stays (10, 15, 20, 30, 60, 120 minutes). Tap a dot for visits, time spent, and first and last dates. Places have no names.

## Biscuit JSON and ADS-B

With the JSON payload on, the receiver saves each Biscuit JSON file untouched in `~/explored/inbox_json`. The map does not read those files. Biscuit's JSON carries ADS-B sightings, and a converter for them lives in the separate project [biscuit-adsb](https://github.com/FusedStamen/biscuit-adsb).

## Security notes

- The upload address is protected only by the token. Keep `receiver_token` private and never commit it. Use a different token per person.
- Keep the map itself behind a login.
- `.gitignore` excludes logs, state, tokens and road data. Check `git status` before every push.

## Known limits

- Stays and places are guesses from GPS alone. Indoors, a stale GPS fix can look like a stay.
- Roads come from OpenStreetMap extracts (Geofabrik). Areas with very few GPS fixes are skipped on purpose.
- Tested on one setup. Expect rough edges.
