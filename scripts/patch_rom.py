#!/usr/bin/env python3
"""
Helper utilities for HyperOS -> Meizu Lucky 08 porting pipeline:
- detect-version: Extract HyperOS incremental version (e.g. OS3.0.304.0.WNRCNXM) & build metadata
- compat-check:   Verify platform, kernel, VNDK, SELinux mapping, and VINTF HAL compatibility
- merge-mi-ext:   Merge mi_ext fs_config, file_contexts, and build.prop into product & system_ext
- remove-updater: Remove ONLY com.android.updater APK package (prevent accidental garnet OTA)
- debloat:        Remove HyperOS bloatware listed in devices/lucky08/debloat.txt (folder or package name)
- patch-vndk:     Copy required stock VNDK APEX & inject <vendor-ndk> into system_ext VINTF manifest
- apply-props:    Apply optional LCD density & debug props cleanly
- sync-fs-meta:   Reconcile fs_config & file_contexts for all added/modified files before mkfs.erofs
"""

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


def read_props(prop_path: Path) -> Dict[str, str]:
    props: Dict[str, str] = {}
    if not prop_path.is_file():
        return props
    for line in prop_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def sanitize_filename_token(token: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", token.strip())
    return cleaned.strip("._-") or "HyperOS"


def sh_quote(val: str) -> str:
    return "'" + val.replace("'", "'\"'\"'") + "'"


def cmd_detect_version(args):
    build_dir = Path(args.build_dir)
    prop_candidates = [
        build_dir / "mi_ext" / "etc" / "build.prop",
        build_dir / "product" / "etc" / "build.prop",
        build_dir / "system_ext" / "etc" / "build.prop",
        build_dir / "system" / "system" / "build.prop",
        build_dir / "system" / "build.prop",
    ]
    merged_props: Dict[str, str] = {}
    # Read in reverse priority so higher-priority prop files win
    for path in reversed(prop_candidates):
        merged_props.update(read_props(path))

    port_info: Dict = {}
    if args.port_info and Path(args.port_info).is_file():
        port_info = json.loads(Path(args.port_info).read_text(encoding="utf-8"))
    port_ota_meta = port_info.get("ota_metadata") or {}

    version = ""
    for key in (
        "ro.mi.os.version.incremental",
        "ro.product.build.version.incremental",
        "ro.system.build.version.incremental",
        "ro.build.version.incremental",
    ):
        val = merged_props.get(key, "").strip()
        if val:
            version = val
            break

    if not version:
        val = port_ota_meta.get("post-build-incremental", "").strip()
        if val:
            version = val

    if not version:
        # Fallback: scan URL / post-build for HyperOS pattern like OS3.0.304.0.WNRCNXM
        haystack = " ".join(
            [
                args.port_url or "",
                port_ota_meta.get("post-build", ""),
                merged_props.get("ro.product.build.fingerprint", ""),
            ]
        )
        m = re.search(r"(OS\d+\.\d+\.\d+\.\d+\.[A-Z0-9]+)", haystack)
        if m:
            version = m.group(1)

    hyperos_version = sanitize_filename_token(version or "HyperOS")
    port_sdk = (
        merged_props.get("ro.product.build.version.sdk")
        or merged_props.get("ro.system.build.version.sdk")
        or merged_props.get("ro.build.version.sdk")
        or port_ota_meta.get("post-sdk-level", "")
    )
    port_release = (
        merged_props.get("ro.product.build.version.release")
        or merged_props.get("ro.system.build.version.release")
        or merged_props.get("ro.build.version.release", "")
    )
    port_patch = (
        merged_props.get("ro.build.version.security_patch")
        or port_ota_meta.get("post-security-patch-level", "")
    )
    port_fingerprint = (
        merged_props.get("ro.product.build.fingerprint")
        or merged_props.get("ro.system.build.fingerprint")
        or port_ota_meta.get("post-build", "")
    )
    port_device = (
        merged_props.get("ro.product.product.device")
        or merged_props.get("ro.product.system.device")
        or port_ota_meta.get("pre-device", "")
    )
    mod_device = merged_props.get("ro.product.mod_device", "").lower()
    miui_region = merged_props.get("ro.miui.region", "").upper()
    if "_global" in mod_device or re.search(r"(MIXM|EUXM|INXM|IDXM|RUXM|TWXM|TRXM)$", hyperos_version):
        port_region = "Global"
    elif miui_region and miui_region != "CN" and "CNXM" not in hyperos_version:
        port_region = "Global"
    else:
        port_region = "China"

    lines = [
        f"HYPEROS_VERSION={sh_quote(hyperos_version)}",
        f"PORT_SDK={sh_quote(port_sdk)}",
        f"PORT_ANDROID_RELEASE={sh_quote(port_release)}",
        f"PORT_SECURITY_PATCH={sh_quote(port_patch)}",
        f"PORT_FINGERPRINT={sh_quote(port_fingerprint)}",
        f"PORT_DEVICE={sh_quote(port_device)}",
        f"PORT_REGION={sh_quote(port_region)}",
    ]
    out_path = Path(args.out_env)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        f"[detect-version] HYPEROS_VERSION={hyperos_version} "
        f"(Android {port_release}, SDK {port_sdk}, device={port_device}, region={port_region})"
    )


def _collect_vintf_hals(vintf_dirs: List[Path], require_only: bool = False) -> Set[str]:
    hals: Set[str] = set()
    for d in vintf_dirs:
        if not d.is_dir():
            continue
        for xml_file in d.rglob("*.xml"):
            try:
                root = ET.parse(xml_file).getroot()
            except Exception:
                continue
            for hal in root.findall(".//hal"):
                if require_only and hal.attrib.get("optional", "").lower() == "true":
                    continue
                name_el = hal.find("name")
                if name_el is not None and name_el.text:
                    hals.add(name_el.text.strip())
    return hals


