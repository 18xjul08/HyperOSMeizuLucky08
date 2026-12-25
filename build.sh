#!/bin/bash
set -euo pipefail

BASE_URL="${1:-}"
PORT_URL="${2:-}"

if [ -z "$BASE_URL" ] || [ -z "$PORT_URL" ]; then
    echo "Cách dùng: $0 <BASE_ROM_URL_HOAC_FILE_ZIP> <PORT_ROM_URL_HOAC_FILE_ZIP>"
    exit 1
fi

if [ "$(uname -s)" != "Linux" ] || [ "$(uname -m)" != "x86_64" ]; then
    echo "LỖI: build.sh chỉ hỗ trợ chạy trên Linux x86_64 (hoặc WSL2 Linux x86_64)."
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKDIR="$SCRIPT_DIR/work"
BIN_DIR="$SCRIPT_DIR/bin"
SCRIPTS_DIR="$SCRIPT_DIR/scripts"
MODS_DIR="$SCRIPT_DIR/mods"
DEV_DIR="$SCRIPT_DIR/devices/lucky08"
OUT_DIR="$SCRIPT_DIR/out"

ENABLE_DEBUG_PROPS="${ENABLE_DEBUG_PROPS:-true}"
ENABLE_DEBLOAT="${ENABLE_DEBLOAT:-true}"
ENABLE_BRICKOS_MODS="${ENABLE_BRICKOS_MODS:-true}"
GOOGLE_VELVET_CTS_URL="${GOOGLE_VELVET_CTS_URL:-https://github.com/18xjul08/BrickOS_autobuild/releases/download/abc/GoogleVelvet_CTS.apk}"
PAYLOAD_COMPRESSION="${PAYLOAD_COMPRESSION:-xz}"
PAYLOAD_XZ_PRESET="${PAYLOAD_XZ_PRESET:-2}"
DEVICE_NAME="${DEVICE_NAME:-Lucky08}"
DEVICE_CODENAME="${DEVICE_CODENAME:-lucky08}"

chmod +x \
    "$SCRIPT_DIR/setup_tools.sh" \
    "$SCRIPT_DIR/uploadROM.sh" \
    "$SCRIPTS_DIR/build_payload.py" \
    "$SCRIPTS_DIR/patch_rom.py" \
    "$SCRIPTS_DIR/patch_framework.py" 2>/dev/null || true

echo "=== [0/8] Kiểm tra & bổ sung bộ công cụ Linux x86_64 (bin/) ==="
bash "$SCRIPT_DIR/setup_tools.sh"

trap 'sudo chown -R "$(id -u):$(id -g)" "$DEV_DIR" 2>/dev/null || true' EXIT

