#!/bin/sh
# Paper trading unless SNIPE_LIVE is exactly LIVE.
[ "$SNIPE_LIVE" = LIVE ] || exec ds snipe

# Without a volume, a restart would forget what was bought and never sell it.
if ! mountpoint -q "$HOME/.dexscreener-cli"; then
    echo "Not starting: attach a volume at $HOME/.dexscreener-cli first" >&2
    exit 1
fi
exec ds snipe --live --amount "${SNIPE_AMOUNT:-0.01}" <<EOF
LIVE
EOF
