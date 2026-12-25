#!/usr/bin/env python3
"""
HyperOS 3 (garnet) -> Meizu Lucky 08 Framework & Device Features compatibility patcher.

Uses apktool.jar (v2.11+/v2.12+ with Android 15/16 smali support) to safely apply targeted
compatibility patches without corrupting original JAR manifests or compression:
1. miui-services.jar: Bypass SecurityManagerService.checkSystemSelfProtection(Z)V (anti-bootloop / 去卡米)
2. framework.jar:     Force android.os.Build.isBuildConsistent()Z -> true (prevent vendor/system mismatch)
3. framework.jar / services.jar:
                      Force ApkSignatureVerifier.getMinimumSignatureSchemeVersionForTargetSdk(I)I -> 1
                      (ensure copied stock hardware overlays & system APKs are not rejected)
4. Clean pre-compiled oat/ (.odex/.vdex/.art/.prof) ONLY for JARs that were actually modified
5. Patch product/etc/device_features/<device>.xml for Meizu Lucky 08 (144/120/90/60 Hz, disable IR)
"""

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def _read_props(prop_path: Path) -> Dict[str, str]:
    props: Dict[str, str] = {}
    if not prop_path.is_file():
        return props
    for line in prop_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def _has_dex_entries(jar_path: Path) -> bool:
    if not jar_path.is_file() or not zipfile.is_zipfile(jar_path):
        return False
    with zipfile.ZipFile(jar_path, "r") as zf:
        return any(name.endswith(".dex") for name in zf.namelist())


def _find_smali_files(decompiled_dir: Path, rel_suffix: str) -> List[Path]:
    """Locate smali class across smali/, smali_classes2/, smali_classes3/, ..."""
    matches: List[Path] = []
    for smali_root in sorted(decompiled_dir.glob("smali*")):
        if not smali_root.is_dir():
            continue
        candidate = smali_root / rel_suffix
        if candidate.is_file():
            matches.append(candidate)
    return matches


def _replace_smali_method_body(smali_path: Path, method_signature_regex: str, new_body: str) -> bool:
    """
    Replace the body of a smali method matching `method_signature_regex` (the full `.method ...` line).
    Returns True if a replacement was made.
    """
    content = smali_path.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(
        rf"(^[ \t]*\.method[^\n]*{method_signature_regex}[ \t]*\n)(.*?)(^[ \t]*\.end method[ \t]*$)",
        re.MULTILINE | re.DOTALL,
    )

    changed = False

    def repl(match: re.Match) -> str:
        nonlocal changed
        header = match.group(1)
        old_body = match.group(2)
        footer = match.group(3)
        # Preserve original .registers or .locals directive if needed, else use new_body directly
        if "{KEEP_REGS}" in new_body:
            reg_m = re.search(r"^[ \t]*\.(?:registers|locals)[ \t]+\d+[ \t]*$", old_body, re.MULTILINE)
            reg_line = reg_m.group(0) if reg_m else "    .locals 2"
            body = new_body.replace("{KEEP_REGS}", reg_line)
        else:
            body = new_body
        changed = True
        return f"{header}{body}\n{footer}"

    new_content = pattern.sub(repl, content, count=1)
    if changed and new_content != content:
        smali_path.write_text(new_content, encoding="utf-8", newline="\n")
        return True
    return False