def cmd_compat_check(args):
    stock_fs = Path(args.stock_fs)
    build_dir = Path(args.build_dir)
    report_path = Path(args.out_report)

    vendor_props = read_props(stock_fs / "vendor" / "build.prop")
    odm_props = read_props(stock_fs / "odm" / "etc" / "build.prop")

    vndk_ver = vendor_props.get("ro.vndk.version", "")
    vendor_api = vendor_props.get("ro.vendor.api_level", "")
    board_api = vendor_props.get("ro.board.api_level", "")
    platform = vendor_props.get("ro.board.platform", "") or odm_props.get("ro.board.platform", "")
    vendor_rel = vendor_props.get("ro.vendor.build.version.release", "")
    vendor_fp = vendor_props.get("ro.vendor.build.fingerprint", "")
    kernel_ver = args.kernel_version or "unknown"
    erofs_comp = args.erofs_comp or "lz4hc,9"

    lines: List[str] = [
        "================================================================",
        "  BÁO CÁO ĐỐI CHIẾU TƯƠNG THÍCH (Lucky 08 Stock vs HyperOS Port)",
        "================================================================",
        f"Stock Platform         : {platform or 'unknown'}",
        f"Stock Kernel           : {kernel_ver}",
        f"Stock Vendor Android   : {vendor_rel or 'unknown'}",
        f"Stock Vendor API Level : {vendor_api or 'unknown'}",
        f"Stock Board API Level  : {board_api or 'unknown'}",
        f"Stock VNDK Version     : {vndk_ver or 'none (API 35+)'}",
        f"Stock Vendor FP        : {vendor_fp or 'unknown'}",
        f"EROFS Compression      : {erofs_comp}",
        "",
    ]

    warnings: List[str] = []
    if platform and platform.lower() != "parrot":
        warnings.append(f"[CẢNH BÁO] ro.board.platform='{platform}' khác 'parrot' (Snapdragon 7s Gen 2)!")
    if kernel_ver != "unknown" and "5.10" not in kernel_ver:
        warnings.append(f"[CẢNH BÁO] Kernel '{kernel_ver}' không thuộc nhánh 5.10 (garnet dùng 5.10)!")

    # Check SELinux mapping file for vendor API level
    effective_api = vendor_api or board_api
    if effective_api:
        cil_path = build_dir / "system" / "system" / "etc" / "selinux" / "mapping" / f"{effective_api}.0.cil"
        if cil_path.is_file():
            lines.append(f"[OK] SELinux mapping tồn tại: {effective_api}.0.cil")
        else:
            warnings.append(f"[CẢNH BÁO] Thiếu SELinux mapping cho Vendor API {effective_api}: {cil_path.name}")

    # Check VNDK APEX availability
    if vndk_ver.isdigit():
        apex_name = f"com.android.vndk.v{vndk_ver}.apex"
        donor_apex = build_dir / "system_ext" / "apex" / apex_name
        stock_apex = stock_fs / "system_ext" / "apex" / apex_name
        if donor_apex.exists():
            lines.append(f"[OK] Donor đã có sẵn {apex_name}")
        elif stock_apex.exists():
            lines.append(f"[AUTO-FIX] Donor thiếu {apex_name} -> Sẽ tự động chép từ Stock Flyme & vá VINTF")
        else:
            warnings.append(f"[CẢNH BÁO] Cả Donor và Stock đều thiếu {apex_name}!")
    else:
        lines.append("[OK] Không yêu cầu VNDK APEX bổ sung (ro.vndk.version trống hoặc API >= 35)")

    # Compare VINTF required HALs vs stock vendor/odm manifests
    stock_hals = _collect_vintf_hals(
        [stock_fs / "vendor" / "etc" / "vintf", stock_fs / "odm" / "etc" / "vintf"],
        require_only=False,
    )
    donor_required_hals = _collect_vintf_hals(
        [
            build_dir / "system" / "system" / "etc" / "vintf",
            build_dir / "system_ext" / "etc" / "vintf",
            build_dir / "product" / "etc" / "vintf",
        ],
        require_only=True,
    )
    missing_hals = sorted(donor_required_hals - stock_hals)
    xiaomi_missing = [h for h in missing_hals if "xiaomi" in h.lower() or "miui" in h.lower()]
    if missing_hals:
        lines.append("")
        lines.append(f"[INFO] Số HAL bắt buộc trong Donor VINTF không thấy trong Stock vendor/odm: {len(missing_hals)}")
        if xiaomi_missing:
            lines.append("  HAL đặc thù Xiaomi/MIUI (cần theo dõi nếu bootloop VINTF):")
            for h in xiaomi_missing[:30]:
                lines.append(f"    - {h}")
        other_missing = [h for h in missing_hals if h not in xiaomi_missing]
        if other_missing:
            lines.append("  HAL khác:")
            for h in other_missing[:30]:
                lines.append(f"    - {h}")

    if warnings:
        lines.append("")
        lines.append("=== CẢNH BÁO QUAN TRỌNG ===")
        lines.extend(warnings)

    report_text = "\n".join(lines) + "\n"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_text, encoding="utf-8")
    print(report_text)


def _merge_config_file(src_file: Path, dst_file: Path, src_prefix: str, dst_prefix: str, is_contexts: bool):
    if not src_file.is_file() or not dst_file.is_file():
        return 0
    existing_lines = dst_file.read_text(encoding="utf-8", errors="replace").splitlines()
    existing_keys = set()
    for line in existing_lines:
        parts = line.strip().split()
        if parts:
            existing_keys.add(parts[0])

    added: List[str] = []
    # Match entries beginning with src_prefix (with optional leading slash)
    pattern = re.compile(rf"^(/?){re.escape(src_prefix)}(/.*|\s|$)")
    for raw_line in src_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = pattern.match(line)
        if not m:
            continue
        new_line = pattern.sub(rf"\g<1>{dst_prefix}\g<2>", line, count=1)
        key = new_line.split()[0]
        if key not in existing_keys:
            existing_keys.add(key)
            added.append(new_line)

    if added:
        needs_nl = dst_file.stat().st_size > 0 and not dst_file.read_bytes().endswith(b"\n")
        with open(dst_file, "a", encoding="utf-8", newline="\n") as f:
            if needs_nl:
                f.write("\n")
            for entry in added:
                f.write(entry + "\n")
    return len(added)


def _merge_build_prop(src_prop: Path, dst_prop: Path) -> int:
    if not src_prop.is_file() or not dst_prop.is_file():
        return 0
    dst_lines = dst_prop.read_text(encoding="utf-8", errors="replace").splitlines()
    existing_keys = set()
    for line in dst_lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            existing_keys.add(s.split("=", 1)[0].strip())

    to_append: List[str] = []
    for raw_line in src_prop.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw_line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k = s.split("=", 1)[0].strip()
        if k not in existing_keys:
            existing_keys.add(k)
            to_append.append(s)

    if to_append:
        needs_nl = dst_prop.stat().st_size > 0 and not dst_prop.read_bytes().endswith(b"\n")
        with open(dst_prop, "a", encoding="utf-8", newline="\n") as f:
            if needs_nl:
                f.write("\n")
            f.write("\n# Merged from mi_ext/etc/build.prop\n")
            for entry in to_append:
                f.write(entry + "\n")
    return len(to_append)


def cmd_merge_mi_ext(args):
    build_dir = Path(args.build_dir)
    cfg_dir = build_dir / "config"
    mi_ext_dir = build_dir / "mi_ext"
    if not mi_ext_dir.is_dir():
        print("[merge-mi-ext] Không có thư mục mi_ext, bỏ qua.")
        return

    for target in ("product", "system_ext"):
        c1 = _merge_config_file(
            cfg_dir / "mi_ext_fs_config",
            cfg_dir / f"{target}_fs_config",
            f"mi_ext/{target}",
            target,
            is_contexts=False,
        )
        c2 = _merge_config_file(
            cfg_dir / "mi_ext_file_contexts",
            cfg_dir / f"{target}_file_contexts",
            f"mi_ext/{target}",
            target,
            is_contexts=True,
        )
        print(f"[merge-mi-ext] {target}: +{c1} fs_config, +{c2} file_contexts")

    n_props = _merge_build_prop(
        mi_ext_dir / "etc" / "build.prop",
        build_dir / "product" / "etc" / "build.prop",
    )
    print(f"[merge-mi-ext] product/etc/build.prop: +{n_props} thuộc tính từ mi_ext")


