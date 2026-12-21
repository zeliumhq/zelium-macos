#!/bin/bash
# The runner's memory, swap and disk every INTERVAL seconds, in the log of the step that starts it
# in the background (the build's): how near the links come to the 14 GiB of macos-26-intel.
#
#   memwatch.sh INTERVAL
#
# Written for the bash 3.2 that macOS ships.
set -uo pipefail

interval="${1:-60}"
page="$(sysctl -n hw.pagesize 2>/dev/null || echo 4096)"
total=$(( $(sysctl -n hw.memsize 2>/dev/null || echo 0) / 1048576 ))
while :; do
    vm_stat | awk -v page="$page" -v total="$total" -v stamp="$(date -u '+%H:%M:%S')" '
        /^Pages free/ { free = $3 }
        /^Pages active/ { active = $3 }
        /^Pages wired down/ { wired = $4 }
        /^Pages occupied by compressor/ { compressed = $5 }
        END {
            mib = page / 1048576
            printf "memwatch %s: %d MiB total, free %d, active %d, wired %d, compressed %d MiB\n",
                stamp, total, free * mib, active * mib, wired * mib, compressed * mib
        }'
    echo "memwatch: $(sysctl -n vm.swapusage 2>/dev/null); disk $(df -h /System/Volumes/Data | awk 'NR == 2 { print $4 " free" }')"
    sleep "$interval"
done
