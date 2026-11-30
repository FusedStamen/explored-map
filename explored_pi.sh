#!/bin/bash
# explored_pi.sh - one script for the Pi side of the explored map.
#
#   ./explored_pi.sh setup    one time: installs Python bits, makes folders, adds a 10 minute cron check
#   ./explored_pi.sh run      process whatever is in the inbox now, then update the live map
#   ./explored_pi.sh status   show the last lines of the log and what is waiting in the inbox
#   ./explored_pi.sh places   rebuild the Places layer from all past drives (once after adding the feature) and update the live map
#   ./explored_pi.sh receiver-install   one time: start the Biscuit upload receiver (needs explored_receiver.py in this folder)
#   ./explored_pi.sh receiver-status    show if the receiver is running and its last log lines
#
# Folder layout (all under ~/explored):
#   explored_roads.py, explored_update.py, index_roads.html   the scripts (copied from your PC)
#   inbox/     DROP NEW FILES HERE (WiGLE vault CSVs, Biscuit .gpx/.csv, any subfolders)
#   done/      files move here after they were processed OK (nothing is deleted)
#   data/      state: road_tiles, gps_cache, lit_segments.npy, roads_manifest.json (copied once from your PC)
#   update.log log of every run
#
# The live map folder is SITE below. Only index.html, roads.bin, meta.json and places.json are written there.

BASE="$HOME/explored"
SITE="$HOME/docker/explored/site"
VENV="$BASE/venv"
LOG="$BASE/update.log"
LOCK="$BASE/.lock"

cmd="${1:-run}"

if [ "$cmd" = "setup" ]; then
  set -e
  mkdir -p "$BASE/inbox" "$BASE/done" "$BASE/data"
  sudo apt-get update
  sudo apt-get install -y python3-venv python3-numpy python3-scipy
  if [ ! -d "$VENV" ]; then
    python3 -m venv --system-site-packages "$VENV"
  fi
  "$VENV/bin/pip" install --upgrade pip
  "$VENV/bin/pip" install osmium certifi
  "$VENV/bin/python" -c "import numpy, scipy, osmium, certifi; print('python packages OK')"
  # cron: check the inbox every 10 minutes (run does nothing if the inbox is empty)
  SELF="$BASE/explored_pi.sh"
  chmod +x "$SELF"
  ( crontab -l 2>/dev/null | grep -v "explored_pi.sh" ; echo "*/10 * * * * $SELF run >/dev/null 2>&1" ) | crontab -
  echo "Setup done. Inbox: $BASE/inbox"
  exit 0
fi

if [ "$cmd" = "receiver-install" ]; then
  set -e
  [ -f "$BASE/explored_receiver.py" ] || { echo "Put explored_receiver.py in $BASE first."; exit 1; }
  if [ ! -s "$BASE/receiver_token" ]; then
    "$VENV/bin/python" -c "import secrets; print(secrets.token_urlsafe(24))" > "$BASE/receiver_token"
    chmod 600 "$BASE/receiver_token"
    echo "New token created in $BASE/receiver_token"
  fi
  sudo tee /etc/systemd/system/explored-receiver.service >/dev/null <<UNIT
[Unit]
Description=explored upload receiver (Biscuit)
After=network-online.target

[Service]
User=$(id -un)
Environment=HOME=$HOME
ExecStart=$VENV/bin/python $BASE/explored_receiver.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  sudo systemctl daemon-reload
  sudo systemctl enable --now explored-receiver
  sleep 2
  echo "service: $(systemctl is-active explored-receiver)"
  echo "health check: $(curl -s http://127.0.0.1:8787/health)"
  echo
  echo "Your upload token (put it in Biscuit as the header  Authorization: Bearer <token> ):"
  cat "$BASE/receiver_token"
  exit 0
fi

if [ "$cmd" = "receiver-status" ]; then
  systemctl is-active explored-receiver
  echo "--- last log lines:"
  tail -n 20 "$BASE/receiver.log" 2>/dev/null
  echo "--- waiting in inbox: $(find "$BASE/inbox" -type f | wc -l)"
  exit 0
fi

if [ "$cmd" = "places" ]; then
  cd "$BASE" || exit 1
  exec 9>"$LOCK"
  flock -n 9 || { echo "An update is running right now. Try again in a few minutes."; exit 1; }
  "$VENV/bin/python" -u explored_roads.py --places-rebuild --data "$BASE/data" 2>&1 | tee -a "$LOG"
  if [ -s "$BASE/data/site/places.json" ]; then
    mkdir -p "$SITE"
    cp "$BASE/data/site/index.html" "$BASE/data/site/meta.json" "$BASE/data/site/places.json" "$SITE/"
    echo "live map updated in $SITE (reload the page)"
  else
    echo "places.json was not written (see lines above)"
  fi
  exit 0
fi

if [ "$cmd" = "status" ]; then
  echo "--- waiting in inbox:"
  find "$BASE/inbox" -type f | wc -l
  echo "--- last log lines:"
  tail -n 25 "$LOG" 2>/dev/null
  exit 0
fi

if [ "$cmd" != "run" ]; then
  echo "usage: $0 setup | run | status | places | receiver-install | receiver-status"
  exit 1
fi

# only one run at a time (cron fires every 10 minutes, big runs can take hours)
exec 9>"$LOCK"
flock -n 9 || exit 0

cd "$BASE" || exit 1

# files that have not been touched for 2 minutes (so a file still uploading is left alone)
LIST="$(mktemp)"
find "$BASE/inbox" -type f ! -name '*.part' ! -name '*.tmp' ! -name '.*' -mmin +2 > "$LIST"
if [ ! -s "$LIST" ]; then
  rm -f "$LIST"
  exit 0
fi

{
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') run start, $(wc -l < "$LIST") file(s) in inbox"
  "$VENV/bin/python" -u explored_roads.py "$BASE/inbox" --data "$BASE/data"
  RC=$?
  echo "=== exit code $RC"
  if [ $RC -eq 0 ] && [ -s "$BASE/data/site/roads.bin" ]; then
    mkdir -p "$SITE"
    cp "$BASE/data/site/index.html" "$BASE/data/site/roads.bin" "$BASE/data/site/meta.json" "$SITE/"
    [ -s "$BASE/data/site/places.json" ] && cp "$BASE/data/site/places.json" "$SITE/"
    echo "live map updated in $SITE"
    # move the processed files to done/ keeping their sub folder names
    while IFS= read -r f; do
      rel="${f#$BASE/inbox/}"
      mkdir -p "$BASE/done/$(dirname "$rel")"
      mv -f "$f" "$BASE/done/$rel"
    done < "$LIST"
    find "$BASE/inbox" -mindepth 1 -type d -empty -delete
    echo "processed files moved to $BASE/done"
  else
    echo "NOT updating the live map and leaving the inbox as is (see lines above)"
  fi
} >> "$LOG" 2>&1

rm -f "$LIST"