def _get_apk_package_name(apk_path: Path) -> Optional[str]:
    # Try aapt2 first if installed, then aapt (apt package 'aapt')
    for cmd in (["aapt2", "dump", "packagename", str(apk_path)], ["aapt", "dump", "badging", str(apk_path)]):
        if shutil.which(cmd[0]) is None:
            continue
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                continue
            if cmd[0] == "aapt2":
                pkg = res.stdout.strip().splitlines()[0].strip() if res.stdout.strip() else ""
                if pkg:
                    return pkg
            else:
                m = re.search(r"package:\s+name='([^']+)'", res.stdout)
                if m:
                    return m.group(1)
        except Exception:
            continue
    return None


def cmd_remove_updater(args):
    build_dir = Path(args.build_dir)
    target_pkg = "com.android.updater"
    removed: List[Path] = []

    search_roots = [
        build_dir / "system" / "system" / "priv-app",
        build_dir / "system" / "system" / "app",
        build_dir / "system" / "priv-app",
        build_dir / "system" / "app",
        build_dir / "system_ext" / "priv-app",
        build_dir / "system_ext" / "app",
        build_dir / "product" / "priv-app",
        build_dir / "product" / "app",
        build_dir / "product" / "pangu" / "system" / "priv-app",
        build_dir / "product" / "pangu" / "system" / "app",
    ]

    candidate_apks: List[Path] = []
    other_apks: List[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for apk in root.rglob("*.apk"):
            if "updater" in str(apk).lower():
                candidate_apks.append(apk)
            else:
                other_apks.append(apk)

    # Check likely updater APKs first; only scan remaining APKs if not found
    def scan_list(apks: List[Path]) -> bool:
        found_any = False
        for apk in apks:
            if not apk.exists():
                continue
            pkg = _get_apk_package_name(apk)
            if pkg == target_pkg:
                app_dir = apk.parent
                print(f"[remove-updater] Tìm thấy {target_pkg} tại {apk} -> Xóa thư mục {app_dir}")
                shutil.rmtree(app_dir, ignore_errors=True)
                removed.append(app_dir)
                found_any = True
        return found_any

    if not scan_list(candidate_apks):
        scan_list(other_apks)

    if not removed:
        print(f"[remove-updater] Không tìm thấy gói {target_pkg} (có thể đã được gỡ trước đó).")
    else:
        print(f"[remove-updater] Đã gỡ an toàn {len(removed)} thư mục chứa {target_pkg}.")


def _dir_size_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            fp = Path(root) / fn
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total


def cmd_debloat(args):
    """
    Remove HyperOS bloatware defined in a text list (devices/lucky08/debloat.txt).
    Each non-comment line can be either:
      - An app directory name (matched case-insensitively across app/, priv-app/, data-app/)
      - An Android package name containing '.' (matched via aapt across APKs)
    Protected core system apps/packages are hard-blocked to prevent bootloops.
    """
    build_dir = Path(args.build_dir)
    list_file = Path(args.list_file)
    if not list_file.is_file():
        print(f"[debloat] Không tìm thấy file danh sách {list_file}, bỏ qua.")
        return

    dir_targets: Set[str] = set()
    pkg_targets: Set[str] = set()
    for raw in list_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "." in line and "/" not in line:
            pkg_targets.add(line)
        else:
            dir_targets.add(line.strip("/").lower())

    if not dir_targets and not pkg_targets:
        print(f"[debloat] Danh sách {list_file.name} trống, bỏ qua.")
        return

    protected_dirs = {
        "systemui",
        "miuisystemui",
        "settings",
        "miuihome",
        "securitycenter",
        "authmanager",
        "powerkeeper",
        "guardprovider",
        "telephonyprovider",
        "teleservice",
        "telecom",
        "incallui",
        "contacts",
        "mms",
        "mediaprovider",
        "downloadprovider",
        "meizucamera",
        "camera",
        "framework-res",
    }
    protected_pkgs = {
        "android",
        "com.android.systemui",
        "com.android.settings",
        "com.miui.home",
        "com.miui.securitycenter",
        "com.miui.powerkeeper",
        "com.lbe.security.miui",
        "com.android.phone",
        "com.android.server.telecom",
        "com.android.incallui",
        "com.android.mms",
        "com.android.contacts",
        "com.android.providers.media",
        "com.android.providers.media.module",
        "com.android.providers.downloads",
        "com.meizu.media.camera",
    }

    blocked_dirs = dir_targets & protected_dirs
    blocked_pkgs = pkg_targets & protected_pkgs
    if blocked_dirs or blocked_pkgs:
        print(f"[debloat] CẢNH BÁO: Bỏ qua mục hệ thống được bảo vệ: {sorted(blocked_dirs | blocked_pkgs)}")
        dir_targets -= protected_dirs
        pkg_targets -= protected_pkgs

    search_roots = [
        build_dir / "system" / "system" / "priv-app",
        build_dir / "system" / "system" / "app",
        build_dir / "system" / "system" / "data-app",
        build_dir / "system" / "priv-app",
        build_dir / "system" / "app",
        build_dir / "system" / "data-app",
        build_dir / "system_ext" / "priv-app",
        build_dir / "system_ext" / "app",
        build_dir / "system_ext" / "data-app",
        build_dir / "product" / "priv-app",
        build_dir / "product" / "app",
        build_dir / "product" / "data-app",
        build_dir / "product" / "pangu" / "system" / "priv-app",
        build_dir / "product" / "pangu" / "system" / "app",
        build_dir / "product" / "pangu" / "system" / "data-app",
    ]

    removed_entries: List[str] = []
    freed_bytes = 0

    # 1. Xóa theo tên thư mục (nhanh)
    for root in search_roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.name.lower() in dir_targets:
                sz = _dir_size_bytes(child)
                rel = str(child.relative_to(build_dir))
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                freed_bytes += sz
                removed_entries.append(f"{rel} (dir)")
                print(f"   - [debloat] Xóa thư mục: {rel} ({sz / (1024 * 1024):.1f} MB)")

    # 2. Xóa theo tên gói Android (quét chính xác qua aapt)
    if pkg_targets:
        for root in search_roots:
            if not root.is_dir():
                continue
            for apk in sorted(root.rglob("*.apk")):
                if not apk.exists():
                    continue
                pkg = _get_apk_package_name(apk)
                if not pkg or pkg not in pkg_targets or pkg in protected_pkgs:
                    continue
                target_path = apk.parent if apk.parent != root else apk
                if target_path.name.lower() in protected_dirs:
                    print(f"   ! [debloat] Bỏ qua thư mục được bảo vệ: {target_path.relative_to(build_dir)}")
                    continue
                sz = _dir_size_bytes(target_path)
                rel = str(target_path.relative_to(build_dir))
                if target_path.is_dir():
                    shutil.rmtree(target_path, ignore_errors=True)
                else:
                    target_path.unlink(missing_ok=True)
                freed_bytes += sz
                removed_entries.append(f"{rel} ({pkg})")
                print(f"   - [debloat] Xóa gói {pkg}: {rel} ({sz / (1024 * 1024):.1f} MB)")

    freed_mb = freed_bytes / (1024 * 1024)
    print(f"[debloat] Hoàn tất: đã gỡ {len(removed_entries)} mục, giải phóng ~{freed_mb:.1f} MB.")
    report_lines = [
        "",
        f"=== Debloat ({list_file.name}) ===",
        f"Tổng số mục đã gỡ : {len(removed_entries)} (~{freed_mb:.1f} MB)",
    ] + [f"- {item}" for item in removed_entries]
    _append_report(args.report, report_lines)


def cmd_patch_vndk(args):
    vndk_ver = (args.vndk_version or "").strip()
    vendor_api = (args.vendor_api or "").strip()
    if not vndk_ver.isdigit():
        print(f"[patch-vndk] ro.vndk.version='{vndk_ver}' -> Không cần chép VNDK APEX.")
        return
    if vendor_api.isdigit() and int(vendor_api) >= 35:
        print(f"[patch-vndk] Vendor API level {vendor_api} >= 35 -> Bỏ qua VNDK APEX.")
        return

    stock_fs = Path(args.stock_fs)
    build_dir = Path(args.build_dir)
    apex_name = f"com.android.vndk.v{vndk_ver}.apex"
    src_apex = stock_fs / "system_ext" / "apex" / apex_name
    dst_apex_dir = build_dir / "system_ext" / "apex"
    dst_apex = dst_apex_dir / apex_name

    if dst_apex.exists():
        print(f"[patch-vndk] Donor đã có sẵn {apex_name}.")
    elif src_apex.exists():
        dst_apex_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_apex, dst_apex)
        print(f"[patch-vndk] Đã chép {apex_name} từ Stock Flyme vào system_ext/apex/")
    else:
        print(f"[patch-vndk] CẢNH BÁO: Không tìm thấy {src_apex} trong Stock Flyme!")
        return

    # Inject <vendor-ndk><version>XX</version></vendor-ndk> into system_ext/etc/vintf/manifest.xml
    manifest_xml = build_dir / "system_ext" / "etc" / "vintf" / "manifest.xml"
    if manifest_xml.is_file():
        tree = ET.parse(manifest_xml)
        root = tree.getroot()
        already = False
        for vndk_el in root.findall("vendor-ndk"):
            ver_el = vndk_el.find("version")
            if ver_el is not None and (ver_el.text or "").strip() == vndk_ver:
                already = True
                break
        if not already:
            vndk_el = ET.SubElement(root, "vendor-ndk")
            ver_el = ET.SubElement(vndk_el, "version")
            ver_el.text = vndk_ver
            if hasattr(ET, "indent"):
                ET.indent(tree, space="    ")
            tree.write(manifest_xml, encoding="utf-8", xml_declaration=True)
            print(f"[patch-vndk] Đã thêm <vendor-ndk><version>{vndk_ver}</version></vendor-ndk> vào system_ext/etc/vintf/manifest.xml")
        else:
            print(f"[patch-vndk] system_ext/etc/vintf/manifest.xml đã khai báo VNDK {vndk_ver}.")


