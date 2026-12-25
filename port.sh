#!/bin/bash
set -e

BASE_URL="$1"
PORT_URL="$2"
BUILD_NAME="$3"
SUPER_SIZE_INPUT="$4"

SCRIPT_DIR="$(pwd)"
WORKDIR="$SCRIPT_DIR/work"
BIN_DIR="$SCRIPT_DIR/bin"
DEV_DIR="$SCRIPT_DIR/devices/lucky08"
OUT_DIR="$SCRIPT_DIR/out"

chmod +x "$BIN_DIR"/* "$SCRIPT_DIR/debloat.sh" 2>/dev/null || true
mkdir -p "$WORKDIR"/{base,base_fs,port,build,repack} "$OUT_DIR" "$DEV_DIR"/{overlay,fixes/system_ext/etc/vintf,fixes/product/etc/vintf}

# Nạp cấu hình hiện có (nếu có)
[ -f "$DEV_DIR/config.env" ] && source "$DEV_DIR/config.env"

download_rom() {
    local URL="$1"
    local DEST="$2"
    local DIR="$(dirname "$DEST")"
    local FILE="$(basename "$DEST")"

    URL=$(echo "$URL" | sed 's/^Https:/https:/i; s/^Http:/http:/i')

    if [[ "$URL" == *"drive.google.com"* ]]; then
        echo "Phát hiện link Google Drive..."
        gdown --fuzzy "$URL" -O "$DEST"
    elif [[ "$URL" == *"pixeldrain.com/u/"* ]]; then
        echo "Phát hiện link Pixeldrain..."
        local ID="${URL##*/u/}"
        ID="${ID%%\?*}"
        aria2c -x16 -s16 -k1M -d "$DIR" -o "$FILE" "https://pixeldrain.com/api/file/$ID"
    else
        echo "Đang giải mã và tải Direct/Redirect Link..."
        local REAL_URL
        REAL_URL=$(curl -sL -A "Mozilla/5.0" --range 0-0 -o /dev/null -w '%{url_effective}' "$URL")
        echo "Direct URL: $REAL_URL"
        aria2c -x16 -s16 -k1M -U "Mozilla/5.0" -d "$DIR" -o "$FILE" "$REAL_URL"
    fi
}

echo "=== [1/7] Tải Base ROM (Flyme) và trích xuất thông số tự động ==="
download_rom "$BASE_URL" "$WORKDIR/base.zip"

# 1a. Tự động đọc dynamic_partitions_info.txt nếu có trong Base zip
if unzip -l "$WORKDIR/base.zip" | grep -q "dynamic_partitions_info.txt"; then
    unzip -p "$WORKDIR/base.zip" dynamic_partitions_info.txt > "$WORKDIR/dp_info.txt"
    AUTO_SUPER=$(grep "^super_partition_size=" "$WORKDIR/dp_info.txt" | cut -d'=' -f2 | tr -d '\r')
    AUTO_GROUP=$(grep "^super_partition_groups=" "$WORKDIR/dp_info.txt" | cut -d'=' -f2 | tr -d '\r')
    AUTO_GSIZE=$(grep "^super_${AUTO_GROUP}_group_size=" "$WORKDIR/dp_info.txt" | cut -d'=' -f2 | tr -d '\r')
    [ -n "$AUTO_SUPER" ] && SUPER_SIZE="$AUTO_SUPER"
    [ -n "$AUTO_GROUP" ] && GROUP_NAME="$AUTO_GROUP"
    [ -n "$AUTO_GSIZE" ] && GROUP_SIZE="$AUTO_GSIZE"
fi

# Ưu tiên SUPER_SIZE nhập tay từ GitHub Actions (nếu có)
if [ -n "$SUPER_SIZE_INPUT" ]; then
    SUPER_SIZE="$SUPER_SIZE_INPUT"
    GROUP_SIZE=$((SUPER_SIZE - 4194304))
fi

GROUP_NAME="${GROUP_NAME:-qti_dynamic_partitions}"
METADATA_SIZE="${METADATA_SIZE:-65536}"
METADATA_SLOTS="${METADATA_SLOTS:-3}"

echo "=== [2/7] Bung Base ROM (Flyme) -> trích Vendor API, Overlay & VINTF ==="
"$BIN_DIR/payload-dumper-go" -p vendor,odm,vendor_dlkm,odm_dlkm,vbmeta,vbmeta_system,product,system_ext -o "$WORKDIR/base" "$WORKDIR/base.zip"
rm -f "$WORKDIR/base.zip"