def _inject_dex_into_original_jar(orig_jar: Path, rebuilt_jar: Path):
    """
    Inject newly compiled classes*.dex from rebuilt_jar back into orig_jar while preserving
    original non-dex entries and original dex compression type (typically ZIP_STORED for ART mmap).
    """
    orig_dex_compress: Dict[str, int] = {}
    with zipfile.ZipFile(orig_jar, "r") as z_orig:
        for info in z_orig.infolist():
            if info.filename.endswith(".dex"):
                orig_dex_compress[info.filename] = info.compress_type

    default_dex_compress = orig_dex_compress.get("classes.dex", zipfile.ZIP_STORED)

    new_dex_data: Dict[str, bytes] = {}
    with zipfile.ZipFile(rebuilt_jar, "r") as z_new:
        for name in z_new.namelist():
            if name.endswith(".dex"):
                new_dex_data[name] = z_new.read(name)

    if not new_dex_data:
        raise RuntimeError(f"Rebuilt JAR {rebuilt_jar} contains no .dex files!")

    tmp_jar = orig_jar.with_suffix(".jar.tmp")
    with zipfile.ZipFile(orig_jar, "r") as z_orig, zipfile.ZipFile(tmp_jar, "w", allowZip64=True) as z_out:
        # Copy all non-dex entries untouched
        for info in z_orig.infolist():
            if info.filename.endswith(".dex"):
                continue
            data = z_orig.read(info.filename)
            zi = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
            zi.compress_type = info.compress_type
            zi.external_attr = info.external_attr
            z_out.writestr(zi, data)

        def _dex_sort_key(name: str) -> Tuple[int, str]:
            if name == "classes.dex":
                return (1, name)
            m = re.search(r"classes(\d+)\.dex$", name)
            return (int(m.group(1)) if m else 9999, name)

        # Write updated classes*.dex in natural order (4-byte aligned when ZIP_STORED for ART mmap)
        for dex_name in sorted(new_dex_data.keys(), key=_dex_sort_key):
            zi = zipfile.ZipInfo(filename=dex_name, date_time=(2009, 1, 1, 0, 0, 0))
            comp = orig_dex_compress.get(dex_name, default_dex_compress)
            zi.compress_type = comp
            if comp == zipfile.ZIP_STORED:
                cur_pos = z_out.fp.tell()  # type: ignore[union-attr]
                base_end = cur_pos + 30 + len(dex_name.encode("utf-8"))
                rem = base_end % 4
                if rem != 0:
                    pad = (4 - rem) + 4  # >= 4 bytes for valid ZIP extra header (0xFFFF)
                    zi.extra = struct.pack("<HH", 0xFFFF, pad - 4) + (b"\x00" * (pad - 4))
            z_out.writestr(zi, new_dex_data[dex_name])

    shutil.move(str(tmp_jar), str(orig_jar))


def _clean_oat_for_jar(jar_path: Path) -> List[str]:
    """Remove pre-compiled odex/vdex/art/prof artifacts associated with a patched framework JAR."""
    removed: List[str] = []
    fw_dir = jar_path.parent
    stem = jar_path.stem

    candidates = [
        fw_dir / f"{jar_path.name}.prof",
        fw_dir / f"{jar_path.name}.bprof",
    ]
    for arch in ("arm64", "arm"):
        for base_dir in (fw_dir / "oat" / arch, fw_dir / arch):
            if not base_dir.is_dir():
                continue
            for ext in ("odex", "vdex", "art", "art.rel"):
                candidates.append(base_dir / f"{stem}.{ext}")
                candidates.append(base_dir / f"boot-{stem}.{ext}")

    for p in candidates:
        if p.exists():
            p.unlink()
            removed.append(str(p.relative_to(fw_dir)))
    return removed


def patch_jar(
    jar_path: Path,
    apktool_jar: Path,
    patch_specs: List[Tuple[str, str, str, str]],
    work_root: Path,
) -> List[str]:
    """
    Decompile jar_path via apktool, apply matching smali patch_specs:
      [(patch_label, rel_smali_path, method_sig_regex, new_body), ...]
    Recompile and inject classes*.dex ONLY if at least one patch matched.
    """
    applied: List[str] = []
    if not _has_dex_entries(jar_path):
        print(f"[patch-framework] Bỏ qua {jar_path.name} (không tồn tại hoặc không có classes*.dex bên trong).")
        return applied

    jar_work = work_root / jar_path.stem
    decomp_dir = jar_work / "decomp"
    rebuilt_jar = jar_work / f"{jar_path.stem}_rebuilt.jar"
    if jar_work.exists():
        shutil.rmtree(jar_work)
    jar_work.mkdir(parents=True, exist_ok=True)

    print(f"[patch-framework] Giải mã {jar_path.name} bằng apktool...")
    res_d = subprocess.run(
        ["java", "-Xmx2g", "-jar", str(apktool_jar), "d", "-r", "-f", str(jar_path), "-o", str(decomp_dir)],
        capture_output=True,
        text=True,
    )
    if res_d.returncode != 0 or not decomp_dir.is_dir():
        print(f"[patch-framework] CẢNH BÁO: apktool d thất bại cho {jar_path.name} (giữ nguyên file gốc):")
        print((res_d.stderr or res_d.stdout)[-800:])
        return applied

    for label, rel_smali, sig_regex, new_body in patch_specs:
        targets = _find_smali_files(decomp_dir, rel_smali)
        patched_this = False
        for smali_file in targets:
            if _replace_smali_method_body(smali_file, sig_regex, new_body):
                print(f"   + [{jar_path.name}] Đã vá {label} ({smali_file.relative_to(decomp_dir)})")
                applied.append(f"{jar_path.name}: {label}")
                patched_this = True
                break
        if not patched_this:
            print(f"   - [{jar_path.name}] Không tìm thấy/không cần vá {label}")

    if not applied:
        shutil.rmtree(jar_work, ignore_errors=True)
        return applied

    print(f"[patch-framework] Biên dịch lại {jar_path.name}...")
    res_b = subprocess.run(
        ["java", "-Xmx2g", "-jar", str(apktool_jar), "b", str(decomp_dir), "-o", str(rebuilt_jar)],
        capture_output=True,
        text=True,
    )
    if res_b.returncode != 0 or not rebuilt_jar.is_file():
        print(f"[patch-framework] CẢNH BÁO: apktool b thất bại cho {jar_path.name} (giữ nguyên file gốc):")
        print((res_b.stderr or res_b.stdout)[-800:])
        shutil.rmtree(jar_work, ignore_errors=True)
        return []

    _inject_dex_into_original_jar(jar_path, rebuilt_jar)
    oat_removed = _clean_oat_for_jar(jar_path)
    if oat_removed:
        print(f"   + [{jar_path.name}] Đã xóa OAT cache cũ: {', '.join(oat_removed)}")
    shutil.rmtree(jar_work, ignore_errors=True)
    return applied


