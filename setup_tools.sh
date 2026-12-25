#!/bin/bash
set -euo pipefail

OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [ "$OS_NAME" != "Linux" ] || [ "$ARCH_NAME" != "x86_64" ]; then
    echo "LỖI: Bộ công cụ trong bin/ chỉ hỗ trợ Linux x86_64 (hiện tại: ${OS_NAME} ${ARCH_NAME})."
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$SCRIPT_DIR/bin"
TMP_DIR="$SCRIPT_DIR/work_tools"
mkdir -p "$BIN_DIR" "$TMP_DIR"
trap 'rm -rf "$TMP_DIR"' EXIT

# Đảm bảo các binary Linux x86_64 tải sẵn trong bin/ (kể cả commit từ Windows) có quyền thực thi
chmod +x "$BIN_DIR"/* 2>/dev/null || true
chmod -x \
    "$BIN_DIR/update_metadata.proto" \
    "$BIN_DIR/update_metadata_pb2.py" \
    "$BIN_DIR/sdat2img.py" \
    "$BIN_DIR/apktool.jar" \
    "$BIN_DIR/APKEditor.jar" \
    "$BIN_DIR/.gitkeep" 2>/dev/null || true

echo "=== Kiểm tra các công cụ hệ thống bắt buộc ==="
for sys_tool in curl unzip file strings aapt protoc python3 java; do
    if ! command -v "$sys_tool" >/dev/null 2>&1; then
        echo "LỖI: Thiếu công cụ hệ thống '$sys_tool' trong PATH!"
        echo "-> Cài nhanh trên Ubuntu/Debian: sudo apt-get install -y aria2 curl unzip file binutils brotli aapt protobuf-compiler python3-protobuf openjdk-17-jre-headless"
        exit 1
    fi
done
for opt_tool in aria2c brotli gdown; do
    if ! command -v "$opt_tool" >/dev/null 2>&1; then
        echo "CẢNH BÁO: Không có '$opt_tool' (tùy chọn — chỉ cần khi tải đa luồng / giải *.new.dat.br / tải Google Drive)."
    fi
done

is_valid_elf64() {
    [ -s "$1" ] && file "$1" 2>/dev/null | grep -qi "ELF.*x86-64"
}

echo "=== Kiểm tra & bổ sung bộ công cụ Linux x86_64 trong $BIN_DIR ==="

get_gh_asset() {
    local REPO="$1"
    local PATTERN="$2"
    python3 - "$REPO" "$PATTERN" <<'PYEOF'
import os, sys, json, re, urllib.request

repo, pattern = sys.argv[1], sys.argv[2]
headers = {
    "User-Agent": "HyperOS-Port-Builder",
    "Accept": "application/vnd.github+json",
}
token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
if token:
    headers["Authorization"] = f"Bearer {token}"

req = urllib.request.Request(
    f"https://api.github.com/repos/{repo}/releases/latest",
    headers=headers,
)
with urllib.request.urlopen(req, timeout=30) as resp:
    data = json.load(resp)

for asset in data.get("assets", []):
    name = asset.get("name", "")
    if re.search(pattern, name, re.IGNORECASE):
        print(asset["browser_download_url"])
        sys.exit(0)

# Fallback: duyệt 5 release gần nhất nếu latest không có asset phù hợp
req_all = urllib.request.Request(
    f"https://api.github.com/repos/{repo}/releases?per_page=5",
    headers=headers,
)
with urllib.request.urlopen(req_all, timeout=30) as resp:
    releases = json.load(resp)

for rel in releases:
    for asset in rel.get("assets", []):
        name = asset.get("name", "")
        if re.search(pattern, name, re.IGNORECASE):
            print(asset["browser_download_url"])
            sys.exit(0)

sys.stderr.write(f"Không tìm thấy asset khớp '{pattern}' trong repo {repo}\n")
sys.exit(1)
PYEOF
}

fetch_url() {
    local URL="$1"
    local OUT="$2"
    curl -fsSL --retry 3 --retry-delay 2 "$URL" -o "$OUT"
}

# 1. payload-dumper-go (Linux x86_64)
if ! is_valid_elf64 "$BIN_DIR/payload-dumper-go"; then
    echo "-> Đang tải payload-dumper-go..."
    PD_URL=$(get_gh_asset "ssut/payload-dumper-go" "linux_amd64\.tar\.gz$")
    fetch_url "$PD_URL" "$TMP_DIR/pd.tar.gz"
    mkdir -p "$TMP_DIR/pd"
    tar -xzf "$TMP_DIR/pd.tar.gz" -C "$TMP_DIR/pd"
    find "$TMP_DIR/pd" -type f -name "payload-dumper-go" -exec cp -f {} "$BIN_DIR/payload-dumper-go" \;
fi

# 2. erofs-tools (extract.erofs, mkfs.erofs, dump.erofs - Linux x86_64)
if ! is_valid_elf64 "$BIN_DIR/extract.erofs" || ! is_valid_elf64 "$BIN_DIR/mkfs.erofs" || ! is_valid_elf64 "$BIN_DIR/dump.erofs"; then
    echo "-> Đang tải erofs-tools (extract.erofs, mkfs.erofs, dump.erofs)..."
    EROFS_URL=""
    for repo in "sekaiacg/erofs-tools" "sekaiacg/erofs-utils"; do
        if EROFS_URL=$(get_gh_asset "$repo" "linux.*(x86_64|amd64).*\.(zip|tar\.gz|tgz)$" 2>/dev/null); then
            echo "   Nguồn: $repo -> $EROFS_URL"
            break
        fi
    done
    if [ -z "$EROFS_URL" ]; then
        echo "LỖI: Không tải được erofs-tools từ GitHub!"
        exit 1
    fi
    mkdir -p "$TMP_DIR/erofs"
    if [[ "$EROFS_URL" == *.zip ]]; then
        fetch_url "$EROFS_URL" "$TMP_DIR/erofs.zip"
        unzip -qo "$TMP_DIR/erofs.zip" -d "$TMP_DIR/erofs"
    else
        fetch_url "$EROFS_URL" "$TMP_DIR/erofs.tar.gz"
        tar -xzf "$TMP_DIR/erofs.tar.gz" -C "$TMP_DIR/erofs"
    fi
    for tool in extract.erofs mkfs.erofs dump.erofs; do
        FOUND=$(find "$TMP_DIR/erofs" -type f -name "$tool" -print -quit 2>/dev/null || true)
        if [ -n "$FOUND" ]; then
            cp -f "$FOUND" "$BIN_DIR/$tool"
        fi
    done
fi

# 3. simg2img (Rprop/aosp15_partition_tools - Linux x86_64)
if ! is_valid_elf64 "$BIN_DIR/simg2img"; then
    echo "-> Đang tải simg2img..."
    if ! fetch_url "https://raw.githubusercontent.com/Rprop/aosp15_partition_tools/main/linux_glibc_x86_64/simg2img" "$BIN_DIR/simg2img" 2>/dev/null; then
        rm -rf "$TMP_DIR/ptools"
        git clone --depth=1 https://github.com/Rprop/aosp15_partition_tools.git "$TMP_DIR/ptools"
        cp -f "$TMP_DIR/ptools/linux_glibc_x86_64/simg2img" "$BIN_DIR/simg2img"
    fi
fi

# 4. magiskboot (Linux x86_64 từ Magisk APK)
if ! is_valid_elf64 "$BIN_DIR/magiskboot"; then
    echo "-> Đang tải magiskboot từ Magisk release..."
    MAGISK_URL=$(get_gh_asset "topjohnwu/Magisk" "Magisk-v.*\.apk$")
    fetch_url "$MAGISK_URL" "$TMP_DIR/magisk.apk"
    if unzip -p "$TMP_DIR/magisk.apk" lib/x86_64/libmagiskboot.so > "$BIN_DIR/magiskboot" 2>/dev/null && [ -s "$BIN_DIR/magiskboot" ]; then
        :
    else
        rm -f "$BIN_DIR/magiskboot"
        echo "LỖI: Không tìm thấy lib/x86_64/libmagiskboot.so trong Magisk APK!"
        exit 1
    fi
fi

# 5. avbtool (AOSP main branch, có fallback)
if [ ! -s "$BIN_DIR/avbtool" ]; then
    echo "-> Đang tải avbtool từ AOSP..."
    if curl -fsSL --retry 3 "https://android.googlesource.com/platform/external/avb/+/refs/heads/main/avbtool.py?format=TEXT" \
        | base64 -d > "$BIN_DIR/avbtool" && [ -s "$BIN_DIR/avbtool" ]; then
        echo "   Đã tải avbtool từ AOSP main."
    elif curl -fsSL --retry 3 "https://android.googlesource.com/platform/external/avb/+/HEAD/avbtool.py?format=TEXT" \
        | base64 -d > "$BIN_DIR/avbtool" && [ -s "$BIN_DIR/avbtool" ]; then
        echo "   Đã tải avbtool từ AOSP HEAD."
    else
        echo "   Fallback tải avbtool từ LineageOS mirror..."
        fetch_url "https://raw.githubusercontent.com/LineageOS/android_external_avb/lineage-22.1/avbtool.py" "$BIN_DIR/avbtool"
    fi
fi

# 6. AOSP update_metadata.proto -> update_metadata_pb2.py
if [ ! -s "$BIN_DIR/update_metadata_pb2.py" ]; then
    if [ ! -s "$BIN_DIR/update_metadata.proto" ]; then
        echo "-> Đang tải AOSP update_metadata.proto..."
        if curl -fsSL --retry 3 "https://android.googlesource.com/platform/system/update_engine/+/refs/heads/main/update_metadata.proto?format=TEXT" \
            | base64 -d > "$BIN_DIR/update_metadata.proto" && grep -q "DeltaArchiveManifest" "$BIN_DIR/update_metadata.proto"; then
            echo "   Đã tải update_metadata.proto từ AOSP main."
        elif curl -fsSL --retry 3 "https://android.googlesource.com/platform/system/update_engine/+/HEAD/update_metadata.proto?format=TEXT" \
            | base64 -d > "$BIN_DIR/update_metadata.proto" && grep -q "DeltaArchiveManifest" "$BIN_DIR/update_metadata.proto"; then
            echo "   Đã tải update_metadata.proto từ AOSP HEAD."
        else
            echo "   Fallback tải update_metadata.proto từ LineageOS mirror..."
            fetch_url "https://raw.githubusercontent.com/LineageOS/android_system_update_engine/lineage-22.1/update_metadata.proto" "$BIN_DIR/update_metadata.proto"
        fi
    else
        echo "-> Dùng sẵn $BIN_DIR/update_metadata.proto để biên dịch..."
    fi
    protoc --proto_path="$BIN_DIR" --python_out="$BIN_DIR" "$BIN_DIR/update_metadata.proto"
fi

# 7. sdat2img.py (fallback nếu Base ROM dùng *.new.dat.br)
if [ ! -s "$BIN_DIR/sdat2img.py" ]; then
    echo "-> Đang tải sdat2img.py..."
    fetch_url "https://raw.githubusercontent.com/xpirt/sdat2img/master/sdat2img.py" "$BIN_DIR/sdat2img.py"
fi

# 8. apktool.jar (tự động tải để vá framework/services JAR hỗ trợ Android 15/16)
if [ ! -s "$BIN_DIR/apktool.jar" ]; then
    echo "-> Đang tải apktool.jar từ iBotPeaches/Apktool..."
    APKTOOL_URL=$(get_gh_asset "iBotPeaches/Apktool" "^apktool[_-].*\.jar$")
    fetch_url "$APKTOOL_URL" "$BIN_DIR/apktool.jar"
fi

# 9. APKEditor.jar (REAndroid/APKEditor - vá raw DEX cho PowerKeeper, MiuiSystemUI, MIUIFrequentPhrase)
if [ ! -s "$BIN_DIR/APKEditor.jar" ]; then
    echo "-> Đang tải APKEditor.jar từ REAndroid/APKEditor..."
    APKEDITOR_URL=$(get_gh_asset "REAndroid/APKEditor" "^APKEditor.*\.jar$")
    fetch_url "$APKEDITOR_URL" "$BIN_DIR/APKEditor.jar"
fi

chmod +x "$BIN_DIR"/* 2>/dev/null || true
chmod -x \
    "$BIN_DIR/update_metadata.proto" \
    "$BIN_DIR/update_metadata_pb2.py" \
    "$BIN_DIR/sdat2img.py" \
    "$BIN_DIR/apktool.jar" \
    "$BIN_DIR/APKEditor.jar" \
    "$BIN_DIR/.gitkeep" 2>/dev/null || true

echo "=== Kiểm tra các tool Linux x86_64 trong bin/ ==="
ls -lh "$BIN_DIR"
for req in payload-dumper-go extract.erofs mkfs.erofs simg2img magiskboot; do
    if [ ! -s "$BIN_DIR/$req" ] || [ ! -x "$BIN_DIR/$req" ]; then
        echo "LỖI: Thiếu hoặc không thể thực thi tool '$req' trong $BIN_DIR!"
        exit 1
    fi
    if ! file "$BIN_DIR/$req" | grep -qi "ELF.*x86-64"; then
        echo "LỖI: File '$BIN_DIR/$req' không phải binary Linux x86_64 hợp lệ! ($(file "$BIN_DIR/$req"))"
        exit 1
    fi
done
for req_py in avbtool update_metadata_pb2.py sdat2img.py apktool.jar APKEditor.jar; do
    if [ ! -s "$BIN_DIR/$req_py" ]; then
        echo "LỖI: Thiếu tệp '$req_py' trong $BIN_DIR!"
        exit 1
    fi
done
if [ ! -s "$BIN_DIR/dump.erofs" ]; then
    echo "CẢNH BÁO: Không có dump.erofs, sẽ dùng cấu hình nén mặc định lz4hc,9."
fi

python3 "$BIN_DIR/avbtool" version
java -jar "$BIN_DIR/apktool.jar" --version
unzip -tq "$BIN_DIR/APKEditor.jar" && echo "Kiểm tra APKEditor.jar: OK"
python3 - "$BIN_DIR" <<'PYEOF'
import sys
sys.path.insert(0, sys.argv[1])
import update_metadata_pb2
m = update_metadata_pb2.DeltaArchiveManifest()
assert hasattr(m, "dynamic_partition_metadata")
print("Kiểm tra update_metadata_pb2.py: OK")
PYEOF

echo "=== Tất cả tool Linux x86_64 đã sẵn sàng! ==="
