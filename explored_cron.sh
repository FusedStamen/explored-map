#!/usr/bin/env bash
# explored_cron.sh - pause or resume the explored updater cron job.
#
# Run on the Pi:
#     bash explored_cron.sh pause     # stops the every-10-minute explored run
#     bash explored_cron.sh resume    # turns it back on
#     bash explored_cron.sh status    # just shows the current line
#
# It only touches the one cron line that contains "explored_pi.sh run".
# A copy of your crontab is saved first as ~/crontab_backup_<date>.txt.
# Nothing else is changed. Output is printed on screen; nothing to send back
# unless it shows an error.

set -u
action="${1:-status}"
pattern='explored_pi.sh run'

current="$(crontab -l 2>/dev/null)"
if [ -z "$current" ]; then
    echo "No crontab found for this user."
    exit 1
fi

if [ "$action" = "status" ]; then
    echo "$current" | grep -n "$pattern" || echo "No explored line found."
    exit 0
fi

backup="$HOME/crontab_backup_$(date +%Y%m%d_%H%M%S).txt"
echo "$current" > "$backup"
echo "Saved a copy of the crontab to $backup"

case "$action" in
    pause)
        # comment out the line unless it is already commented
        new="$(echo "$current" | sed -E "/$pattern/ { /^[[:space:]]*#/! s/^/#PAUSED# / }")"
        ;;
    resume)
        new="$(echo "$current" | sed -E "s/^#PAUSED# //")"
        ;;
    *)
        echo "Use: pause, resume or status"; exit 1
        ;;
esac

echo "$new" | crontab -
echo "Done. Explored line now:"
crontab -l | grep -n "$pattern"
