#!/usr/bin/env bash
# Generate a base64-encoded rclone.conf (RCLONE_CONFIG_B64) for YOUR personal Google Drive,
# so Colab Pro running on another Google account syncs directly to YOUR personal Drive.
#
# Usage:
#   ./local/setup_rclone.sh                 # standard `drive` scope
#   ./local/setup_rclone.sh --isolated      # strict `drive.file` scope (rclone-created files only)
set -euo pipefail

REMOTE_NAME="gdrive"
SCOPE="drive"
ROOT_FOLDER_ID=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --isolated) SCOPE="drive.file"; shift ;;
    --remote) REMOTE_NAME="$2"; shift 2 ;;
    --root-folder-id) ROOT_FOLDER_ID="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if ! command -v rclone >/dev/null 2>&1; then
  echo "Error: rclone is not installed. Install from https://rclone.org/downloads/" >&2
  exit 1
fi

TMP_CONF="$(mktemp /tmp/colab-agy-rclone.XXXXXX.conf)"
trap 'rm -f "$TMP_CONF"' EXIT

echo "Browser will open — sign in with YOUR PERSONAL Google Drive account (scope=${SCOPE})."
ARGS=(--config "$TMP_CONF" config create "$REMOTE_NAME" drive "scope=${SCOPE}")
if [[ -n "$ROOT_FOLDER_ID" ]]; then
  ARGS+=("root_folder_id=${ROOT_FOLDER_ID}")
fi

rclone "${ARGS[@]}"

B64="$(base64 < "$TMP_CONF" | tr -d '\n')"
echo ""
echo "========================================================================"
echo "  Paste this into Colab Secrets as: RCLONE_CONFIG_B64"
echo "========================================================================"
echo "$B64"
echo "========================================================================"
