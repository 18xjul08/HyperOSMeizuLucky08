#!/bin/bash
set -euo pipefail

echo "==============================================================="
echo "  Flash HyperOS Port cho Meizu Lucky 08 (Fastboot / Fastbootd)"
echo "==============================================================="
echo "Cách 1 (Khuyến nghị): Flash trực tiếp file ZIP (chứa payload.bin) qua"
echo "  Recovery hỗ trợ A/B payload / adb sideload / Fastboot Enhance."
echo "Cách 2 (Fastbootd thủ công): Dùng payload-dumper-go bung file ZIP vào"
echo "  thư mục images/ rồi chạy script này."
echo ""
read -r -p "Đảm bảo máy đang ở Bootloader (Fastboot). Nhấn Enter để bắt đầu..."

if [ -f images/vbmeta.img ]; then
    fastboot --disable-verity --disable-verification flash vbmeta images/vbmeta.img
fi
if [ -f images/vbmeta_system.img ]; then
    fastboot --disable-verity --disable-verification flash vbmeta_system images/vbmeta_system.img
fi

echo "Chuyển sang chế độ Fastbootd (userspace)..."
fastboot reboot fastboot

fastboot flash system images/system.img
fastboot flash system_ext images/system_ext.img
fastboot flash product images/product.img

read -r -p "[Bắt buộc khi cài lần đầu] Nhấn Enter để Wipe Data (fastboot -w)..."
fastboot -w
fastboot reboot
echo "Hoàn tất! Lần boot đầu tiên có thể mất 10-15 phút."
