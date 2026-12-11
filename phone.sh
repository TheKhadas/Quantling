#!/bin/zsh
# Phone access over Tailscale (private: only your own devices can open it).
#   ./phone.sh        publish both dashboards on your tailnet and print the links
#   ./phone.sh off    stop publishing
TS=$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)
[ -x "$TS" ] || { echo "Tailscale isn't installed: get it from https://tailscale.com/download/mac and sign in."; exit 1; }
if [ "$1" = "off" ]; then "$TS" serve reset && echo "Phone access turned off."; exit; fi
"$TS" serve --bg --https=443 http://127.0.0.1:8050 && "$TS" serve --bg --https=8443 http://127.0.0.1:8051 || exit 1
HOST=$("$TS" status --json | /usr/bin/python3 -c "import sys,json; print(json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))")
echo "Memecoins: https://$HOST/"
echo "Crypto:    https://$HOST:8443/"