def patch_device_features(build_dir: Path) -> List[str]:
    """
    Configure product/etc/device_features/<device>.xml for Meizu Lucky 08:
    - Refresh rate list: 144, 120, 90, 60 Hz (Lucky 08 6.78" 1264x2780 144Hz panel)
    - Disable IR blaster flag (support_ir = false)
    - Ensure XML matches active ro.product.product.device / ro.product.device
    """
    notes: List[str] = []
    df_dir = build_dir / "product" / "etc" / "device_features"
    if not df_dir.is_dir():
        print("[device-features] Không tìm thấy product/etc/device_features/, bỏ qua.")
        return notes

    xml_files = sorted(df_dir.glob("*.xml"))
    if not xml_files:
        print("[device-features] Thư mục device_features trống, bỏ qua.")
        return notes

    prod_props = _read_props(build_dir / "product" / "etc" / "build.prop")
    sys_props = _read_props(build_dir / "system" / "system" / "build.prop")
    active_device = (
        prod_props.get("ro.product.product.device")
        or prod_props.get("ro.product.device")
        or sys_props.get("ro.product.system.device")
        or sys_props.get("ro.product.device")
        or ""
    ).strip()

    # Select donor XML matching active_device if available, else first XML
    src_xml = xml_files[0]
    if active_device and (df_dir / f"{active_device}.xml").is_file():
        src_xml = df_dir / f"{active_device}.xml"

    try:
        tree = ET.parse(src_xml)
        root = tree.getroot()
    except Exception as e:
        print(f"[device-features] CẢNH BÁO: Không parse được {src_xml.name}: {e}")
        return notes

    changed = False

    # 1. Update fpsList -> 144, 120, 90, 60
    fps_list_el = None
    for arr in root.findall("integer-array"):
        if arr.attrib.get("name") == "fpsList":
            fps_list_el = arr
            break
    if fps_list_el is None:
        fps_list_el = ET.SubElement(root, "integer-array", {"name": "fpsList"})
    fps_list_el.clear()
    fps_list_el.attrib["name"] = "fpsList"
    for hz in ("144", "120", "90", "60"):
        it = ET.SubElement(fps_list_el, "item")
        it.text = hz
    changed = True
    notes.append(f"device_features ({src_xml.name}): đặt fpsList = [144, 120, 90, 60]")

    # 2. Update defaultFps (120) if present & disable support_ir (Lucky 08 không có hồng ngoại)
    for int_el in root.findall("integer"):
        if int_el.attrib.get("name") == "defaultFps":
            int_el.text = "120"
            changed = True

    ir_found = False
    for bool_el in root.findall("bool"):
        if bool_el.attrib.get("name") == "support_ir":
            bool_el.text = "false"
            ir_found = True
            changed = True
    if not ir_found:
        b = ET.SubElement(root, "bool", {"name": "support_ir"})
        b.text = "false"
        changed = True
    notes.append(f"device_features ({src_xml.name}): đặt support_ir = false")

    if changed:
        if hasattr(ET, "indent"):
            ET.indent(tree, space="    ")
        tree.write(src_xml, encoding="utf-8", xml_declaration=True)
        # Ensure active_device.xml also exists if active_device differs from src_xml stem
        if active_device and src_xml.stem != active_device:
            dst_xml = df_dir / f"{active_device}.xml"
            shutil.copy2(src_xml, dst_xml)
            notes.append(f"device_features: tạo thêm {dst_xml.name} cho ro.product.device={active_device}")

    for n in notes:
        print(f"[device-features] {n}")
    return notes