# Giải nén tạm vendor, product, system_ext của Flyme để lấy thông số & overlay
for part in vendor product system_ext; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        sudo "$BIN_DIR/extract.erofs" -i "$WORKDIR/base/${part}.img" -x -o "$WORKDIR/base_fs" || true
    fi
done

VENDOR_PROP="$WORKDIR/base_fs/vendor/build.prop"
if [ -f "$VENDOR_PROP" ]; then
    VENDOR_API_LEVEL=$(grep "^ro.vendor.api_level=" "$VENDOR_PROP" | cut -d'=' -f2 | tr -d '\r' || echo "unknown")
    VENDOR_ANDROID_VERSION=$(grep "^ro.vendor.build.version.release=" "$VENDOR_PROP" | cut -d'=' -f2 | tr -d '\r' || echo "unknown")
    VENDOR_VNDK_VERSION=$(grep "^ro.vndk.version=" "$VENDOR_PROP" | cut -d'=' -f2 | tr -d '\r' || echo "unknown")
fi

# Lưu lại config.env cập nhật nhất (sẽ được xuất ra Artifact)
cat <<EOF > "$DEV_DIR/config.env"
# Tự động trích xuất từ Base ROM Flyme
DEVICE_CODENAME="lucky08"
VENDOR_ANDROID_VERSION="${VENDOR_ANDROID_VERSION:-unknown}"
VENDOR_API_LEVEL="${VENDOR_API_LEVEL:-unknown}"
VENDOR_VNDK_VERSION="${VENDOR_VNDK_VERSION:-unknown}"

SUPER_SIZE="${SUPER_SIZE:-CAN_LAY_TU_FASTBOOT}"
GROUP_NAME="${GROUP_NAME}"
GROUP_SIZE="${GROUP_SIZE:-CAN_LAY_TU_FASTBOOT}"
METADATA_SIZE="${METADATA_SIZE}"
METADATA_SLOTS="${METADATA_SLOTS}"
EOF
echo "--- Nội dung config.env ---"
cat "$DEV_DIR/config.env"

# Gom Overlay phần cứng & VINTF từ Flyme
for dir in "$WORKDIR/base_fs/product/overlay" "$WORKDIR/base_fs/system_ext/overlay"; do
    if [ -d "$dir" ]; then
        find "$dir" -maxdepth 2 -type f -name "*.apk" \
            | grep -iE "framework|display|cutout|power|systemui|wifi|settings|notch|device" \
            | xargs -r -I {} cp -f {} "$DEV_DIR/overlay/"
    fi
done
cp -a "$WORKDIR/base_fs/system_ext/etc/vintf/." "$DEV_DIR/fixes/system_ext/etc/vintf/" 2>/dev/null || true
cp -a "$WORKDIR/base_fs/product/etc/vintf/." "$DEV_DIR/fixes/product/etc/vintf/" 2>/dev/null || true

# Dọn ngay file tạm của Base để giải phóng ổ cứng trước khi tải Port ROM
sudo rm -rf "$WORKDIR/base_fs" "$WORKDIR/base/product.img" "$WORKDIR/base/system_ext.img"

# Kiểm tra SUPER_SIZE trước khi tốn thời gian tải Port ROM
if [[ "$SUPER_SIZE" == "CAN_LAY_TU_FASTBOOT" || -z "$SUPER_SIZE" ]]; then
    echo "================================================================="
    echo "DỪNG LẠI: File Flyme zip không có dynamic_partitions_info.txt!"
    echo "-> Thông số Vendor, Overlay và VINTF đã được trích xuất xong (xem Artifact)."
    echo "-> Hãy lấy SUPER_SIZE bằng lệnh: fastboot getvar partition-size:super"
    echo "-> Sau đó điền vào ô 'super_size' khi chạy lại workflow (hoặc vào config.env)."
    echo "================================================================="
    exit 1
fi

echo "=== [3/7] Tải và bung Port ROM (HyperOS) ==="
download_rom "$PORT_URL" "$WORKDIR/port.zip"
"$BIN_DIR/payload-dumper-go" -p system,system_ext,product,mi_ext -o "$WORKDIR/port" "$WORKDIR/port.zip"
rm -f "$WORKDIR/port.zip"