sudo rm -rf "$WORKDIR" "$OUT_DIR"/*.zip "$DEV_DIR/extracted"
mkdir -p \
    "$WORKDIR"/{base,base_fs,port,build,repack,payload_work,mnt} \
    "$OUT_DIR" \
    "$DEV_DIR"/{overlay,fixes,extracted/overlay,extracted/vintf,extracted/displayconfig}

# Nạp cấu hình hiện có (nếu người dùng có đặt LCD_DENSITY hoặc thông số riêng)
if [ -f "$DEV_DIR/config.env" ]; then
    # shellcheck disable=SC1090
    source "$DEV_DIR/config.env"
fi

show_disk() {
    echo "--- Dung lượng ổ đĩa hiện tại ---"
    df -h "$SCRIPT_DIR" | tail -n +1
}

verify_zip_file() {
    local FILE="$1"
    if [ ! -s "$FILE" ]; then
        echo "LỖI: File tải về bị rỗng: $FILE"
        exit 1
    fi
    if ! python3 - "$FILE" <<'PYEOF'
import sys, zipfile
p = sys.argv[1]
with open(p, "rb") as f:
    magic = f.read(4)
if magic[:2] != b"PK" or not zipfile.is_zipfile(p):
    with open(p, "rb") as f:
        head = f.read(200).decode("utf-8", errors="replace")
    sys.stderr.write(f"LỖI: File '{p}' không phải file ZIP hợp lệ! (Header: {head!r})\n")
    sys.exit(1)
PYEOF
    then
        exit 1
    fi
}

download_rom() {
    local URL="$1"
    local DEST="$2"
    local DIR
    local FILE
    local URL_LOWER
    local HAS_ARIA2=false
    local BROWSER_UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    DIR="$(dirname "$DEST")"
    FILE="$(basename "$DEST")"

    command -v aria2c >/dev/null 2>&1 && HAS_ARIA2=true
    URL=$(printf '%s' "$URL" | tr -d '\r\n' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    rm -f "$DEST" "${DEST}.aria2"

    # Hỗ trợ build local: nếu truyền đường dẫn file .zip cục bộ thì tạo symlink (không copy tốn đĩa và không xóa file gốc)
    if [ -f "$URL" ]; then
        echo "-> Phát hiện file ROM cục bộ: $URL"
        verify_zip_file "$URL"
        ln -sf "$(readlink -f "$URL")" "$DEST"
        echo "   Dùng trực tiếp $(basename "$URL"): $(du -hL "$DEST" | cut -f1) | MD5: $(md5sum "$DEST" | cut -d' ' -f1)"
        return 0
    fi

    URL=$(printf '%s' "$URL" | sed 's/^Https:/https:/i; s/^Http:/http:/i')
    URL_LOWER=$(printf '%s' "$URL" | tr '[:upper:]' '[:lower:]')

    if [[ "$URL_LOWER" == *"drive.google.com"* ]]; then
        echo "-> Phát hiện link Google Drive..."
        if ! command -v gdown >/dev/null 2>&1; then
            echo "LỖI: Cần cài 'gdown' (pip3 install gdown) để tải link Google Drive!"
            exit 1
        fi
        gdown --fuzzy "$URL" -O "$DEST"
    elif [[ "$URL_LOWER" == *"pixeldrain.com/u/"* ]]; then
        echo "-> Phát hiện link Pixeldrain..."
        local ID="${URL##*/u/}"
        ID="${ID%%\?*}"
        if [ "$HAS_ARIA2" = "true" ]; then
            aria2c -x16 -s16 -k1M --max-tries=5 --retry-wait=3 --allow-overwrite=true \
                -d "$DIR" -o "$FILE" "https://pixeldrain.com/api/file/$ID" \
                || curl -fsSL --retry 3 -o "$DEST" "https://pixeldrain.com/api/file/$ID"
        else
            curl -fsSL --retry 3 -o "$DEST" "https://pixeldrain.com/api/file/$ID"
        fi
    elif [[ "$URL_LOWER" == *"flyme.cn"* || "$URL_LOWER" == *"flymeos.com"* || "$URL_LOWER" == *"meizu.com"* || "$URL_LOWER" == *"mzres.com"* ]]; then
        echo "-> Phát hiện link từ server Flyme/Meizu..."
        local FLYME_REF="https://www.flyme.cn/"
        local REAL_URL=""
        REAL_URL=$(curl -sIL -A "$BROWSER_UA" -e "$FLYME_REF" --max-time 30 -o /dev/null -w '%{url_effective}' "$URL" || true)
        if [ -z "$REAL_URL" ]; then
            REAL_URL=$(curl -sL -A "$BROWSER_UA" -e "$FLYME_REF" --max-time 30 --range 0-0 -o /dev/null -w '%{url_effective}' "$URL" || true)
        fi
        [ -z "$REAL_URL" ] && REAL_URL="$URL"
        echo "   Flyme Direct URL: $REAL_URL"

        if [ "$HAS_ARIA2" = "true" ] && aria2c -x16 -s16 -k1M --max-tries=5 --retry-wait=3 --allow-overwrite=true \
            -U "$BROWSER_UA" --header="Referer: $FLYME_REF" \
            -d "$DIR" -o "$FILE" "$REAL_URL"; then
            :
        elif [ "$HAS_ARIA2" = "true" ] && { rm -f "$DEST" "${DEST}.aria2"; aria2c -x4 -s4 -k1M --max-tries=5 --retry-wait=3 --allow-overwrite=true \
            -U "$BROWSER_UA" --header="Referer: $FLYME_REF" \
            -d "$DIR" -o "$FILE" "$URL"; }; then
            :
        else
            echo "   Chuyển sang tải bằng curl (có Referer Flyme)..."
            rm -f "$DEST" "${DEST}.aria2"
            curl -fL --retry 5 --retry-delay 3 -A "$BROWSER_UA" -e "$FLYME_REF" -o "$DEST" "$URL" \
                || curl -fL --retry 5 --retry-delay 3 -A "$BROWSER_UA" -o "$DEST" "$URL"
        fi
    else
        echo "-> Đang giải mã và tải Direct/Redirect Link..."
        local REAL_URL=""
        REAL_URL=$(curl -sL -A "$BROWSER_UA" --max-time 30 --range 0-0 -o /dev/null -w '%{url_effective}' "$URL" || true)
        [ -z "$REAL_URL" ] && REAL_URL="$URL"
        echo "   Direct URL: $REAL_URL"
        if [ "$HAS_ARIA2" = "true" ] && aria2c -x16 -s16 -k1M --max-tries=5 --retry-wait=3 --allow-overwrite=true \
            -U "$BROWSER_UA" -d "$DIR" -o "$FILE" "$REAL_URL"; then
            :
        elif [ "$HAS_ARIA2" = "true" ] && { rm -f "$DEST" "${DEST}.aria2"; aria2c -x4 -s4 -k1M --max-tries=5 --retry-wait=3 --allow-overwrite=true \
            -U "$BROWSER_UA" -d "$DIR" -o "$FILE" "$REAL_URL"; }; then
            :
        else
            echo "   Chuyển sang tải bằng curl..."
            rm -f "$DEST" "${DEST}.aria2"
            curl -fL --retry 5 --retry-delay 3 -A "$BROWSER_UA" -o "$DEST" "$URL"
        fi
    fi

    verify_zip_file "$DEST"
    echo "   Tải xong $(basename "$DEST"): $(du -hL "$DEST" | cut -f1) | MD5: $(md5sum "$DEST" | cut -d' ' -f1)"
}

detect_img_fs() {
    local IMG="$1"
    python3 - "$IMG" <<'PYEOF'
import sys
p = sys.argv[1]
with open(p, "rb") as f:
    h4 = f.read(4)
    if h4 == b"\x3a\xff\x26\xed":
        print("sparse")
        sys.exit(0)
    f.seek(1024)
    erofs_magic = f.read(4)
    if erofs_magic == b"\xe2\xe1\xf5\xe0":
        print("erofs")
        sys.exit(0)
    f.seek(1080)
    ext_magic = f.read(2)
    if ext_magic == b"\x53\xef":
        print("ext4")
        sys.exit(0)
print("unknown")
PYEOF
}

extract_partition_img() {
    local IMG="$1"
    local OUT_ROOT="$2"
    local PART_NAME
    PART_NAME="$(basename "$IMG" .img)"

    local FS_TYPE
    FS_TYPE=$(detect_img_fs "$IMG")
    if [ "$FS_TYPE" = "sparse" ]; then
        echo "   Chuyển sparse image ${PART_NAME}.img -> raw..."
        "$BIN_DIR/simg2img" "$IMG" "${IMG}.raw"
        mv -f "${IMG}.raw" "$IMG"
        FS_TYPE=$(detect_img_fs "$IMG")
    fi

    echo "   Giải nén ${PART_NAME}.img (fs=$FS_TYPE) -> $OUT_ROOT"
    if [ "$FS_TYPE" = "erofs" ]; then
        sudo "$BIN_DIR/extract.erofs" -i "$IMG" -x -o "$OUT_ROOT"
    elif [ "$FS_TYPE" = "ext4" ]; then
        local MNT="$WORKDIR/mnt/$PART_NAME"
        mkdir -p "$MNT" "$OUT_ROOT/$PART_NAME"
        sudo mount -t ext4 -o loop,ro "$IMG" "$MNT"
        sudo cp -a "$MNT/." "$OUT_ROOT/$PART_NAME/"
        sudo umount "$MNT"
        rmdir "$MNT" 2>/dev/null || true
    else
        echo "   CẢNH BÁO: Không nhận diện được filesystem của ${PART_NAME}.img ($FS_TYPE), thử extract.erofs..."
        sudo "$BIN_DIR/extract.erofs" -i "$IMG" -x -o "$OUT_ROOT" || true
    fi
}