def _set_or_append_props(prop_file: Path, updates: Dict[str, str]):
    if not prop_file.is_file() or not updates:
        return
    lines = prop_file.read_text(encoding="utf-8", errors="replace").splitlines()
    remaining = dict(updates)
    new_lines: List[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)
    if remaining:
        new_lines.append("")
        new_lines.append("# Added by HyperOSMeizuLucky08 patch_rom.py")
        for k, v in remaining.items():
            new_lines.append(f"{k}={v}")
    prop_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")


def _replace_existing_props_only(prop_file: Path, updates: Dict[str, str]) -> int:
    """Update keys only where they already exist in earlier-loaded prop files (so ro.* props don't conflict)."""
    if not prop_file.is_file() or not updates:
        return 0
    lines = prop_file.read_text(encoding="utf-8", errors="replace").splitlines()
    changed = 0
    new_lines: List[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                changed += 1
                continue
        new_lines.append(line)
    if changed:
        prop_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
    return changed


def cmd_apply_props(args):
    build_dir = Path(args.build_dir)
    product_prop = build_dir / "product" / "etc" / "build.prop"
    if not product_prop.is_file():
        print("[apply-props] Không thấy product/etc/build.prop, bỏ qua.")
        return

    updates: Dict[str, str] = {}
    if args.lcd_density and args.lcd_density.isdigit():
        updates["ro.sf.lcd_density"] = args.lcd_density
    if args.debug_props:
        updates["ro.adb.secure"] = "0"
        updates["ro.debuggable"] = "1"
        updates["persist.sys.usb.config"] = "adb"

    if updates:
        # Đảm bảo không bị giá trị cũ trong system/system_ext chặn quyền ghi ro.*
        earlier_props = [
            build_dir / "system" / "system" / "etc" / "prop.default",
            build_dir / "system" / "system" / "build.prop",
            build_dir / "system" / "build.prop",
            build_dir / "system_ext" / "etc" / "build.prop",
        ]
        for ep in earlier_props:
            n = _replace_existing_props_only(ep, updates)
            if n:
                print(f"[apply-props] Đã cập nhật {n} prop trùng trong {ep.relative_to(build_dir)}")
        _set_or_append_props(product_prop, updates)
        print(f"[apply-props] Đã áp dụng vào product/etc/build.prop: {updates}")
    else:
        print("[apply-props] Không có prop bổ sung cần áp dụng.")

    if args.enable_gmscore:
        sys_prop = build_dir / "system" / "system" / "build.prop"
        if not sys_prop.is_file():
            sys_prop = build_dir / "system" / "build.prop"
        if sys_prop.is_file():
            _set_or_append_props(sys_prop, {"ro.miui.has_gmscore": "1"})
            _replace_existing_props_only(product_prop, {"ro.miui.has_gmscore": "1"})
            _replace_existing_props_only(build_dir / "system_ext" / "etc" / "build.prop", {"ro.miui.has_gmscore": "1"})
            print(f"[apply-props] Đã bật ro.miui.has_gmscore=1 trong {sys_prop.relative_to(build_dir)}")


def _escape_selinux_path(path_str: str) -> str:
    # Escape regex metacharacters for file_contexts exact path rules
    special = r"\.^$*+?()[]{}|"
    out = []
    for ch in path_str:
        if ch in special:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _unescape_selinux_key(pattern: str) -> str:
    return re.sub(r"\\([.^$*+?()\[\]{}|\\])", r"\1", pattern)


def cmd_sync_fs_meta(args):
    """
    Reconcile <part>_fs_config and <part>_file_contexts with the actual directory tree
    under <build_dir>/<part> so every added/modified file has valid Android permissions
    and SELinux context before mkfs.erofs runs.
    """
    build_dir = Path(args.build_dir)
    cfg_dir = build_dir / "config"
    part = args.partition
    part_root = build_dir / part
    fs_cfg_path = cfg_dir / f"{part}_fs_config"
    fc_path = cfg_dir / f"{part}_file_contexts"

    if not part_root.is_dir():
        raise FileNotFoundError(f"Partition dir not found: {part_root}")
    cfg_dir.mkdir(parents=True, exist_ok=True)

    # Parse existing fs_config
    fs_entries: Dict[str, str] = {}
    fs_order: List[str] = []
    if fs_cfg_path.is_file():
        for raw in fs_cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            key = line.split()[0]
            if key not in fs_entries:
                fs_order.append(key)
            fs_entries[key] = line

    # Auto-detect whether extract.erofs prefixed fs_config entries with "<part>/"
    # by testing actual top-level children of part_root against fs_entries.
    top_children = [p.name for p in part_root.iterdir()]
    prefixed_hits = sum(1 for c in top_children if f"{part}/{c}" in fs_entries)
    bare_hits = sum(1 for c in top_children if c in fs_entries)
    if prefixed_hits > bare_hits:
        use_part_prefix = True
    elif bare_hits > prefixed_hits:
        use_part_prefix = False
    else:
        use_part_prefix = part != "system"

    mount_point = f"/{part}" if use_part_prefix else "/"
    (cfg_dir / f"{part}_mount_point").write_text(mount_point + "\n", encoding="utf-8")

    # Parse existing file_contexts
    fc_entries: Dict[str, str] = {}  # escaped_key -> full line
    fc_order: List[str] = []
    fc_plain_to_ctx: Dict[str, str] = {}
    if fc_path.is_file():
        for raw in fc_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            esc_key, ctx = parts[0], parts[1]
            if esc_key not in fc_entries:
                fc_order.append(esc_key)
            fc_entries[esc_key] = line
            fc_plain_to_ctx[_unescape_selinux_key(esc_key)] = ctx

    default_ctx = "u:object_r:system_file:s0"
    if part == "system":
        default_ctx = fc_plain_to_ctx.get("/system", "u:object_r:system_file:s0")
    else:
        default_ctx = fc_plain_to_ctx.get(f"/{part}", "u:object_r:system_file:s0")

    def lookup_parent_ctx(abs_android_path: str) -> str:
        cur = abs_android_path
        while cur and cur != "/":
            if cur in fc_plain_to_ctx:
                return fc_plain_to_ctx[cur]
            cur = os.path.dirname(cur)
        return default_ctx

    # Ensure root entries exist
    if "/" not in fs_entries:
        fs_entries["/"] = "/ 0 0 0755"
        fs_order.insert(0, "/")
    if use_part_prefix and part not in fs_entries:
        fs_entries[part] = f"{part} 0 0 0755"
        fs_order.append(part)
    if "/" not in fc_entries:
        root_ctx = "u:object_r:rootfs:s0" if part == "system" else default_ctx
        fc_entries["/"] = f"/ {root_ctx}"
        fc_order.insert(0, "/")
        fc_plain_to_ctx["/"] = root_ctx

    added_fs = 0
    added_fc = 0

    for cur_dir, dirs, files in os.walk(part_root, followlinks=False):
        cur_path = Path(cur_dir)
        rel_dir = cur_path.relative_to(part_root).as_posix()

        items: List[Tuple[str, Path]] = []
        if rel_dir != ".":
            items.append((rel_dir, cur_path))
        for dname in dirs:
            dp = cur_path / dname
            rel_item = dname if rel_dir == "." else f"{rel_dir}/{dname}"
            if dp.is_symlink():
                items.append((rel_item, dp))
        for fname in files:
            fp = cur_path / fname
            rel_item = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            items.append((rel_item, fp))

        for rel_item, full_p in items:
            if use_part_prefix:
                fs_key = f"{part}/{rel_item}"
                android_abs = f"/{part}/{rel_item}"
            else:
                fs_key = rel_item
                android_abs = f"/{rel_item}"

            if fs_key not in fs_entries:
                st = os.lstat(full_p)
                if stat.S_ISLNK(st.st_mode):
                    entry = f"{fs_key} 0 0 0777"
                elif stat.S_ISDIR(st.st_mode):
                    entry = f"{fs_key} 0 0 0755"
                else:
                    is_bin = "/bin/" in android_abs or "/xbin/" in android_abs
                    if is_bin:
                        entry = f"{fs_key} 0 2000 0755"
                    elif st.st_mode & 0o111:
                        entry = f"{fs_key} 0 0 0755"
                    else:
                        entry = f"{fs_key} 0 0 0644"
                fs_entries[fs_key] = entry
                fs_order.append(fs_key)
                added_fs += 1

            esc_fc_key = _escape_selinux_path(android_abs)
            if esc_fc_key not in fc_entries and android_abs not in fc_plain_to_ctx:
                ctx = lookup_parent_ctx(os.path.dirname(android_abs))
                fc_entries[esc_fc_key] = f"{esc_fc_key} {ctx}"
                fc_order.append(esc_fc_key)
                fc_plain_to_ctx[android_abs] = ctx
                added_fc += 1

    fs_cfg_path.write_text("\n".join(fs_entries[k] for k in fs_order) + "\n", encoding="utf-8", newline="\n")
    fc_path.write_text("\n".join(fc_entries[k] for k in fc_order) + "\n", encoding="utf-8", newline="\n")
    print(
        f"[sync-fs-meta] {part} (mount_point={mount_point}): "
        f"+{added_fs} fs_config, +{added_fc} file_contexts (total: {len(fs_order)}/{len(fc_order)})"
    )


def _append_report(report_path: Optional[str], lines: List[str]):
    if not report_path:
        return
    rp = Path(report_path)
    rp.parent.mkdir(parents=True, exist_ok=True)
    existing = rp.read_text(encoding="utf-8", errors="replace") if rp.is_file() else ""
    sep = "\n" if existing and not existing.endswith("\n") else ""
    rp.write_text(existing + sep + "\n".join(lines) + "\n", encoding="utf-8")


def cmd_patch_vendor_boot(args):
    """
    Unpack vendor_boot.img (or boot.img) via magiskboot, inject androidboot.selinux=permissive
    into header cmdline and bootconfig (if present), then repack cleanly.
    """
    src = Path(args.input).resolve()
    dst = Path(args.output).resolve()
    magiskboot = Path(args.magiskboot).resolve()
    work_dir = Path(args.work_dir).resolve()

    if not src.is_file():
        raise FileNotFoundError(f"Boot image not found: {src}")
    if not magiskboot.is_file():
        raise FileNotFoundError(f"magiskboot not found: {magiskboot}")

    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        # magiskboot unpack -h dumps header (cmdline, pagesize, etc.) + bootconfig/ramdisk/dtb
        res = subprocess.run(
            [str(magiskboot), "unpack", "-h", str(src)],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
        )
        # Note: older magiskboot may return 0 or 3 for vendor_boot; verify header/files instead
        extracted = [p.name for p in work_dir.iterdir()]
        if res.returncode not in (0, 2, 3) or not extracted:
            raise RuntimeError(
                f"magiskboot unpack thất bại (rc={res.returncode}): {res.stdout}\n{res.stderr}"
            )

        changes: List[str] = []
        report_lines = [
            "",
            f"=== Vá {src.name} (SELinux Permissive) ===",
            f"Thành phần giải nén: {', '.join(sorted(extracted))}",
        ]

        # 1. Patch header cmdline
        header_file = work_dir / "header"
        if header_file.is_file():
            hlines = header_file.read_text(encoding="utf-8", errors="replace").splitlines()
            new_hlines: List[str] = []
            found_cmdline = False
            for line in hlines:
                if line.startswith("cmdline="):
                    found_cmdline = True
                    val = line[len("cmdline=") :].strip()
                    # Remove any existing androidboot.selinux=... token
                    tokens = [t for t in val.split() if not t.startswith("androidboot.selinux=")]
                    tokens.append("androidboot.selinux=permissive")
                    new_val = " ".join(tokens)
                    new_hlines.append(f"cmdline={new_val}")
                    changes.append("header:cmdline")
                    report_lines.append(f"header cmdline mới: {new_val}")
                else:
                    new_hlines.append(line)
            if not found_cmdline:
                new_hlines.append("cmdline=androidboot.selinux=permissive")
                changes.append("header:cmdline(new)")
                report_lines.append("header cmdline mới: androidboot.selinux=permissive")
            header_file.write_text("\n".join(new_hlines) + "\n", encoding="utf-8", newline="\n")

        # 2. Patch bootconfig (Android 12+ Boot Header v4 vendor_boot)
        for bc_name in ("bootconfig", "vendor_bootconfig", "extra"):
            bc_file = work_dir / bc_name
            if not bc_file.is_file():
                continue
            raw_bc = bc_file.read_bytes()
            # Ensure it is a printable text bootconfig (not binary extra blob)
            try:
                text_bc = raw_bc.decode("utf-8").rstrip("\x00")
            except UnicodeDecodeError:
                continue
            if bc_name == "extra" and "androidboot." not in text_bc:
                continue

            bc_lines = [
                ln
                for ln in text_bc.splitlines()
                if not re.match(r"^\s*androidboot\.selinux\s*=", ln)
            ]
            # Match quoting style already used in bootconfig (e.g. key = "val" vs key = val)
            uses_quotes = bool(re.search(r'=\s*"[^"]*"', text_bc))
            entry = 'androidboot.selinux = "permissive"' if uses_quotes else "androidboot.selinux = permissive"
            bc_lines.append(entry)
            bc_file.write_text("\n".join(bc_lines) + "\n", encoding="utf-8", newline="\n")
            changes.append(f"{bc_name}")
            report_lines.append(f"{bc_name}: thêm '{entry}'")

        if not changes:
            print(f"[patch-vendor-boot] CẢNH BÁO: Không thấy header/bootconfig trong {src.name}, giữ nguyên file gốc.")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            return

        new_img = work_dir / "new-boot.img"
        res_rep = subprocess.run(
            [str(magiskboot), "repack", str(src), str(new_img)],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
        )
        if res_rep.returncode != 0 or not new_img.is_file() or new_img.stat().st_size == 0:
            raise RuntimeError(
                f"magiskboot repack thất bại (rc={res_rep.returncode}): {res_rep.stdout}\n{res_rep.stderr}"
            )

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(new_img, dst)
        print(
            f"[patch-vendor-boot] Đã vá {src.name} ({', '.join(changes)}) -> "
            f"{dst.name} ({dst.stat().st_size} bytes)"
        )
        _append_report(args.report, report_lines)
    finally:
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)