echo "=== [4/7] Giải nén phân vùng EROFS của HyperOS ==="
for part in system system_ext product mi_ext; do
    if [ -f "$WORKDIR/port/${part}.img" ]; then
        sudo "$BIN_DIR/extract.erofs" -i "$WORKDIR/port/${part}.img" -x -o "$WORKDIR/build"
        rm -f "$WORKDIR/port/${part}.img"
    fi
done

echo "=== [5/7] Gộp mi_ext, áp Overlay, Fixes và chạy debloat.sh ==="
if [ -d "$WORKDIR/build/mi_ext/product" ]; then
    sudo cp -a "$WORKDIR/build/mi_ext/product/." "$WORKDIR/build/product/"
fi
if [ -d "$WORKDIR/build/mi_ext/system_ext" ]; then
    sudo cp -a "$WORKDIR/build/mi_ext/system_ext/." "$WORKDIR/build/system_ext/"
fi
if [ -f "$WORKDIR/build/mi_ext/etc/build.prop" ]; then
    sudo sh -c "cat '$WORKDIR/build/mi_ext/etc/build.prop' >> '$WORKDIR/build/product/etc/build.prop'"
fi
sudo rm -rf "$WORKDIR/build/mi_ext"

if [ -d "$DEV_DIR/overlay" ] && [ "$(ls -A "$DEV_DIR/overlay" | grep -v '.gitkeep')" ]; then
    sudo find "$DEV_DIR/overlay" -maxdepth 2 -type f -name "*.apk" -exec cp -f {} "$WORKDIR/build/product/overlay/" \;
fi

if [ -d "$DEV_DIR/fixes" ]; then
    for sub in system system_ext product; do
        if [ -d "$DEV_DIR/fixes/$sub" ]; then
            sudo cp -a "$DEV_DIR/fixes/$sub/." "$WORKDIR/build/$sub/"
        fi
    done
fi

WORKDIR="$WORKDIR" DEV_DIR="$DEV_DIR" bash "$SCRIPT_DIR/debloat.sh"

echo "=== [6/7] Đóng gói lại EROFS và tạo super.img ==="
for part in system system_ext product; do
    if [ -d "$WORKDIR/build/$part" ]; then
        sudo "$BIN_DIR/mkfs.erofs" -zlz4hc,9 -T 1230768000 \
            --mount-point="/$part" \
            "$WORKDIR/repack/${part}.img" "$WORKDIR/build/$part"
        sudo rm -rf "$WORKDIR/build/$part"
    fi
done

for part in vendor odm vendor_dlkm odm_dlkm; do
    if [ -f "$WORKDIR/base/${part}.img" ]; then
        mv "$WORKDIR/base/${part}.img" "$WORKDIR/repack/"
    fi
done

LPMAKE_ARGS="--metadata-size $METADATA_SIZE --super-name super --metadata-slots $METADATA_SLOTS --device super:$SUPER_SIZE --group ${GROUP_NAME}:${GROUP_SIZE}"

for part in system system_ext product vendor odm vendor_dlkm odm_dlkm; do
    IMG="$WORKDIR/repack/${part}.img"
    if [ -f "$IMG" ]; then
        SIZE=$(stat -c%s "$IMG")
        LPMAKE_ARGS="$LPMAKE_ARGS --partition ${part}_a:readonly:${SIZE}:${GROUP_NAME} --image ${part}_a=${IMG} --partition ${part}_b:readonly:0:${GROUP_NAME}"
    fi
done

"$BIN_DIR/lpmake" $LPMAKE_ARGS --sparse --output "$WORKDIR/repack/super.img"
python3 "$BIN_DIR/avbtool" make_vbmeta_image --flags 3 --padding_size 4096 --output "$WORKDIR/repack/vbmeta.img"

echo "=== [7/7] Đóng gói Fastboot ROM thành phẩm ==="
mkdir -p "$WORKDIR/final/images"
mv "$WORKDIR/repack/super.img" "$WORKDIR/repack/vbmeta.img" "$WORKDIR/final/images/"
cp -a "$DEV_DIR/flash_template/." "$WORKDIR/final/" 2>/dev/null || true

cd "$WORKDIR/final"
7z a -tzip -mx=1 "$OUT_DIR/${BUILD_NAME}.zip" ./*
echo "Hoàn tất! File thành phẩm: $OUT_DIR/${BUILD_NAME}.zip"