detect_stock_erofs_comp() {
    local COMP="lz4hc,9"
    if [ -x "$BIN_DIR/dump.erofs" ]; then
        for probe in "$WORKDIR/base/system.img" "$WORKDIR/base/product.img" "$WORKDIR/base/vendor.img"; do
            if [ -f "$probe" ] && [ "$(detect_img_fs "$probe")" = "erofs" ]; then
                local OUT
                OUT=$("$BIN_DIR/dump.erofs" -s "$probe" 2>/dev/null || "$BIN_DIR/dump.erofs" "$probe" 2>/dev/null || true)
                if echo "$OUT" | grep -qi "zstd"; then
                    COMP="zstd"
                    break
                elif echo "$OUT" | grep -qi "lzma"; then
                    COMP="lzma"
                    break
                elif echo "$OUT" | grep -qi "lz4hc"; then
                    COMP="lz4hc,9"
                    break
                elif echo "$OUT" | grep -qi "lz4"; then
                    COMP="lz4hc,9"
                    break
                fi
            fi
        done
    fi
    echo "$COMP"
}

get_prop_safe() {
    local FILE="$1"
    local KEY="$2"
    if [ -f "$FILE" ]; then
        grep -m1 "^${KEY}=" "$FILE" 2>/dev/null | cut -d'=' -f2- | tr -d '\r' || true
    fi
}

show_disk

echo "=== [1/8] Tải & phân tích Base ROM (Flyme Lucky 08) ==="
download_rom "$BASE_URL" "$WORKDIR/base.zip"
python3 "$SCRIPTS_DIR/build_payload.py" inspect \
    --input "$WORKDIR/base.zip" \
    --proto-dir "$BIN_DIR" \
    --out-json "$WORKDIR/base_payload_info.json"

# Đọc danh sách phân vùng & thông số dynamic partition từ Base ROM
eval "$(python3 - "$WORKDIR/base_payload_info.json" <<'PYEOF'
import json, sys, shlex

info = json.load(open(sys.argv[1], encoding="utf-8"))
has_payload = "true" if info.get("has_payload") else "false"
has_br = "true" if info.get("has_new_dat_br") else "false"
avail = [p["name"] for p in info.get("partitions", [])]
avail_set = set(avail)

dpm = info.get("dynamic_partition_metadata") or {}
groups = dpm.get("groups") or []
dyn_parts = []
for g in groups:
    for pn in g.get("partition_names", []):
        if pn not in dyn_parts:
            dyn_parts.append(pn)

if not dyn_parts:
    dyn_parts = [p for p in ("system", "system_ext", "product", "vendor", "odm", "vendor_dlkm", "odm_dlkm", "system_dlkm") if p in avail_set]

group_name = groups[0]["name"] if groups else info.get("dp_info_txt", {}).get("super_partition_groups", "qti_dynamic_partitions")
group_size = str(groups[0]["size"]) if groups else info.get("dp_info_txt", {}).get(f"super_{group_name}_group_size", "0")
pre_device = (info.get("ota_metadata") or {}).get("pre-device", "lucky08")

# Bung TOÀN BỘ phân vùng từ Base ROM Flyme (bao gồm firmware abl/xbl/tz/modem/dsp/recovery,
# phân vùng động vendor/odm/*_dlkm, boot/vendor_boot/dtbo, vbmeta* và tạm system/product/system_ext
# để trích xuất Camera gốc Meizu, Overlay, DisplayConfig, VINTF rồi xóa 3 ảnh OS gốc sau đó)
want = list(avail)

# Các phân vùng động cần giữ nguyên từ Stock Flyme (tất cả trừ system, system_ext, product)
stock_keep_dyn = [p for p in dyn_parts if p not in ("system", "system_ext", "product") and p in avail_set]
if not stock_keep_dyn:
    stock_keep_dyn = [p for p in ("vendor", "odm", "vendor_dlkm", "odm_dlkm", "system_dlkm") if p in avail_set]

stock_boot_keep = [p for p in ("boot", "init_boot", "vendor_boot", "dtbo") if p in avail_set]
stock_vbmeta_keep = [p for p in avail if p == "vbmeta" or p.startswith("vbmeta_")]

# Tất cả các phân vùng firmware & hệ thống còn lại của Flyme (abl, xbl, tz, hyp, aop, modem, dsp, recovery, ...)
handled = set(["system", "system_ext", "product"] + stock_keep_dyn + stock_boot_keep + stock_vbmeta_keep)
stock_fw_keep = [p for p in avail if p not in handled]

print(f"BASE_HAS_PAYLOAD={shlex.quote(has_payload)}")
print(f"BASE_HAS_NEW_DAT_BR={shlex.quote(has_br)}")
print(f"BASE_GROUP_NAME={shlex.quote(group_name)}")
print(f"BASE_GROUP_SIZE={shlex.quote(group_size)}")
print(f"BASE_PRE_DEVICE={shlex.quote(pre_device)}")
print(f"BASE_DUMP_LIST={shlex.quote(','.join(want))}")
print(f"STOCK_KEEP_DYN={shlex.quote(' '.join(stock_keep_dyn))}")
print(f"STOCK_BOOT_KEEP={shlex.quote(' '.join(stock_boot_keep))}")
print(f"STOCK_VBMETA_KEEP={shlex.quote(' '.join(stock_vbmeta_keep))}")
print(f"STOCK_FW_KEEP={shlex.quote(' '.join(stock_fw_keep))}")
PYEOF
)"

if [ "$BASE_HAS_PAYLOAD" = "true" ]; then
    if [ -z "$BASE_DUMP_LIST" ]; then
        echo "LỖI: Không tìm thấy phân vùng Android hợp lệ trong Base ROM payload.bin!"
        exit 1
    fi
    echo "-> Bung toàn bộ phân vùng từ Flyme payload.bin: $BASE_DUMP_LIST"
    "$BIN_DIR/payload-dumper-go" -o "$WORKDIR/base" "$WORKDIR/base.zip"
