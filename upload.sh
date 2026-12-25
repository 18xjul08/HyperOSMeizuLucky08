#!/bin/bash
set -e

REMOTE_PATH="${1:-gdrive:ROM/Lucky08}"
OUT_DIR="$(pwd)/out"

echo "=== Đang upload ROM lên $REMOTE_PATH ==="
rclone copy "$OUT_DIR" "$REMOTE_PATH" --progress --transfers=4 --drive-chunk-size=64M
echo "Upload thành công!"