def _aapt_dump_permissions(apk_path: Path) -> List[str]:
    perms: List[str] = []
    if shutil.which("aapt") is None:
        return perms
    try:
        res = subprocess.run(["aapt", "dump", "permissions", str(apk_path)], capture_output=True, text=True, timeout=20)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                m = re.search(r"uses-permission:\s+name='([^']+)'", line)
                if m and m.group(1) not in perms:
                    perms.append(m.group(1))
    except Exception:
        pass
    return perms


def _aapt_dump_uses_libraries(apk_path: Path) -> List[str]:
    libs: List[str] = []
    if shutil.which("aapt") is None:
        return libs
    try:
        res = subprocess.run(["aapt", "dump", "badging", str(apk_path)], capture_output=True, text=True, timeout=20)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                m = re.search(r"uses-library(?:-not-required)?:'([^']+)'", line)
                if m and m.group(1) not in libs:
                    libs.append(m.group(1))
    except Exception:
        pass
    return libs


def cmd_extract_meizu_camera(args):
    """
    Locate Meizu stock camera (com.meizu.media.camera) & its companion permissions,
    native libs, and <uses-library> jars from extracted Stock Flyme partitions into a staging dir.
    """
    stock_fs = Path(args.stock_fs)
    out_dir = Path(args.out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    app_roots = [
        stock_fs / "product" / "priv-app",
        stock_fs / "product" / "app",
        stock_fs / "system_ext" / "priv-app",
        stock_fs / "system_ext" / "app",
        stock_fs / "system" / "system" / "priv-app",
        stock_fs / "system" / "system" / "app",
        stock_fs / "system" / "priv-app",
        stock_fs / "system" / "app",
    ]

    found_apks: List[Tuple[str, Path]] = []  # (pkg_name, apk_path)
    fallback_candidates: List[Path] = []
    for root in app_roots:
        if not root.is_dir():
            continue
        for apk in root.rglob("*.apk"):
            low = str(apk).lower()
            if "camera" not in low:
                continue
            pkg = _get_apk_package_name(apk) or ""
            if pkg in ("com.meizu.media.camera", "com.meizu.camera", "com.flyme.camera") or (
                ("meizu" in pkg or "flyme" in pkg) and "camera" in pkg
            ):
                found_apks.append((pkg, apk))
            elif any(tok in low for tok in ("meizucamera", "flymecamera", "mzcamera", "/camera/camera.apk")):
                fallback_candidates.append(apk)

    if not found_apks and fallback_candidates:
        for apk in fallback_candidates:
            pkg = _get_apk_package_name(apk) or "com.meizu.media.camera"
            found_apks.append((pkg, apk))

    if not found_apks:
        print("[meizu-camera] Không tìm thấy APK Camera gốc của Meizu trong stock_fs.")
        return

    meta: Dict = {"packages": [], "apps": [], "permissions": [], "libs": [], "frameworks": []}
    seen_dirs: Set[Path] = set()
    all_uses_libs: Set[str] = set()

    for pkg, apk in found_apks:
        app_dir = apk.parent
        if app_dir in seen_dirs:
            continue
        seen_dirs.add(app_dir)
        is_priv = "priv-app" in app_dir.parts
        bucket = "priv-app" if is_priv else "app"
        dst_app_dir = out_dir / bucket / app_dir.name
        dst_app_dir.parent.mkdir(parents=True, exist_ok=True)
        # Copy app folder excluding stale oat/ (odex/vdex compiled for Flyme ART)
        shutil.copytree(
            app_dir,
            dst_app_dir,
            symlinks=True,
            ignore=shutil.ignore_patterns("oat", "*.odex", "*.vdex", "*.art", "*.prof", "*.bprof"),
        )
        meta["packages"].append(pkg)
        meta["apps"].append(f"{bucket}/{app_dir.name} ({pkg})")
        print(f"[meizu-camera] Trích xuất {pkg} từ {app_dir.relative_to(stock_fs)} -> {bucket}/{app_dir.name}")

        # Generate privapp-permissions whitelist XML from APK manifest permissions
        if is_priv:
            req_perms = _aapt_dump_permissions(apk)
            if req_perms:
                perm_dir = out_dir / "etc" / "permissions"
                perm_dir.mkdir(parents=True, exist_ok=True)
                xml_out = perm_dir / f"privapp-permissions-{pkg}.xml"
                root_el = ET.Element("permissions")
                pa_el = ET.SubElement(root_el, "privapp-permissions", {"package": pkg})
                for pm in req_perms:
                    ET.SubElement(pa_el, "permission", {"name": pm})
                tree = ET.ElementTree(root_el)
                if hasattr(ET, "indent"):
                    ET.indent(tree, space="    ")
                tree.write(xml_out, encoding="utf-8", xml_declaration=True)
                meta["permissions"].append(xml_out.name)

        all_uses_libs.update(_aapt_dump_uses_libraries(apk))

    # Copy stock permission/sysconfig XMLs referencing Meizu camera or its <uses-library> jars
    aosp_std_libs = {
        "org.apache.http.legacy",
        "android.test.base",
        "android.test.mock",
        "android.test.runner",
        "androidx.window.extensions",
        "androidx.window.sidecar",
        "com.google.android.maps",
    }
    custom_uses_libs = {lib for lib in all_uses_libs if lib not in aosp_std_libs}

    etc_roots = [
        stock_fs / "product" / "etc",
        stock_fs / "system_ext" / "etc",
        stock_fs / "system" / "system" / "etc",
        stock_fs / "system" / "etc",
    ]
    fw_jars_to_copy: Dict[str, Path] = {}

    for etc_root in etc_roots:
        perm_src = etc_root / "permissions"
        if not perm_src.is_dir():
            continue
        for xml_f in perm_src.glob("*.xml"):
            txt = xml_f.read_text(encoding="utf-8", errors="replace")
            matched_pkg = any(pkg in txt for pkg in meta["packages"])
            matched_lib = any(lib in txt for lib in custom_uses_libs)
            if not matched_pkg and not matched_lib:
                continue
            dst_perm = out_dir / "etc" / "permissions" / xml_f.name
            dst_perm.parent.mkdir(parents=True, exist_ok=True)
            if matched_lib:
                # Parse <library name="..." file="..."/> and stage referenced JARs
                try:
                    t = ET.parse(xml_f)
                    r = t.getroot()
                    modified_xml = False
                    for lib_el in r.findall(".//library"):
                        lname = lib_el.attrib.get("name", "")
                        lfile = lib_el.attrib.get("file", "")
                        if lname in custom_uses_libs and lfile:
                            jar_name = os.path.basename(lfile)
                            # Find the jar in stock_fs
                            for part_root in (
                                stock_fs / "product" / "framework",
                                stock_fs / "system_ext" / "framework",
                                stock_fs / "system" / "system" / "framework",
                                stock_fs / "system" / "framework",
                            ):
                                cand = part_root / jar_name
                                if cand.is_file():
                                    fw_jars_to_copy[jar_name] = cand
                                    lib_el.attrib["file"] = f"/product/framework/{jar_name}"
                                    modified_xml = True
                                    break
                    if modified_xml:
                        t.write(dst_perm, encoding="utf-8", xml_declaration=True)
                    elif not dst_perm.exists():
                        shutil.copy2(xml_f, dst_perm)
                except Exception:
                    if not dst_perm.exists():
                        shutil.copy2(xml_f, dst_perm)
            elif not dst_perm.exists():
                shutil.copy2(xml_f, dst_perm)
            if xml_f.name not in meta["permissions"]:
                meta["permissions"].append(xml_f.name)

    for jar_name, jar_src in fw_jars_to_copy.items():
        dst_fw = out_dir / "framework" / jar_name
        dst_fw.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(jar_src, dst_fw)
        meta["frameworks"].append(jar_name)
        print(f"[meizu-camera] Trích xuất framework library cần thiết: {jar_name}")

    # Copy Meizu/ArcSoft/Morpho camera native libs from stock lib64 (never core AOSP libs)
    lib_pattern = re.compile(r"^(lib)?(meizu|flyme|mzcam|mz_cam|arcsoft|morpho|almalence|anc_|polarr).*\.so$", re.IGNORECASE)
    lib_roots = [
        stock_fs / "product" / "lib64",
        stock_fs / "system_ext" / "lib64",
        stock_fs / "system" / "system" / "lib64",
        stock_fs / "system" / "lib64",
    ]
    dst_lib64 = out_dir / "lib64"
    for lroot in lib_roots:
        if not lroot.is_dir():
            continue
        for so_f in lroot.glob("*.so"):
            if not lib_pattern.match(so_f.name):
                continue
            dst_so = dst_lib64 / so_f.name
            if dst_so.exists():
                continue
            dst_lib64.mkdir(parents=True, exist_ok=True)
            shutil.copy2(so_f, dst_so)
            meta["libs"].append(so_f.name)

    (out_dir / "camera_meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"[meizu-camera] Trích xuất xong: {len(meta['apps'])} app, "
        f"{len(meta['permissions'])} permission xml, {len(meta['frameworks'])} framework jar, {len(meta['libs'])} native lib64."
    )


def cmd_install_meizu_camera(args):
    """
    Install staged Meizu stock camera into HyperOS build/product and remove incompatible MiuiCamera.
    """
    stage_dir = Path(args.stage_dir)
    build_dir = Path(args.build_dir)
    meta_file = stage_dir / "camera_meta.json"
    if not meta_file.is_file():
        print("[meizu-camera] Không có camera_meta.json (chưa trích xuất được Camera Meizu), giữ nguyên Camera mặc định.")
        return

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    if not meta.get("apps"):
        print("[meizu-camera] Không có APK Meizu Camera để cài, giữ nguyên Camera mặc định.")
        return

    # 1. Remove incompatible Xiaomi MiuiCamera (com.android.camera) so Meizu Camera is the stock camera
    removed_xiaomi: List[str] = []
    search_roots = [
        build_dir / "product" / "priv-app",
        build_dir / "product" / "app",
        build_dir / "system_ext" / "priv-app",
        build_dir / "system_ext" / "app",
        build_dir / "system" / "system" / "priv-app",
        build_dir / "system" / "system" / "app",
    ]
    for root in search_roots:
        if not root.is_dir():
            continue
        for apk in root.rglob("*.apk"):
            if "camera" not in str(apk).lower():
                continue
            pkg = _get_apk_package_name(apk)
            if pkg == "com.android.camera":
                app_dir = apk.parent
                print(f"[meizu-camera] Gỡ MiuiCamera ({pkg}) tại {app_dir.relative_to(build_dir)}")
                shutil.rmtree(app_dir, ignore_errors=True)
                removed_xiaomi.append(str(app_dir.relative_to(build_dir)))

    # 2. Copy Meizu Camera apps, permissions, framework jars, and non-conflicting lib64 into build/product/
    product_dir = build_dir / "product"
    for sub in ("priv-app", "app", "etc/permissions", "framework"):
        src_sub = stage_dir / sub
        if not src_sub.is_dir():
            continue
        dst_sub = product_dir / sub
        dst_sub.mkdir(parents=True, exist_ok=True)
        for item in src_sub.iterdir():
            dst_item = dst_sub / item.name
            if item.is_dir():
                if dst_item.exists():
                    shutil.rmtree(dst_item)
                shutil.copytree(item, dst_item, symlinks=True)
            else:
                shutil.copy2(item, dst_item)

    # Copy native libs ONLY if not already present in HyperOS product/system_ext/system lib64
    src_lib64 = stage_dir / "lib64"
    copied_libs: List[str] = []
    if src_lib64.is_dir():
        dst_lib64 = product_dir / "lib64"
        dst_lib64.mkdir(parents=True, exist_ok=True)
        existing_libs = set()
        for existing_root in (
            product_dir / "lib64",
            build_dir / "system_ext" / "lib64",
            build_dir / "system" / "system" / "lib64",
        ):
            if existing_root.is_dir():
                existing_libs.update(p.name for p in existing_root.glob("*.so"))
        for so_f in src_lib64.glob("*.so"):
            if so_f.name not in existing_libs:
                shutil.copy2(so_f, dst_lib64 / so_f.name)
                copied_libs.append(so_f.name)

    report_lines = [
        "",
        "=== Bê Camera gốc Meizu (Stock Flyme Camera) ===",
        f"Apps đã cài vào /product : {', '.join(meta.get('apps', []))}",
        f"MiuiCamera đã gỡ        : {', '.join(removed_xiaomi) if removed_xiaomi else 'không tìm thấy'}",
        f"Permission XML          : {', '.join(meta.get('permissions', [])) or 'none'}",
        f"Framework JAR bổ sung   : {', '.join(meta.get('frameworks', [])) or 'none'}",
        f"Native lib64 bổ sung    : {len(copied_libs)} tệp",
    ]
    print("\n".join(report_lines))
    _append_report(args.report, report_lines)


def main():
    parser = argparse.ArgumentParser(description="HyperOS Meizu Lucky 08 ROM patching helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("detect-version")
    p_ver.add_argument("--build-dir", required=True)
    p_ver.add_argument("--port-info", default="")
    p_ver.add_argument("--port-url", default="")
    p_ver.add_argument("--out-env", required=True)
    p_ver.set_defaults(func=cmd_detect_version)

    p_cmp = sub.add_parser("compat-check")
    p_cmp.add_argument("--stock-fs", required=True)
    p_cmp.add_argument("--build-dir", required=True)
    p_cmp.add_argument("--kernel-version", default="unknown")
    p_cmp.add_argument("--erofs-comp", default="lz4hc,9")
    p_cmp.add_argument("--out-report", required=True)
    p_cmp.set_defaults(func=cmd_compat_check)

    p_mi = sub.add_parser("merge-mi-ext")
    p_mi.add_argument("--build-dir", required=True)
    p_mi.set_defaults(func=cmd_merge_mi_ext)

    p_upd = sub.add_parser("remove-updater")
    p_upd.add_argument("--build-dir", required=True)
    p_upd.set_defaults(func=cmd_remove_updater)

    p_deb = sub.add_parser("debloat")
    p_deb.add_argument("--build-dir", required=True)
    p_deb.add_argument("--list-file", required=True)
    p_deb.add_argument("--report", default="")
    p_deb.set_defaults(func=cmd_debloat)

    p_vndk = sub.add_parser("patch-vndk")
    p_vndk.add_argument("--stock-fs", required=True)
    p_vndk.add_argument("--build-dir", required=True)
    p_vndk.add_argument("--vndk-version", default="")
    p_vndk.add_argument("--vendor-api", default="")
    p_vndk.set_defaults(func=cmd_patch_vndk)

    p_prop = sub.add_parser("apply-props")
    p_prop.add_argument("--build-dir", required=True)
    p_prop.add_argument("--lcd-density", default="")
    p_prop.add_argument("--debug-props", action="store_true")
    p_prop.add_argument("--enable-gmscore", action="store_true")
    p_prop.set_defaults(func=cmd_apply_props)

    p_sync = sub.add_parser("sync-fs-meta")
    p_sync.add_argument("--build-dir", required=True)
    p_sync.add_argument("--partition", required=True)
    p_sync.set_defaults(func=cmd_sync_fs_meta)

    p_vb = sub.add_parser("patch-vendor-boot")
    p_vb.add_argument("--input", required=True)
    p_vb.add_argument("--output", required=True)
    p_vb.add_argument("--magiskboot", required=True)
    p_vb.add_argument("--work-dir", required=True)
    p_vb.add_argument("--report", default="")
    p_vb.set_defaults(func=cmd_patch_vendor_boot)

    p_ecam = sub.add_parser("extract-meizu-camera")
    p_ecam.add_argument("--stock-fs", required=True)
    p_ecam.add_argument("--out-dir", required=True)
    p_ecam.set_defaults(func=cmd_extract_meizu_camera)

    p_icam = sub.add_parser("install-meizu-camera")
    p_icam.add_argument("--stage-dir", required=True)
    p_icam.add_argument("--build-dir", required=True)
    p_icam.add_argument("--report", default="")
    p_icam.set_defaults(func=cmd_install_meizu_camera)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
