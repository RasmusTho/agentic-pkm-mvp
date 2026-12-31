#!/usr/bin/env bash
# Install the hourly TARS storage alert on the control Mac (#6736).
# TARS_SSH_HOST is the SSH alias of the TARS host in ~/.ssh/config.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.yggdrasil.tars-pool-probe.plist"

mkdir -p "$HOME/bin" "$HOME/Library/LaunchAgents"
install -m 0644 "$HERE/notification_channels.py" "$HOME/bin/notification_channels.py"
install -m 0755 "$HERE/tars_pool_probe.py" "$HOME/bin/tars_pool_probe.py"
sed -e "s#__PROBE__#$HOME/bin/tars_pool_probe.py#g" \
    -e "s#__SSH_HOST__#${TARS_SSH_HOST:-tars}#g" \
    "$HERE/com.yggdrasil.tars-pool-probe.plist" >"$PLIST"
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "TARS storage alert installed; log: /tmp/yggdrasil-tars-pool-probe.log"
