#!/bin/bash
set -euo pipefail

WORKDIR="${WORKDIR:-$(pwd)/work}"
DEV_DIR="${DEV_DIR:-$(pwd)/devices/lucky08}"
BUILD_DIR="$WORKDIR/build"
DEBLOAT_LIST="$DEV_DIR/debloat.txt"

echo "=== Bắt đầu Debloat ==="

sudo rm -rf "$BUILD_DIR/product/etc/auto-install"*
sudo rm -rf "$BUILD_DIR/product/etc/permissions/cn.google.services.xml"

debloat_apps=()
debloat_paths=()
if [[ -f "$DEBLOAT_LIST" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=$(printf '%s' "$line" | tr -d '\r' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
        [[ -z "$line" || "$line" == \#* ]] && continue
        if [[ "$line" == */* ]]; then
            debloat_paths+=("$line")
        else
            debloat_apps+=("$line")
        fi
    done < "$DEBLOAT_LIST"
fi

for rel_path in "${debloat_paths[@]}"; do
    if [[ -e "$BUILD_DIR/$rel_path" ]]; then
        echo "Removing path: $BUILD_DIR/$rel_path"
        sudo rm -rf "$BUILD_DIR/$rel_path"
    fi
done

search_roots=()
for root in \
    "$BUILD_DIR/system/app" \
    "$BUILD_DIR/system/priv-app" \
    "$BUILD_DIR/system/data-app" \
    "$BUILD_DIR/system/system/app" \
    "$BUILD_DIR/system/system/priv-app" \
    "$BUILD_DIR/system/system/data-app" \
    "$BUILD_DIR/system_ext/app" \
    "$BUILD_DIR/system_ext/priv-app" \
    "$BUILD_DIR/product/app" \
    "$BUILD_DIR/product/priv-app" \
    "$BUILD_DIR/product/data-app" \
    "$BUILD_DIR/product/pangu/system/app" \
    "$BUILD_DIR/product/pangu/system/priv-app" \
    "$BUILD_DIR/mi_ext/product/app" \
    "$BUILD_DIR/mi_ext/product/priv-app"; do
    [[ -d "$root" ]] && search_roots+=("$root")
done

if (( ${#search_roots[@]} > 0 && ${#debloat_apps[@]} > 0 )); then
    find_args=(-maxdepth 2 -type d '(')
    for index in "${!debloat_apps[@]}"; do
        (( index > 0 )) && find_args+=(-o)
        find_args+=(-name "${debloat_apps[$index]}")
    done
    find_args+=(')' -print0)

    app_dirs=()
    while IFS= read -r -d '' app_dir; do
        app_dirs+=("$app_dir")
    done < <(sudo find "${search_roots[@]}" "${find_args[@]}" || true)

    for app_dir in "${app_dirs[@]}"; do
        [[ -d "$app_dir" ]] || continue
        echo "Removing directory: $app_dir"
        sudo rm -rf "$app_dir"
    done
fi

echo "=== Debloat Done ==="
