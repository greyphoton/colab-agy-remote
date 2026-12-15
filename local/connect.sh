#!/usr/bin/env bash
# macOS / Linux helper to launch the Colab notebook or connect to `agy` remotely.
#
# Examples:
#   ./local/connect.sh open YOUR_USER/colab-agy-remote
#   ./local/connect.sh tailscale colab-agy
#   ./local/connect.sh cloudflare random-words.trycloudflare.com
#   ./local/connect.sh ngrok 0.tcp.ngrok.io 12345
set -euo pipefail

MODE="${1:-tailscale}"
TARGET="${2:-colab-agy}"
PORT="${3:-22}"

case "$MODE" in
  open)
    URL="https://colab.research.google.com/github/${TARGET}/blob/main/notebooks/launch_session.ipynb"
    echo "Opening: $URL"
    if command -v xdg-open >/dev/null 2>&1; then
      xdg-open "$URL"
    elif command -v open >/dev/null 2>&1; then
      open "$URL"
    else
      echo "Open this URL in your browser: $URL"
    fi
    ;;
  tailscale)
    exec ssh -t "root@${TARGET}" "agy-attach"
    ;;
  cloudflare)
    if ! command -v cloudflared >/dev/null 2>&1; then
      echo "Error: install cloudflared first (https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)" >&2
      exit 1
    fi
    exec ssh -t -o "ProxyCommand=cloudflared access ssh --hostname %h" "root@${TARGET}" "agy-attach"
    ;;
  ngrok)
    exec ssh -t -p "$PORT" "root@${TARGET}" "agy-attach"
    ;;
  *)
    echo "Usage: $0 {open <owner/repo>|tailscale <host>|cloudflare <host>|ngrok <host> <port>}" >&2
    exit 1
    ;;
esac