elif [ "$BASE_HAS_NEW_DAT_BR" = "true" ]; then
    echo "-> Phát hiện định dạng *.new.dat.br trong Flyme zip, giải nén qua brotli + sdat2img..."
    mkdir -p "$WORKDIR/base_br"
    unzip -qo "$WORKDIR/base.zip" -d "$WORKDIR/base_br"
    for br in "$WORKDIR/base_br"/*.new.dat.br; do
        [ -f "$br" ] || continue
        part=$(basename "$br" .new.dat.br)
        brotli -d "$br" -o "$WORKDIR/base_br/${part}.new.dat"
        rm -f "$br"
        python3 "$BIN_DIR/sdat2img.py" \
            "$WORKDIR/base_br/${part}.transfer.list" \
            "$WORKDIR/base_br/${part}.new.dat" \
            "$WORKDIR/base/${part}.img"
        rm -f "$WORKDIR/base_br/${part}.new.dat"
    done
    while IFS= read -r -d '' found_img; do
        base_name=$(basename "$found_img")
        if [ ! -f "$WORKDIR/base/$base_name" ]; then
            mv -f "$found_img" "$WORKDIR/base/$base_name"
        fi
    done < <(find "$WORKDIR/base_br" -maxdepth 3 -type f -name "*.img" -print0 2>/dev/null)
    rm -rf "$WORKDIR/base_br"
    STOCK_KEEP_DYN=""
    for p in vendor odm vendor_dlkm odm_dlkm system_dlkm; do
        if [ -f "$WORKDIR/base/${p}.img" ]; then
            STOCK_KEEP_DYN="$STOCK_KEEP_DYN $p"
        fi
    done
    STOCK_BOOT_KEEP=""
    for p in boot init_boot vendor_boot dtbo; do
        if [ -f "$WORKDIR/base/${p}.img" ]; then
            STOCK_BOOT_KEEP="$STOCK_BOOT_KEEP $p"
        fi
    done
    STOCK_VBMETA_KEEP=""
    for vf in "$WORKDIR/base"/vbmeta*.img; do
        if [ -f "$vf" ]; then
            STOCK_VBMETA_KEEP="$STOCK_VBMETA_KEEP $(basename "$vf" .img)"
        fi
    done
    STOCK_FW_KEEP=""
    for ff in "$WORKDIR/base"/*.img; do
        [ -f "$ff" ] || continue
        pname=$(basename "$ff" .img)
        case " system system_ext product $STOCK_KEEP_DYN $STOCK_BOOT_KEEP $STOCK_VBMETA_KEEP " in
            *" $pname "*) ;;
            *) STOCK_FW_KEEP="$STOCK_FW_KEEP $pname" ;;
        esac
    done
else
    echo "LỖI: File Base ROM Flyme không chứa payload.bin hay *.new.dat.br!"
    unzip -l "$WORKDIR/base.zip" | head -n 50
    exit 1
fi
rm -f "$WORKDIR/base.zip"

echo "=== [2/8] Trích xuất thông số phần cứng, Kernel, Overlay & VNDK từ Stock Flyme ==="
EROFS_COMP=$(detect_stock_erofs_comp)
echo "-> Thuật toán nén EROFS tương thích với Stock: $EROFS_COMP"

STOCK_KERNEL_VERSION="unknown"
if [ -f "$WORKDIR/base/boot.img" ]; then
    mkdir -p "$WORKDIR/boot_inspect"
    if (cd "$WORKDIR/boot_inspect" && "$BIN_DIR/magiskboot" unpack "$WORKDIR/base/boot.img" >/dev/null 2>&1); then
        if [ -f "$WORKDIR/boot_inspect/kernel" ]; then
            STOCK_KERNEL_VERSION=$(python3 - "$WORKDIR/boot_inspect/kernel" <<'PYEOF'
import re, sys
data = open(sys.argv[1], "rb").read()
m = re.search(rb"Linux version [^\x00\r\n]{4,200}", data)
print(m.group(0).decode("utf-8", errors="replace").strip() if m else "unknown")
PYEOF
)
        fi
    fi
    rm -rf "$WORKDIR/boot_inspect"
fi
echo "-> Stock Kernel: $STOCK_KERNEL_VERSION"

for part in vendor odm product system_ext system; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        extract_partition_img "$WORKDIR/base/${part}.img" "$WORKDIR/base_fs"
        # Xóa ngay các ảnh gốc không đóng vào payload để tiết kiệm dung lượng đĩa
        if [[ "$part" == "system" || "$part" == "product" || "$part" == "system_ext" ]]; then
            rm -f "$WORKDIR/base/${part}.img"
        fi
    fi
done

# Trích xuất Camera gốc Meizu (APK, quyền privapp-permissions, framework lib & native lib64) trước khi dọn base_fs
sudo python3 "$SCRIPTS_DIR/patch_rom.py" extract-meizu-camera \
    --stock-fs "$WORKDIR/base_fs" \
    --out-dir "$WORKDIR/meizu_camera"
sudo chown -R "$(id -u):$(id -g)" "$WORKDIR/meizu_camera" 2>/dev/null || true

VENDOR_PROP="$WORKDIR/base_fs/vendor/build.prop"
VENDOR_API_LEVEL="$(get_prop_safe "$VENDOR_PROP" "ro.vendor.api_level")"
BOARD_API_LEVEL="$(get_prop_safe "$VENDOR_PROP" "ro.board.api_level")"
VENDOR_ANDROID_VERSION="$(get_prop_safe "$VENDOR_PROP" "ro.vendor.build.version.release")"
VENDOR_VNDK_VERSION="$(get_prop_safe "$VENDOR_PROP" "ro.vndk.version")"
BOARD_PLATFORM="$(get_prop_safe "$VENDOR_PROP" "ro.board.platform")"

STOCK_KERNEL_VERSION_SAFE=$(printf '%s' "$STOCK_KERNEL_VERSION" | tr -d '"$`\\')
# Cập nhật config.env (tự động, xuất ra Artifact để theo dõi)
cat <<EOF > "$DEV_DIR/config.env"
# Tự động trích xuất từ Base ROM Flyme
DEVICE_CODENAME="${DEVICE_CODENAME}"
BASE_PRE_DEVICE="${BASE_PRE_DEVICE:-lucky08}"
BOARD_PLATFORM="${BOARD_PLATFORM:-unknown}"
STOCK_KERNEL_VERSION="${STOCK_KERNEL_VERSION_SAFE}"
VENDOR_ANDROID_VERSION="${VENDOR_ANDROID_VERSION:-unknown}"
VENDOR_API_LEVEL="${VENDOR_API_LEVEL:-unknown}"
BOARD_API_LEVEL="${BOARD_API_LEVEL:-unknown}"
VENDOR_VNDK_VERSION="${VENDOR_VNDK_VERSION:-none}"
EROFS_COMP="${EROFS_COMP}"

GROUP_NAME="${BASE_GROUP_NAME:-qti_dynamic_partitions}"
GROUP_SIZE="${BASE_GROUP_SIZE:-0}"
LCD_DENSITY="${LCD_DENSITY:-}"
EOF
echo "--- Nội dung config.env ---"
cat "$DEV_DIR/config.env"

# Trích xuất Overlay phần cứng, DisplayConfig và VINTF của Stock vào extracted/ (KHÔNG ghi đè file người dùng tự chỉnh)
for dir in "$WORKDIR/base_fs/product/overlay" "$WORKDIR/base_fs/system_ext/overlay"; do
    if [ -d "$dir" ]; then
        find "$dir" -maxdepth 2 -type f -name "*.apk" 2>/dev/null \
            | grep -iE "framework|display|cutout|power|systemui|wifi|settings|notch|device" \
            | xargs -r -I {} sudo cp -f {} "$DEV_DIR/extracted/overlay/" || true
    fi
done
if [ -d "$WORKDIR/base_fs/product/etc/displayconfig" ]; then
    sudo cp -a "$WORKDIR/base_fs/product/etc/displayconfig/." "$DEV_DIR/extracted/displayconfig/" 2>/dev/null || true
fi
for vsub in vendor odm system_ext product; do
    if [ -d "$WORKDIR/base_fs/${vsub}/etc/vintf" ]; then
        mkdir -p "$DEV_DIR/extracted/vintf/$vsub"
        sudo cp -a "$WORKDIR/base_fs/${vsub}/etc/vintf/." "$DEV_DIR/extracted/vintf/$vsub/" 2>/dev/null || true
    fi
done
sudo chown -R "$(id -u):$(id -g)" "$DEV_DIR/extracted" 2>/dev/null || true

# Giải phóng ngay các image stock không cần đóng vào payload (system/product/system_ext lấy từ donor)
rm -f "$WORKDIR/base/system.img" "$WORKDIR/base/product.img" "$WORKDIR/base/system_ext.img"
sudo rm -rf "$WORKDIR/base_fs/system" "$WORKDIR/base_fs/product"
show_disk

echo "=== [3/8] Tải, kiểm tra & bung Port ROM (HyperOS Donor) ==="
download_rom "$PORT_URL" "$WORKDIR/port.zip"
python3 "$SCRIPTS_DIR/build_payload.py" inspect \
    --input "$WORKDIR/port.zip" \
    --proto-dir "$BIN_DIR" \
    --out-json "$WORKDIR/port_payload_info.json"

PORT_DUMP_LIST=$(python3 - "$WORKDIR/port_payload_info.json" <<'PYEOF'
import json, sys
info = json.load(open(sys.argv[1], encoding="utf-8"))
avail = {p["name"] for p in info.get("partitions", [])}
want = [p for p in ("system", "system_ext", "product", "mi_ext") if p in avail]
if not want:
    sys.stderr.write("LỖI: Port ROM không chứa system/system_ext/product!\n")
    sys.exit(1)
print(",".join(want))
PYEOF
)
echo "-> Bung phân vùng Donor từ HyperOS payload.bin: $PORT_DUMP_LIST"
"$BIN_DIR/payload-dumper-go" -p "$PORT_DUMP_LIST" -o "$WORKDIR/port" "$WORKDIR/port.zip"
rm -f "$WORKDIR/port.zip"

for part in system system_ext product mi_ext; do
    if [ -f "$WORKDIR/port/${part}.img" ]; then
        extract_partition_img "$WORKDIR/port/${part}.img" "$WORKDIR/build"
        rm -f "$WORKDIR/port/${part}.img"
    fi
done
show_disk

echo "=== [4/8] Nhận diện phiên bản HyperOS & đối chiếu tương thích ==="
sudo python3 "$SCRIPTS_DIR/patch_rom.py" detect-version \
    --build-dir "$WORKDIR/build" \
    --port-info "$WORKDIR/port_payload_info.json" \
    --port-url "$PORT_URL" \
    --out-env "$WORKDIR/port_meta.env"
sudo chown "$(id -u):$(id -g)" "$WORKDIR/port_meta.env"
# shellcheck disable=SC1090
source "$WORKDIR/port_meta.env"

sudo python3 "$SCRIPTS_DIR/patch_rom.py" compat-check \
    --stock-fs "$WORKDIR/base_fs" \
    --build-dir "$WORKDIR/build" \
    --kernel-version "$STOCK_KERNEL_VERSION" \
    --erofs-comp "$EROFS_COMP" \
    --out-report "$DEV_DIR/compat_report.txt"
sudo chown "$(id -u):$(id -g)" "$DEV_DIR/compat_report.txt"

echo "=== [5/8] Chỉnh sửa ROM (mi_ext, gỡ Updater, Debloat, vá VNDK, Overlay & Fixes) ==="
# 5a. Gộp mi_ext vào product và system_ext (bao gồm fs_config, file_contexts & build.prop)
if [ -d "$WORKDIR/build/mi_ext" ]; then
    if [ -d "$WORKDIR/build/mi_ext/product" ]; then
        sudo cp -a "$WORKDIR/build/mi_ext/product/." "$WORKDIR/build/product/"
    fi
    if [ -d "$WORKDIR/build/mi_ext/system_ext" ]; then
        sudo cp -a "$WORKDIR/build/mi_ext/system_ext/." "$WORKDIR/build/system_ext/"
    fi
    sudo python3 "$SCRIPTS_DIR/patch_rom.py" merge-mi-ext --build-dir "$WORKDIR/build"
    sudo rm -rf "$WORKDIR/build/mi_ext"
fi

# 5b. BẮT BUỘC: Gỡ đúng gói com.android.updater của HyperOS (tránh máy tự tải OTA của garnet)
sudo python3 "$SCRIPTS_DIR/patch_rom.py" remove-updater --build-dir "$WORKDIR/build"

# 5c. Debloat app rác HyperOS CN theo danh sách devices/lucky08/debloat.txt
if [ "$ENABLE_DEBLOAT" = "true" ] && [ -f "$DEV_DIR/debloat.txt" ]; then
    sudo python3 "$SCRIPTS_DIR/patch_rom.py" debloat \
        --build-dir "$WORKDIR/build" \
        --list-file "$DEV_DIR/debloat.txt" \
        --report "$DEV_DIR/compat_report.txt"
    sudo chown "$(id -u):$(id -g)" "$DEV_DIR/compat_report.txt" 2>/dev/null || true
fi

# 5d. Vá VNDK APEX & VINTF manifest nếu Vendor cần VNDK 33/34
sudo python3 "$SCRIPTS_DIR/patch_rom.py" patch-vndk \
    --stock-fs "$WORKDIR/base_fs" \
    --build-dir "$WORKDIR/build" \
    --vndk-version "$VENDOR_VNDK_VERSION" \
    --vendor-api "$VENDOR_API_LEVEL"

# Dọn sạch base_fs sau khi xong compat-check và patch-vndk để giải phóng dung lượng
sudo rm -rf "$WORKDIR/base_fs"

# 5e. Áp dụng BrickOS Universal Mods (GMS Services + Gboard + PackageInstaller mod + Privapp Whitelist)
APPLY_GMSCORE=false
if [ "$ENABLE_BRICKOS_MODS" = "true" ] && [ -d "$MODS_DIR" ]; then
    echo "-> Áp dụng BrickOS Universal Mods (region=${PORT_REGION:-China}, Android=${PORT_ANDROID_RELEASE:-16})..."
    if [ "${PORT_REGION:-China}" = "China" ]; then
        if [ -d "$MODS_DIR/gmsservices" ]; then
            echo "   + Cài đặt GMS Services, Play Store (Phonesky) & Gboard (LatinIMEGooglePrebuilt)..."
            sudo cp -a "$MODS_DIR/gmsservices/product/." "$WORKDIR/build/product/"
            sudo cp -a "$MODS_DIR/gmsservices/system_ext/." "$WORKDIR/build/system_ext/"
            MAPS_VER="A15"
            if [ "${PORT_ANDROID_RELEASE:-16}" = "14" ]; then
                MAPS_VER="A14"
            fi
            if [ -d "$MODS_DIR/gmsservices/maps/$MAPS_VER/framework" ]; then
                sudo mkdir -p "$WORKDIR/build/product/framework"
                sudo cp -a "$MODS_DIR/gmsservices/maps/$MAPS_VER/framework/." "$WORKDIR/build/product/framework/"
            fi
            # Tải thêm GoogleVelvet_CTS.apk (Circle to Search / Google App) nếu có sẵn trên release
            if [ -n "$GOOGLE_VELVET_CTS_URL" ]; then
                VELVET_TMP="$WORKDIR/GoogleVelvet_CTS.apk"
                rm -f "$VELVET_TMP" "${VELVET_TMP}.aria2"
                if command -v aria2c >/dev/null 2>&1; then
                    aria2c -q -x8 -s8 --max-tries=3 --retry-wait=2 --allow-overwrite=true \
                        -d "$WORKDIR" -o "GoogleVelvet_CTS.apk" "$GOOGLE_VELVET_CTS_URL" 2>/dev/null \
                        || curl -fsSL --retry 2 -o "$VELVET_TMP" "$GOOGLE_VELVET_CTS_URL" 2>/dev/null || true
                else
                    curl -fsSL --retry 2 -o "$VELVET_TMP" "$GOOGLE_VELVET_CTS_URL" 2>/dev/null || true
                fi
                if [ -s "$VELVET_TMP" ] && unzip -tq "$VELVET_TMP" >/dev/null 2>&1; then
                    sudo mkdir -p "$WORKDIR/build/product/priv-app/GoogleVelvet_CTS"
                    sudo cp -f "$VELVET_TMP" "$WORKDIR/build/product/priv-app/GoogleVelvet_CTS/GoogleVelvet_CTS.apk"
                    echo "   + Đã tải & cài GoogleVelvet_CTS.apk ($(du -h "$VELVET_TMP" | cut -f1))"
                else
                    echo "   CẢNH BÁO: Không tải được GoogleVelvet_CTS.apk (bỏ qua, GMS lõi vẫn đầy đủ)."
                fi
                rm -f "$VELVET_TMP" "${VELVET_TMP}.aria2"
            fi
            APPLY_GMSCORE=true
        fi

        if [ -f "$MODS_DIR/packageinstaller/MIUIPackageInstaller.apk" ]; then
            echo "   + Thay thế MIUIPackageInstaller bản mod..."
            sudo rm -rf "$WORKDIR/build/product/priv-app/MIUIPackageInstaller"
            sudo mkdir -p "$WORKDIR/build/product/priv-app/MIUIPackageInstaller" "$WORKDIR/build/product/etc/permissions"
            sudo cp -f "$MODS_DIR/packageinstaller/MIUIPackageInstaller.apk" \
                "$WORKDIR/build/product/priv-app/MIUIPackageInstaller/MIUIPackageInstaller.apk"
            if [ -f "$MODS_DIR/packageinstaller/privapp_whitelist_kashi.pkginstaller.xml" ]; then
                sudo cp -f "$MODS_DIR/packageinstaller/privapp_whitelist_kashi.pkginstaller.xml" \
                    "$WORKDIR/build/product/etc/permissions/"
            fi
        fi
    else
        if [ -f "$MODS_DIR/packageinstaller/GooglePackageInstaller.apk" ]; then
            echo "   + Thay thế GooglePackageInstaller bản mod (Global ROM)..."
            SYS_ROOT="$WORKDIR/build/system/system"
            [ -d "$SYS_ROOT" ] || SYS_ROOT="$WORKDIR/build/system"
            sudo rm -rf "$SYS_ROOT/priv-app/GooglePackageInstaller"
            sudo mkdir -p "$SYS_ROOT/priv-app/GooglePackageInstaller" "$SYS_ROOT/etc/permissions"
            sudo cp -f "$MODS_DIR/packageinstaller/GooglePackageInstaller.apk" \
                "$SYS_ROOT/priv-app/GooglePackageInstaller/GooglePackageInstaller.apk"
            if [ -f "$MODS_DIR/packageinstaller/privapp_whitelist_kashi.pkginstaller.xml" ]; then
                sudo cp -f "$MODS_DIR/packageinstaller/privapp_whitelist_kashi.pkginstaller.xml" \
                    "$SYS_ROOT/etc/permissions/"
            fi
        fi
    fi

    if [ -f "$MODS_DIR/privapp_whitelist_hyperos.xml" ]; then
        sudo mkdir -p "$WORKDIR/build/product/etc/permissions"
        sudo cp -f "$MODS_DIR/privapp_whitelist_hyperos.xml" \
            "$WORKDIR/build/product/etc/permissions/privapp_whitelist_hyperos.xml"
        echo "   + Đã thêm privapp_whitelist_hyperos.xml"
    fi
fi

# 5f. Áp dụng build.prop (LCD density nếu cấu hình + bật USB debugging sớm + ro.miui.has_gmscore=1)
PROP_ARGS=(--build-dir "$WORKDIR/build")
if [ -n "${LCD_DENSITY:-}" ]; then
    PROP_ARGS+=(--lcd-density "$LCD_DENSITY")
fi
if [ "$ENABLE_DEBUG_PROPS" = "true" ]; then
    PROP_ARGS+=(--debug-props)
fi
if [ "$APPLY_GMSCORE" = "true" ]; then
    PROP_ARGS+=(--enable-gmscore)
fi
sudo python3 "$SCRIPTS_DIR/patch_rom.py" apply-props "${PROP_ARGS[@]}"

# 5g. Vá Framework, CorePatch, Notification Fix (xBuild/PowerKeeper/SystemUI), Gboard & device_features
sudo env "PATH=$PATH" python3 "$SCRIPTS_DIR/patch_framework.py" \
    --build-dir "$WORKDIR/build" \
    --apktool "$BIN_DIR/apktool.jar" \
    --apkeditor "$BIN_DIR/APKEditor.jar" \
    --region "${PORT_REGION:-China}" \
    --report "$DEV_DIR/compat_report.txt"
sudo chown "$(id -u):$(id -g)" "$DEV_DIR/compat_report.txt" 2>/dev/null || true

# 5h. Bê Camera gốc Meizu vào /product và gỡ MiuiCamera không tương thích
if [ -d "$WORKDIR/meizu_camera" ]; then
    sudo python3 "$SCRIPTS_DIR/patch_rom.py" install-meizu-camera \
        --stage-dir "$WORKDIR/meizu_camera" \
        --build-dir "$WORKDIR/build" \
        --report "$DEV_DIR/compat_report.txt"
    sudo chown "$(id -u):$(id -g)" "$DEV_DIR/compat_report.txt" 2>/dev/null || true
    sudo rm -rf "$WORKDIR/meizu_camera"
fi

# 5i. Áp dụng Overlay phần cứng (extracted trước, overlay người dùng tùy chỉnh ghi đè sau)
sudo mkdir -p "$WORKDIR/build/product/overlay"
if [ -d "$DEV_DIR/extracted/overlay" ]; then
    sudo find "$DEV_DIR/extracted/overlay" -maxdepth 2 -type f -name "*.apk" \
        -exec cp -f {} "$WORKDIR/build/product/overlay/" \;
fi
if [ -d "$DEV_DIR/overlay" ]; then
    sudo find "$DEV_DIR/overlay" -maxdepth 2 -type f -name "*.apk" \
        -exec cp -f {} "$WORKDIR/build/product/overlay/" \;
fi

# 5j. Áp dụng DisplayConfig từ Stock (nếu người dùng chưa cung cấp bản tùy chỉnh trong fixes/)
if [ -d "$DEV_DIR/extracted/displayconfig" ] && [ -n "$(find "$DEV_DIR/extracted/displayconfig" -type f -print -quit 2>/dev/null)" ]; then
    if [ ! -d "$DEV_DIR/fixes/product/etc/displayconfig" ]; then
        sudo mkdir -p "$WORKDIR/build/product/etc/displayconfig"
        sudo cp -a "$DEV_DIR/extracted/displayconfig/." "$WORKDIR/build/product/etc/displayconfig/"
    fi
fi

# 5k. Áp dụng các bản vá tùy chỉnh của người dùng trong devices/lucky08/fixes/
if [ -d "$DEV_DIR/fixes" ]; then
    for sub in system system_ext product; do
        if [ -d "$DEV_DIR/fixes/$sub" ] && [ -d "$WORKDIR/build/$sub" ]; then
            sudo cp -a "$DEV_DIR/fixes/$sub/." "$WORKDIR/build/$sub/"
        fi
    done
fi

echo "=== [6/8] Đồng bộ fs_config/file_contexts & đóng gói lại EROFS ==="
for part in system system_ext product; do
    if [ -d "$WORKDIR/build/$part" ]; then
        sudo python3 "$SCRIPTS_DIR/patch_rom.py" sync-fs-meta \
            --build-dir "$WORKDIR/build" \
            --partition "$part"

        MOUNT_POINT=$(cat "$WORKDIR/build/config/${part}_mount_point")
        echo "-> Đóng gói ${part}.img (comp=$EROFS_COMP, mount_point=$MOUNT_POINT)..."
        if ! sudo "$BIN_DIR/mkfs.erofs" -z"$EROFS_COMP" -T 1230768000 \
            --mount-point="$MOUNT_POINT" \
            --fs-config-file="$WORKDIR/build/config/${part}_fs_config" \
            --file-contexts="$WORKDIR/build/config/${part}_file_contexts" \
            "$WORKDIR/repack/${part}.img" "$WORKDIR/build/$part"; then
            echo "   CẢNH BÁO: mkfs.erofs với -z$EROFS_COMP thất bại, thử lại với -zlz4hc,9..."
            sudo "$BIN_DIR/mkfs.erofs" -zlz4hc,9 -T 1230768000 \
                --mount-point="$MOUNT_POINT" \
                --fs-config-file="$WORKDIR/build/config/${part}_fs_config" \
                --file-contexts="$WORKDIR/build/config/${part}_file_contexts" \
                "$WORKDIR/repack/${part}.img" "$WORKDIR/build/$part"
        fi
        sudo chown "$(id -u):$(id -g)" "$WORKDIR/repack/${part}.img"
        sudo rm -rf "$WORKDIR/build/$part"
    fi
done
sudo rm -rf "$WORKDIR/build"
show_disk

echo "=== [7/8] Chuẩn bị phân vùng Stock (Vendor/ODM/DLKM/Boot/Firmware Flyme), vá vendor_boot & vbmeta ==="
PAYLOAD_PARTITIONS=()
for part in system system_ext product; do
    if [ -f "$WORKDIR/repack/${part}.img" ]; then
        PAYLOAD_PARTITIONS+=("$part")
    fi
done
if [ ${#PAYLOAD_PARTITIONS[@]} -eq 0 ]; then
    echo "LỖI: Không có phân vùng Donor (system/system_ext/product) nào được đóng gói!"
    exit 1
fi

for part in $STOCK_KEEP_DYN; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        mv -f "$WORKDIR/base/${part}.img" "$WORKDIR/repack/${part}.img"
        PAYLOAD_PARTITIONS+=("$part")
    fi
done

# Giữ nguyên toàn bộ phân vùng firmware gốc của Flyme (abl, xbl, xbl_config, tz, hyp, aop, modem, dsp, recovery, ...)
for part in $STOCK_FW_KEEP; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        mv -f "$WORKDIR/base/${part}.img" "$WORKDIR/repack/${part}.img"
        PAYLOAD_PARTITIONS+=("$part")
    fi
done

HAVE_VENDOR_BOOT=false
if [ -f "$WORKDIR/base/vendor_boot.img" ]; then
    HAVE_VENDOR_BOOT=true
fi

for part in $STOCK_BOOT_KEEP; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        if [ "$part" = "vendor_boot" ]; then
            echo "-> Vá vendor_boot.img (thêm androidboot.selinux=permissive vào cmdline/bootconfig)..."
            python3 "$SCRIPTS_DIR/patch_rom.py" patch-vendor-boot \
                --input "$WORKDIR/base/vendor_boot.img" \
                --output "$WORKDIR/repack/vendor_boot.img" \
                --magiskboot "$BIN_DIR/magiskboot" \
                --work-dir "$WORKDIR/vboot_patch" \
                --report "$DEV_DIR/compat_report.txt"
        elif [ "$part" = "boot" ] && [ "$HAVE_VENDOR_BOOT" = "false" ]; then
            echo "-> Không có vendor_boot.img, vá boot.img (thêm androidboot.selinux=permissive)..."
            python3 "$SCRIPTS_DIR/patch_rom.py" patch-vendor-boot \
                --input "$WORKDIR/base/boot.img" \
                --output "$WORKDIR/repack/boot.img" \
                --magiskboot "$BIN_DIR/magiskboot" \
                --work-dir "$WORKDIR/boot_patch" \
                --report "$DEV_DIR/compat_report.txt"
        else
            mv -f "$WORKDIR/base/${part}.img" "$WORKDIR/repack/${part}.img"
        fi
        PAYLOAD_PARTITIONS+=("$part")
    fi
done

# Vá cờ disable-verity & disable-verification (flags |= 3) trực tiếp trên vbmeta stock
HAVE_VBMETA=false
for part in $STOCK_VBMETA_KEEP; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        python3 "$SCRIPTS_DIR/build_payload.py" patch-vbmeta \
            --input "$WORKDIR/base/${part}.img" \
            --output "$WORKDIR/repack/${part}.img"
        PAYLOAD_PARTITIONS+=("$part")
        if [ "$part" = "vbmeta" ]; then
            HAVE_VBMETA=true
        fi
    fi
done
if [ "$HAVE_VBMETA" = "false" ]; then
    echo "-> Không thấy vbmeta.img trong Stock, tạo mới bằng avbtool (--flags 3)..."
    python3 "$BIN_DIR/avbtool" make_vbmeta_image --flags 3 --padding_size 4096 --output "$WORKDIR/repack/vbmeta.img"
    PAYLOAD_PARTITIONS+=("vbmeta")
fi
rm -rf "$WORKDIR/base"

echo "--- Kích thước các phân vùng sẽ đóng vào payload.bin ---"
ls -lh "$WORKDIR/repack/"

echo "=== [8/8] Build payload.bin & đóng file ZIP thành phẩm ==="
BUILD_TIMESTAMP=$(TZ="Asia/Ho_Chi_Minh" date "+%d%m%Y_%H%M%S")
OUTPUT_ZIP_NAME="${DEVICE_NAME}_${HYPEROS_VERSION}_${BUILD_TIMESTAMP}.zip"
OUTPUT_ZIP_PATH="$OUT_DIR/$OUTPUT_ZIP_NAME"

PART_CSV=$(IFS=,; echo "${PAYLOAD_PARTITIONS[*]}")
echo "-> Tên file đầu ra mặc định: $OUTPUT_ZIP_NAME"
echo "-> Danh sách phân vùng payload.bin: $PART_CSV"

python3 "$SCRIPTS_DIR/build_payload.py" build \
    --proto-dir "$BIN_DIR" \
    --base-info "$WORKDIR/base_payload_info.json" \
    --images-dir "$WORKDIR/repack" \
    --partitions "$PART_CSV" \
    --output-zip "$OUTPUT_ZIP_PATH" \
    --work-dir "$WORKDIR/payload_work" \
    --simg2img "$BIN_DIR/simg2img" \
    --hyperos-version "$HYPEROS_VERSION" \
    --device "${BASE_PRE_DEVICE:-$DEVICE_CODENAME}" \
    --post-build "${PORT_FINGERPRINT:-}" \
    --post-sdk "${PORT_SDK:-}" \
    --post-security-patch "${PORT_SECURITY_PATCH:-}" \
    --compression "$PAYLOAD_COMPRESSION" \
    --xz-preset "$PAYLOAD_XZ_PRESET" \
    --remove-input-images \
    --remove-temp-payload \
    --save-properties "$DEV_DIR/payload_properties.txt"

echo "=== Xác thực file ZIP & payload.bin bằng payload-dumper-go ==="
"$BIN_DIR/payload-dumper-go" -l "$OUTPUT_ZIP_PATH"

sudo rm -rf "$WORKDIR"
echo "================================================================="
echo "HOÀN TẤT!"
echo "File thành phẩm : $OUTPUT_ZIP_PATH"
echo "Dung lượng      : $(du -h "$OUTPUT_ZIP_PATH" | cut -f1)"
echo "SHA-256         : $(sha256sum "$OUTPUT_ZIP_PATH" | cut -d' ' -f1)"
echo "================================================================="
