#!/bin/bash
set -e

BIN_DIR="$(pwd)/bin"
TMP_DIR="$(pwd)/work_tools"
mkdir -p "$BIN_DIR" "$TMP_DIR"

echo "=== Tự động tải bộ công cụ Linux x86_64 vào $BIN_DIR ==="

get_gh_asset() {
    local REPO="$1"
    local PATTERN="$2"
    python3 - "$REPO" "$PATTERN" <<'PYEOF'
import sys, json, re, urllib.request
repo, pattern = sys.argv[1], sys.argv[2]
req = urllib.request.Request(
    f"https://api.github.com/repos/{repo}/releases/latest",
    headers={"User-Agent": "HyperOS-Port-Builder"}
)
with urllib.request.urlopen(req, timeout=30) as resp:
    data = json.load(resp)
for asset in data.get("assets", []):
    name = asset.get("name", "")
    if re.search(pattern, name, re.IGNORECASE):
        print(asset["browser_download_url"])
        sys.exit(0)
sys.exit(1)
PYEOF
}

if [ ! -f "$BIN_DIR/payload-dumper-go" ]; then
    echo "-> Đang tải payload-dumper-go..."
    PD_URL=$(get_gh_asset "ssut/payload-dumper-go" "linux_amd64\.tar\.gz$")
    curl -sL "$PD_URL" -o "$TMP_DIR/pd.tar.gz"
    tar -xzf "$TMP_DIR/pd.tar.gz" -C "$TMP_DIR"
    find "$TMP_DIR" -type f -name "payload-dumper-go" -exec cp -f {} "$BIN_DIR/payload-dumper-go" \;
fi

if [ ! -f "$BIN_DIR/extract.erofs" ] || [ ! -f "$BIN_DIR/mkfs.erofs" ]; then
    echo "-> Đang tải erofs-utils (extract.erofs, mkfs.erofs)..."
    EROFS_URL=$(get_gh_asset "sekaiacg/erofs-utils" "linux.*(x86_64|amd64).*\.(zip|tar\.gz|tgz)$")
    mkdir -p "$TMP_DIR/erofs"
    if [[ "$EROFS_URL" == *.zip ]]; then
        curl -sL "$EROFS_URL" -o "$TMP_DIR/erofs.zip"
        unzip -qo "$TMP_DIR/erofs.zip" -d "$TMP_DIR/erofs"
    else
        curl -sL "$EROFS_URL" -o "$TMP_DIR/erofs.tar.gz"
        tar -xzf "$TMP_DIR/erofs.tar.gz" -C "$TMP_DIR/erofs"
    fi
    find "$TMP_DIR/erofs" -type f -name "extract.erofs" -exec cp -f {} "$BIN_DIR/extract.erofs" \;
    find "$TMP_DIR/erofs" -type f -name "mkfs.erofs" -exec cp -f {} "$BIN_DIR/mkfs.erofs" \;
fi

if [ ! -f "$BIN_DIR/lpmake" ]; then
    echo "-> Đang tải partition_tools (lpmake, lpdump, lpunpack, simg2img)..."
    git clone --depth=1 https://github.com/Rprop/aosp15_partition_tools.git "$TMP_DIR/ptools"
    for tool in lpmake lpdump lpunpack simg2img img2simg; do
        if [ -f "$TMP_DIR/ptools/linux_glibc_x86_64/$tool" ]; then
            cp -f "$TMP_DIR/ptools/linux_glibc_x86_64/$tool" "$BIN_DIR/$tool"
        fi
    done
fi

if [ ! -f "$BIN_DIR/avbtool" ]; then
    echo "-> Đang tải avbtool từ AOSP..."
    curl -sL "https://android.googlesource.com/platform/external/avb/+/master/avbtool.py?format=TEXT" \
        | base64 -d > "$BIN_DIR/avbtool"
fi

if [ ! -f "$BIN_DIR/magiskboot" ]; then
    echo "-> Đang tải magiskboot từ Magisk release..."
    MAGISK_URL=$(get_gh_asset "topjohnwu/Magisk" "Magisk-v.*\.apk$")
    curl -sL "$MAGISK_URL" -o "$TMP_DIR/magisk.apk"
    unzip -p "$TMP_DIR/magisk.apk" lib/x86_64/libmagiskboot.so > "$BIN_DIR/magiskboot"
fi

chmod +x "$BIN_DIR"/*
rm -rf "$TMP_DIR"

echo "=== Kiểm tra các tool trong bin/ ==="
ls -lh "$BIN_DIR"
for req in payload-dumper-go extract.erofs mkfs.erofs lpmake avbtool magiskboot; do
    if [ ! -s "$BIN_DIR/$req" ]; then
        echo "LỖI: Thiếu tool $req trong $BIN_DIR!"
        exit 1
    fi
done
echo "=== Tất cả tool đã sẵn sàng! ==="
