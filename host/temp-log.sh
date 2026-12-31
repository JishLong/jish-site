#!/bin/sh
# Logs CPU, chipset, board and Wi-Fi temperatures once a minute to a CSV file.
F=/home/jish/temp-logs/temps.csv
mkdir -p /home/jish/temp-logs
[ -s "$F" ] || echo "time,cpu_c,chipset_c,board_c,wifi_c,sen1_c,sen3_c" > "$F"
get() {
  for z in /sys/class/thermal/thermal_zone*; do
    if [ "$(cat "$z/type")" = "$1" ]; then echo $(( $(cat "$z/temp") / 1000 )); return; fi
  done
  echo ""
}
while true; do
  echo "$(date -Is),$(get x86_pkg_temp),$(get pch_cannonlake),$(get acpitz),$(get iwlwifi_1),$(get SEN1),$(get SEN3)" >> "$F"
  sleep 60
done