def _append_report(report_path: str, lines: List[str]):
    if not report_path or not lines:
        return
    rp = Path(report_path)
    rp.parent.mkdir(parents=True, exist_ok=True)
    existing = rp.read_text(encoding="utf-8", errors="replace") if rp.is_file() else ""
    sep = "\n" if existing and not existing.endswith("\n") else ""
    rp.write_text(existing + sep + "\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Patch HyperOS framework JARs & device_features for Lucky 08")
    parser.add_argument("--build-dir", required=True)
    parser.add_argument("--apktool", required=True)
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    build_dir = Path(args.build_dir).resolve()
    apktool_jar = Path(args.apktool).resolve()

    if not apktool_jar.is_file():
        print(f"[patch-framework] CẢNH BÁO: Không thấy {apktool_jar}, bỏ qua bước vá framework.")
        sys.exit(0)

    work_root = Path(tempfile.mkdtemp(prefix="fw_patch_"))
    all_notes: List[str] = []

    try:
        # 1. miui-services.jar: Bypass checkSystemSelfProtection (chống bootloop khi gỡ Updater/sửa ROM)
        miui_services_candidates = [
            build_dir / "system_ext" / "framework" / "miui-services.jar",
            build_dir / "system" / "system" / "framework" / "miui-services.jar",
            build_dir / "system" / "framework" / "miui-services.jar",
        ]
        miui_services_specs = [
            (
                "SecurityManagerService.checkSystemSelfProtection(Z)V -> return-void (anti-bootloop)",
                "com/miui/server/SecurityManagerService.smali",
                r"checkSystemSelfProtection\(Z\)V",
                "{KEEP_REGS}\n\n    return-void",
            ),
        ]
        for jar in miui_services_candidates:
            if jar.is_file():
                all_notes.extend(patch_jar(jar, apktool_jar, miui_services_specs, work_root))
                break

        # 2. framework.jar: isBuildConsistent() -> true & getMinimumSignatureSchemeVersionForTargetSdk -> 1
        framework_candidates = [
            build_dir / "system" / "system" / "framework" / "framework.jar",
            build_dir / "system" / "framework" / "framework.jar",
        ]
        framework_specs = [
            (
                "Build.isBuildConsistent()Z -> true",
                "android/os/Build.smali",
                r"isBuildConsistent\(\)Z",
                "    .locals 1\n\n    const/4 v0, 0x1\n\n    return v0",
            ),
            (
                "ApkSignatureVerifier.getMinimumSignatureSchemeVersionForTargetSdk(I)I -> 1",
                "android/util/apk/ApkSignatureVerifier.smali",
                r"getMinimumSignatureSchemeVersionForTargetSdk\(I\)I",
                "    .locals 1\n\n    const/4 v0, 0x1\n\n    return v0",
            ),
        ]
        for jar in framework_candidates:
            if jar.is_file():
                all_notes.extend(patch_jar(jar, apktool_jar, framework_specs, work_root))
                break

        # 3. services.jar: chỉ giải mã nếu ApkSignatureVerifier chưa tìm thấy trong framework.jar
        if not any("ApkSignatureVerifier" in n for n in all_notes):
            services_candidates = [
                build_dir / "system" / "system" / "framework" / "services.jar",
                build_dir / "system" / "framework" / "services.jar",
            ]
            services_specs = [
                (
                    "ApkSignatureVerifier.getMinimumSignatureSchemeVersionForTargetSdk(I)I -> 1",
                    "android/util/apk/ApkSignatureVerifier.smali",
                    r"getMinimumSignatureSchemeVersionForTargetSdk\(I\)I",
                    "    .locals 1\n\n    const/4 v0, 0x1\n\n    return v0",
                ),
            ]
            for jar in services_candidates:
                if jar.is_file():
                    all_notes.extend(patch_jar(jar, apktool_jar, services_specs, work_root))
                    break

        # 4. product/etc/device_features/<device>.xml (Lucky 08: 144Hz & disable IR)
        all_notes.extend(patch_device_features(build_dir))

        if all_notes:
            _append_report(args.report, ["", "=== Các bản vá Framework & Device Features ==="] + [f"- {n}" for n in all_notes])
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    main()
