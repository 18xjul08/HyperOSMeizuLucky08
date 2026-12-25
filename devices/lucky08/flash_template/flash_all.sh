#!/bin/bash
set -e

echo "==================================================="
echo "  Flash HyperOS Port cho Meizu Lucky 08 (Fastboot)"
echo "==================================================="
read -p "Đảm bảo máy đang ở Fastboot/Fastbootd. Nhấn Enter để bắt đầu..."

fastboot flash vbmeta --disable-verity --disable-verification images/vbmeta.img
fastboot flash super images/super.img

read -p "[Bắt buộc khi cài lần đầu] Nhấn Enter để Wipe Data (fastboot -w)..."
fastboot -w
fastboot reboot
echo "Hoàn tất! Lần boot đầu tiên có thể mất 3-5 phút."
