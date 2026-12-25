#!/usr/bin/env python3
"""
HyperOS 3 (garnet) -> Meizu Lucky 08 Framework, CorePatch, Notification Fix & Gboard Patcher.

Integrates BrickOS Android 15/16 patches cleanly with dependency guards:
1. miui-framework.jar (via apktool.jar):
   - Inject Lmiui/os/xBuild; (IS_INTERNATIONAL_BUILD = true)
   - Gboard integration (com.baidu.input_mi -> com.google.android.inputmethod.latin)
   - CN Notification Fix (IS_INTERNATIONAL_BUILD -> xBuild) across 8 framework classes
2. framework.jar (via apktool.jar):
   - Force android.os.Build.isBuildConsistent()Z -> true (prevent Meizu vendor / Xiaomi system mismatch)
   - Full BrickOS CorePatch signature verification bypass (PackageParser, SigningDetails,
     ApkSignatureSchemeV2/V3Verifier, ApkSignatureVerifier, ApkSigningBlockUtils,
     StrictJarVerifier, StrictJarFile, ParsingPackageUtils)
3. miui-services.jar (via apktool.jar):
   - Anti-bootloop: SecurityManagerService.checkSystemSelfProtection(Z)V -> return-void
   - Floating Windows x6: MiuiFreeFormStackDisplayStrategy.getMaxMiuiFreeFormStackCount -> 6
   - ContentExtension fix: ProcessPolicy.updateContentCatcherWhitelist()V
   - Strip DrmBroadcast in ActivityManagerServiceImpl
   - Gboard integration & CN Notification Fix (guarded by xBuild presence) across 41 classes
4. APKs (via APKEditor.jar raw DEX mode, guarded by CorePatch & xBuild):
   - MIUIFrequentPhrase.apk: Enhanced Keyboard for Gboard (InputMethodBottomManager)
   - PowerKeeper.apk: CN Notification Fix across 44 classes (stops aggressive FCM killing)
   - MiuiSystemUI.apk: CN Notification Fix across 10 classes (Global-style notification handling)
5. Clean pre-compiled oat/ (.odex/.vdex/.art/.prof) ONLY for JARs/APKs actually modified
6. Patch product/etc/device_features/<device>.xml for Meizu Lucky 08 (144/120/90/60 Hz, disable IR)
"""

import argparse
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

XBUILD_SMALI = """.class public Lmiui/os/xBuild;
.super Ljava/lang/Object;
.source "xBuild.java"


# static fields
.field public static final IS_INTERNATIONAL_BUILD:Z


# direct methods
.method static constructor <clinit>()V
    .registers 3

    const/4 v0, 0x1

    sput-boolean v0, Lmiui/os/xBuild;->IS_INTERNATIONAL_BUILD:Z

    return-void
.end method
"""

SGET_INTL_BUILD_RE = re.compile(
    r"(sget-boolean[ \t]+)([vp]\d+),[ \t]+Lmiui/os/Build;->IS_INTERNATIONAL_BUILD:Z"
)

MIUI_FRAMEWORK_CN_CLASSES = [
    "android/app/AppOpsManagerInjector.smali",
    "android/inputmethodservice/InputMethodServiceInjector.smali",
    "android/view/inputmethod/InputMethodManagerStubImpl.smali",
    "com/android/internal/os/AnrEnhanceImpl.smali",
    "com/miui/mishare/app/NearbyUtils.smali",
    "miui/hardware/input/shortcut/ShortcutFunctionManager.smali",
    "miui/util/font/SymlinkUtils.smali",
    "miui/util/font/MultiLangHelper.smali",
]

MIUI_FRAMEWORK_GBOARD_CLASSES = [
    "android/inputmethodservice/InputMethodServiceInjector.smali",
    "android/view/inputmethod/InputMethodManagerStubImpl.smali",
    "com/android/internal/os/AnrEnhanceImpl.smali",
    "miui/util/HapticFeedbackUtil.smali",
]

MIUI_SERVICES_CN_CLASSES = [
    "com/android/server/am/ActivityManagerServiceImpl.smali",
    "com/android/server/am/BroadcastQueueModernStubImpl.smali",
    "com/android/server/am/MiProcessTracker.smali",
    "com/android/server/am/MutableActivityManagerShellCommandStubImpl.smali",
    "com/android/server/am/PreStartFeedbackImpl.smali",
    "com/android/server/am/ProcessManagerService.smali",
    "com/android/server/am/ProcessPolicy.smali",
    "com/android/server/am/ProcessSceneCleaner.smali",
    "com/android/server/audio/AudioServiceStubImpl.smali",
    "com/android/server/clipboard/ClipboardChecker.smali",
    "com/android/server/clipboard/ClipboardServiceStubImpl.smali",
    "com/android/server/devicepolicy/DevicePolicyManagerServiceStubImpl.smali",
    "com/android/server/input/InputManagerServiceStubImpl.smali",
    "com/android/server/inputmethod/InputMethodManagerServiceImpl.smali",
    "com/android/server/inputmethod/SogouInputMethodSwitcher.smali",
    "com/android/server/job/JobServiceContextImpl.smali",
    "com/android/server/location/gnss/datacollect/GnssEventTrackingImpl.smali",
    "com/android/server/location/gnss/enhance/EnhanceUtils.smali",
    "com/android/server/location/gnss/gnssSelfRecovery/Utils.smali",
    "com/android/server/location/gnss/operators/GnssForKtCustomImpl.smali",
    "com/android/server/location/gnss/GnssLocationProviderImpl.smali",
    "com/android/server/location/util/GnssCustFeatureHelper.smali",
    "com/android/server/location/GnssCollectDataImpl.smali",
    "com/android/server/location/MiuiBlurLocationManagerImpl.smali",
    "com/android/server/notification/NotificationManagerServiceImpl.smali",
    "com/android/server/pm/PackageManagerServiceImpl.smali",
    "com/android/server/policy/MiuiShortcutTriggerHelper$ShortcutSettingsObserver.smali",
    "com/android/server/wm/ActivityTaskSupervisorImpl.smali",
    "com/android/server/wm/MiuiSplitInputMethodImpl.smali",
    "com/android/server/wm/WindowManagerServiceImpl.smali",
    "com/android/server/DeviceIdleControllerStubImpl.smali",
    "com/android/server/ForceDarkAppListManager.smali",
    "com/miui/server/greeze/PolicyManager.smali",
    "com/miui/server/security/AppBehaviorService.smali",
    "com/miui/server/smartpower/policy/SmartArtRuntimePolicy.smali",
    "com/miui/server/smartpower/FlingOptimizeManager.smali",
    "com/miui/server/turbosched/TurboSchedManagerService.smali",
    "com/xiaomi/NetworkBoost/slaservice/GameLatencyPredict.smali",
    "com/xiaomi/NetworkBoost/slaservice/SLAAppLib.smali",
    "com/xiaomi/NetworkBoost/slaservice/SLAAppLib$2.smali",
    "miui/app/ActivitySecurityHelper.smali",
]

POWERKEEPER_FILES = [
    "BatteryLifeChecker.smali",
    "ProcCpuinfoManager.smali",
    "ProcCpuTimeInStateManager.smali",
    "ProcScreenPowerManager.smali",
    "CloudUpdateHideMode.smali",
    "CloudUpdateReceiver.smali",
    "LocalUpdateUtils.smali",
    "DeviceIdleController$1.smali",
    "DeviceIdleController$2.smali",
    "CustomerPowerCheck.smali",
    "UsageAppTracker.smali",
    "ThermalLogUploader.smali",
    "ThermalManager.smali",
    "MilletConfig.smali",
    "PeGameController.smali",
    "PowerCheckerCloudPolicy.smali",
    "DebugLabelSetting.smali",
    "DisplayFrameSetting.smali",
    "PadSleepModeController.smali",
    "PadSleepModeController$SleepHandler.smali",
    "PhoneSleepModeController.smali",
    "PhoneSleepModeController$SleepHandler.smali",
    "ThermalIECHandler.smali",
    "BaseEvent.smali",
    "TrackerManager$PrivacyPolicy.smali",
    "PSUtils.smali",
    "UnionPowerConfig.smali",
    "ExtraVideoScenarioUtils.smali",
    "GmsObserver.smali",
    "Utils.smali",
    "PowerKeeperApplication.smali",
    "MIUIUtils.smali",
    "Network.smali",
    "DeviceUtil.smali",
    "XMPushService.smali",
    "PaymentManager.smali",
    "ExtraNetwork.smali",
    "ThemeManagerHelper.smali",
    "HostManager.smali",
    "YellowPageUtils.smali",
    "MiuiCellularIconVM$special$$inlined$combine$1$3.smali",
    "MiuiMobileIconBinder$bind$1$1$10.smali",
    "MiuiMobileIconBinder$bind$1$1.smali",
]

SYSTEMUI_FILES = [
    "QSTileHost.smali",
    "MiuiNotificationInterruptStateProviderImpl.smali",
    "NotificationUtil.smali",
    "MiuiOperatorCustomizedPolicy.smali",
    "MiuiBaseNotifUtil.smali",
    "NotificationSettingsManager.smali",
    "MiuiCarrierTextController.smali",
    "MiuiCellularIconVM$special$$inlined$combine$1$3.smali",
    "MiuiMobileIconBinder$bind$1$1$10.smali",
    "MiuiMobileIconBinder$bind$1$1.smali",
]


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


def _smali_root_sort_key(p: Path) -> Tuple[int, str]:
    if p.name == "smali":
        return (1, p.name)
    m = re.search(r"(\d+)$", p.name)
    return (int(m.group(1)) if m else 9999, p.name)


def _list_smali_roots(decompiled_dir: Path) -> List[Path]:
    roots = [p for p in decompiled_dir.glob("smali*") if p.is_dir()]
    return sorted(roots, key=_smali_root_sort_key)


def _find_smali_files(decompiled_dir: Path, rel_suffix: str) -> List[Path]:
    """Locate smali class across smali/, smali_classes2/, smali_classes3/, ..."""
    matches: List[Path] = []
    for smali_root in _list_smali_roots(decompiled_dir):
        candidate = smali_root / rel_suffix
        if candidate.is_file():
            matches.append(candidate)
    return matches


def _find_smali_first(decompiled_dir: Path, rel_suffix: str) -> Optional[Path]:
    hits = _find_smali_files(decompiled_dir, rel_suffix)
    return hits[0] if hits else None


def _replace_smali_method_body(smali_path: Path, method_signature_regex: str, new_body: str) -> bool:
    """Replace the body of the first smali method matching `method_signature_regex`."""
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
        if "{KEEP_REGS}" in new_body:
            reg_m = re.search(r"^[ \t]*\.(?:registers|locals)[ \t]+\d+[ \t]*$", old_body, re.MULTILINE)
            reg_line = reg_m.group(0) if reg_m else "    .locals 0"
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


def _force_methods_return_const(smali_path: Path, method_substring: str, ret_val: str) -> int:
    """Force all non-void methods containing `method_substring` to return const/4 0x<ret_val> using .locals 1."""
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    const_line = f"const/4 v0, 0x{ret_val}"
    modified = 0
    i = 0
    while i < len(lines):
        stripped = lines[i].lstrip()
        if stripped.startswith(".method") and method_substring in stripped:
            if ")V" in stripped or " abstract " in stripped or " native " in stripped:
                i += 1
                continue
            j = i + 1
            while j < len(lines) and not lines[j].lstrip().startswith(".end method"):
                j += 1
            if j >= len(lines):
                break
            stub = [
                lines[i],
                "    .locals 1",
                "",
                f"    {const_line}",
                "",
                "    return v0",
                ".end method",
            ]
            if lines[i : j + 1] != stub:
                lines[i : j + 1] = stub
                modified += 1
            i += len(stub)
        else:
            i += 1
    if modified:
        smali_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return modified


def _insert_line_before_all(
    smali_path: Path,
    pattern: str,
    new_line: str,
    require_token_on_line: Optional[str] = None,
) -> int:
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    inserted = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        if pattern in line and (not require_token_on_line or require_token_on_line in line):
            indent = re.match(r"[ \t]*", line).group(0)
            candidate = f"{indent}{new_line}"
            if i == 0 or lines[i - 1].strip() != new_line.strip():
                lines.insert(i, candidate)
                inserted += 1
                i += 2
                continue
        i += 1
    if inserted:
        smali_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return inserted


def _insert_const_before_cond_near_string(
    smali_path: Path,
    search_string: str,
    branch_op: str,
    value: str,
) -> int:
    """Near `search_string`, locate preceding `<branch_op> <reg>, :...` and force `const/4 <reg>, 0x<value>`."""
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    branch_re = re.compile(rf"^{re.escape(branch_op)}[ \t]+([vp]\d+),[ \t]*:")
    inserted = 0
    i = 0
    while i < len(lines):
        if search_string in lines[i]:
            start = max(0, i - 25)
            for j in range(i - 1, start - 1, -1):
                m = branch_re.match(lines[j].strip())
                if m:
                    reg = m.group(1)
                    indent = re.match(r"[ \t]*", lines[j]).group(0)
                    const_stmt = f"const/4 {reg}, 0x{value}"
                    if j == 0 or lines[j - 1].strip() != const_stmt:
                        lines.insert(j, f"{indent}{const_stmt}")
                        inserted += 1
                        i += 1
                    break
        i += 1
    if inserted:
        smali_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return inserted


def _replace_move_result_after_invoke(smali_path: Path, invoke_pattern: str, value: str) -> int:
    """After `invoke_pattern`, replace `move-result <reg>` with `const/4 <reg>, 0x<value>`."""
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    changed = 0
    for i, line in enumerate(lines):
        if invoke_pattern in line:
            for j in range(i + 1, min(i + 6, len(lines))):
                m = re.match(r"^([ \t]*)move-result[ \t]+([vp]\d+)\b", lines[j])
                if m:
                    indent, reg = m.group(1), m.group(2)
                    lines[j] = f"{indent}const/4 {reg}, 0x{value}"
                    changed += 1
                    break
    if changed:
        smali_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return changed


def _patch_strict_jar_file(smali_path: Path) -> bool:
    """Remove null-check `if-eqz <reg>, :cond_` after StrictJarFile->findEntry(...)."""
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    changed = False
    target_invoke = "Landroid/util/jar/StrictJarFile;->findEntry(Ljava/lang/String;)Ljava/util/zip/ZipEntry;"
    for idx, line in enumerate(lines):
        if target_invoke in line:
            reg = "v6"
            for k in range(idx + 1, min(idx + 5, len(lines))):
                m_res = re.match(r"^[ \t]*move-result-object[ \t]+([vp]\d+)\b", lines[k])
                if m_res:
                    reg = m_res.group(1)
                    break
            if_idx = None
            for j in range(idx + 1, min(idx + 12, len(lines))):
                if lines[j].strip().startswith(f"if-eqz {reg}, :cond_"):
                    if_idx = j
                    break
            if if_idx is not None:
                del lines[if_idx]
                changed = True
            for j in range(idx + 1, min(idx + 20, len(lines))):
                stripped = lines[j].strip()
                if re.match(r"^:cond_[0-9a-zA-Z_]+$", stripped):
                    indent = re.match(r"[ \t]*", lines[j]).group(0)
                    if j + 1 >= len(lines) or lines[j + 1].strip() != "nop":
                        lines.insert(j + 1, f"{indent}nop")
                        changed = True
                    break
            break
    if changed:
        smali_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return changed


def _replace_intl_check_in_method(smali_path: Path, method_signature: str, const_val: str = "0") -> bool:
    """Inside `method_signature`, replace sget-boolean <reg>, ...IS_INTERNATIONAL_BUILD:Z with const/4 <reg>, 0x<val>."""
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    changed = False
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith(".method") and method_signature in lines[i]:
            j = i + 1
            while j < len(lines) and not lines[j].lstrip().startswith(".end method"):
                if "IS_INTERNATIONAL_BUILD" in lines[j]:
                    m = re.match(r"^([ \t]*)sget-boolean[ \t]+([vp]\d+),", lines[j])
                    if m:
                        lines[j] = f"{m.group(1)}const/4 {m.group(2)}, 0x{const_val}"
                        changed = True
                        break
                j += 1
            break
        i += 1
    if changed:
        smali_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return changed


def _strip_drm_broadcast(smali_path: Path) -> bool:
    """Remove the 5-line Lmiui/drm/DrmBroadcast;->getInstance invocation block safely within method bounds."""
    lines = smali_path.read_text(encoding="utf-8", errors="replace").splitlines()
    new_lines: List[str] = []
    changed = False
    i = 0
    while i < len(lines):
        if "Lmiui/drm/DrmBroadcast;->getInstance" in lines[i]:
            changed = True
            # Skip current line + up to 4 subsequent lines, stopping before .end method
            skip = 1
            while skip < 5 and (i + skip) < len(lines) and not lines[i + skip].lstrip().startswith(".end method"):
                skip += 1
            i += skip
        else:
            new_lines.append(lines[i])
            i += 1
    if changed:
        smali_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8", newline="\n")
    return changed


def _inject_dex_into_original_jar(orig_jar: Path, rebuilt_jar: Path):
    """
    Inject newly compiled classes*.dex from rebuilt_jar back into orig_jar while preserving
    original non-dex entries and original dex compression type (4-byte aligned when ZIP_STORED).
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

        for dex_name in sorted(new_dex_data.keys(), key=_dex_sort_key):
            zi = zipfile.ZipInfo(filename=dex_name, date_time=(2009, 1, 1, 0, 0, 0))
            comp = orig_dex_compress.get(dex_name, default_dex_compress)
            zi.compress_type = comp
            if comp == zipfile.ZIP_STORED:
                cur_pos = z_out.fp.tell()  # type: ignore[union-attr]
                base_end = cur_pos + 30 + len(dex_name.encode("utf-8"))
                rem = base_end % 4
                if rem != 0:
                    pad = (4 - rem) + 4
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


def _run_jar_patch(
    jar_path: Path,
    apktool_jar: Path,
    work_root: Path,
    patch_fn: Callable[[Path], List[str]],
) -> Tuple[bool, List[str]]:
    """Decompile JAR via apktool, invoke `patch_fn(decomp_dir)`, recompile & inject DEX if changed."""
    if not _has_dex_entries(jar_path):
        print(f"[patch-framework] Bỏ qua {jar_path.name} (không tồn tại hoặc không có classes*.dex).")
        return False, []

    jar_work = work_root / jar_path.stem
    decomp_dir = jar_work / "decomp"
    rebuilt_jar = jar_work / f"{jar_path.stem}_rebuilt.jar"
    if jar_work.exists():
        shutil.rmtree(jar_work)
    jar_work.mkdir(parents=True, exist_ok=True)

    try:
        print(f"[patch-framework] Giải mã {jar_path.name} bằng apktool...")
        res_d = subprocess.run(
            ["java", "-Xmx2g", "-jar", str(apktool_jar), "d", "-r", "-f", str(jar_path), "-o", str(decomp_dir)],
            capture_output=True,
            text=True,
        )
        if res_d.returncode != 0 or not decomp_dir.is_dir():
            print(f"[patch-framework] CẢNH BÁO: apktool d thất bại cho {jar_path.name} (giữ nguyên file gốc):")
            print((res_d.stderr or res_d.stdout)[-800:])
            return False, []

        applied = patch_fn(decomp_dir)
        if not applied:
            return False, []

        print(f"[patch-framework] Biên dịch lại {jar_path.name} ({len(applied)} thay đổi)...")
        res_b = subprocess.run(
            ["java", "-Xmx2g", "-jar", str(apktool_jar), "b", str(decomp_dir), "-o", str(rebuilt_jar)],
            capture_output=True,
            text=True,
        )
        if res_b.returncode != 0 or not rebuilt_jar.is_file():
            print(f"[patch-framework] CẢNH BÁO: apktool b thất bại cho {jar_path.name} (giữ nguyên file gốc):")
            print((res_b.stderr or res_b.stdout)[-800:])
            return False, []

        _inject_dex_into_original_jar(jar_path, rebuilt_jar)
        oat_removed = _clean_oat_for_jar(jar_path)
        if oat_removed:
            print(f"   + [{jar_path.name}] Đã xóa OAT cache cũ: {', '.join(oat_removed)}")
        return True, applied
    finally:
        shutil.rmtree(jar_work, ignore_errors=True)


def _patch_miui_framework_cb(decomp_dir: Path, is_china: bool) -> List[str]:
    notes: List[str] = []
    # 1. Inject Lmiui/os/xBuild; into last smali* directory (avoid 64K method overflow on smali/)
    smali_roots = _list_smali_roots(decomp_dir)
    if smali_roots:
        target_root = smali_roots[-1]
        xbuild_path = target_root / "miui" / "os" / "xBuild.smali"
        xbuild_path.parent.mkdir(parents=True, exist_ok=True)
        xbuild_path.write_text(XBUILD_SMALI, encoding="utf-8", newline="\n")
        notes.append(f"miui-framework.jar: tiêm Lmiui/os/xBuild; (IS_INTERNATIONAL_BUILD=true) vào {target_root.name}")
        print(f"   + [miui-framework.jar] Tiêm Lmiui/os/xBuild; -> {target_root.name}/miui/os/xBuild.smali")

    # 2. Gboard integration (com.baidu.input_mi -> com.google.android.inputmethod.latin)
    gboard_hits = 0
    for rel in MIUI_FRAMEWORK_GBOARD_CLASSES:
        for sf in _find_smali_files(decomp_dir, rel):
            txt = sf.read_text(encoding="utf-8", errors="replace")
            if "com.baidu.input_mi" in txt:
                sf.write_text(
                    txt.replace("com.baidu.input_mi", "com.google.android.inputmethod.latin"),
                    encoding="utf-8",
                    newline="\n",
                )
                gboard_hits += 1
    if gboard_hits:
        notes.append(f"miui-framework.jar: tích hợp Gboard ({gboard_hits} class)")
        print(f"   + [miui-framework.jar] Tích hợp Gboard ({gboard_hits} class)")

    # 3. CN Notification Fix + Gboard on 8 miui-framework classes
    if is_china:
        cn_hits = 0
        for rel in MIUI_FRAMEWORK_CN_CLASSES:
            for sf in _find_smali_files(decomp_dir, rel):
                txt = sf.read_text(encoding="utf-8", errors="replace")
                new_txt = txt.replace("com.baidu.input_mi", "com.google.android.inputmethod.latin")
                new_txt = SGET_INTL_BUILD_RE.sub(r"\1\2, Lmiui/os/xBuild;->IS_INTERNATIONAL_BUILD:Z", new_txt)
                if new_txt != txt:
                    sf.write_text(new_txt, encoding="utf-8", newline="\n")
                    cn_hits += 1
        if cn_hits:
            notes.append(f"miui-framework.jar: vá thông báo CN -> xBuild ({cn_hits} class)")
            print(f"   + [miui-framework.jar] Vá thông báo CN -> xBuild ({cn_hits} class)")

    return notes


def _patch_framework_cb(decomp_dir: Path, state: Dict[str, bool]) -> List[str]:
    notes: List[str] = []

    # 1. Lucky 08 vendor/system compatibility: Build.isBuildConsistent()Z -> true
    build_sf = _find_smali_first(decomp_dir, "android/os/Build.smali")
    if build_sf and _replace_smali_method_body(
        build_sf,
        r"isBuildConsistent\(\)Z",
        "    .locals 1\n\n    const/4 v0, 0x1\n\n    return v0",
    ):
        notes.append("framework.jar: Build.isBuildConsistent()Z -> true")
        print("   + [framework.jar] Build.isBuildConsistent()Z -> true")

    # 2. Full BrickOS CorePatch signature verification bypass (Android 15/16)
    corepatch_hits = 0

    sf = _find_smali_first(decomp_dir, "android/content/pm/PackageParser.smali")
    if sf:
        c1 = _insert_line_before_all(
            sf,
            "ApkSignatureVerifier;->unsafeGetCertsWithoutVerification",
            "const/4 v1, 0x1",
            require_token_on_line="v1",
        )
        c2 = _insert_const_before_cond_near_string(sf, "<manifest> specifies bad sharedUserId name", "if-nez", "1")
        if c1 or c2:
            corepatch_hits += 1

    sf = _find_smali_first(decomp_dir, "android/content/pm/PackageParser$PackageParserException.smali")
    if sf:
        if _insert_line_before_all(
            sf,
            "iput p1, p0, Landroid/content/pm/PackageParser$PackageParserException;->error:I",
            "const/4 p1, 0x0",
        ):
            corepatch_hits += 1

    sf = _find_smali_first(decomp_dir, "android/content/pm/PackageParser$SigningDetails.smali")
    if sf and _force_methods_return_const(sf, "checkCapability", "1"):
        corepatch_hits += 1

    sf = _find_smali_first(decomp_dir, "android/content/pm/SigningDetails.smali")
    if sf:
        c = (
            _force_methods_return_const(sf, "checkCapability", "1")
            + _force_methods_return_const(sf, "checkCapabilityRecover", "1")
            + _force_methods_return_const(sf, "hasAncestorOrSelf", "1")
        )
        if c:
            corepatch_hits += 1

    for rel in (
        "android/util/apk/ApkSignatureSchemeV2Verifier.smali",
        "android/util/apk/ApkSignatureSchemeV3Verifier.smali",
        "android/util/apk/ApkSigningBlockUtils.smali",
    ):
        sf = _find_smali_first(decomp_dir, rel)
        if sf and _replace_move_result_after_invoke(sf, "Ljava/security/MessageDigest;->isEqual([B[B)Z", "1"):
            corepatch_hits += 1

    apk_sig_ok = False
    sf = _find_smali_first(decomp_dir, "android/util/apk/ApkSignatureVerifier.smali")
    if sf:
        c1 = _force_methods_return_const(sf, "getMinimumSignatureSchemeVersionForTargetSdk", "0")
        c2 = _insert_line_before_all(
            sf,
            "ApkSignatureVerifier;->verifyV1Signature",
            "const/4 p3, 0x0",
            require_token_on_line="p3",
        )
        if c1 or c2:
            corepatch_hits += 1
            apk_sig_ok = c1 > 0

    strict_ok = False
    sf = _find_smali_first(decomp_dir, "android/util/jar/StrictJarVerifier.smali")
    if sf and _force_methods_return_const(sf, "verifyMessageDigest", "1"):
        corepatch_hits += 1
        strict_ok = True

    sf = _find_smali_first(decomp_dir, "android/util/jar/StrictJarFile.smali")
    if sf and _patch_strict_jar_file(sf):
        corepatch_hits += 1

    sf = _find_smali_first(decomp_dir, "com/android/internal/pm/pkg/parsing/ParsingPackageUtils.smali")
    if sf and _insert_const_before_cond_near_string(sf, "<manifest> specifies bad sharedUserId name", "if-eqz", "0"):
        corepatch_hits += 1

    if corepatch_hits:
        notes.append(f"framework.jar: CorePatch bypass xác minh chữ ký ({corepatch_hits} class)")
        print(f"   + [framework.jar] CorePatch bypass chữ ký ({corepatch_hits} class)")
    state["corepatch_ok"] = apk_sig_ok and strict_ok
    return notes


def _patch_miui_services_cb(decomp_dir: Path, is_china: bool, xbuild_ready: bool) -> List[str]:
    notes: List[str] = []

    # 1. Anti-bootloop (SecurityManagerService.checkSystemSelfProtection)
    sec_sf = _find_smali_first(decomp_dir, "com/miui/server/SecurityManagerService.smali")
    if sec_sf and _replace_smali_method_body(
        sec_sf,
        r"checkSystemSelfProtection\(Z\)V",
        "{KEEP_REGS}\n\n    return-void",
    ):
        notes.append("miui-services.jar: bypass SecurityManagerService.checkSystemSelfProtection (chống bootloop)")
        print("   + [miui-services.jar] Bypass checkSystemSelfProtection (chống bootloop)")

    # 2. Floating Windows x6 (MiuiFreeFormStackDisplayStrategy)
    ff_hits = 0
    for sf in _find_smali_files(decomp_dir, "com/android/server/wm/MiuiFreeFormStackDisplayStrategy.smali"):
        if _replace_smali_method_body(
            sf,
            r"getMaxMiuiFreeFormStackCount\(Ljava/lang/String;Lcom/android/server/wm/MiuiFreeFormActivityStack;\)I",
            "    .locals 1\n\n    const/4 v0, 0x6\n\n    return v0",
        ):
            ff_hits += 1
    if ff_hits:
        notes.append("miui-services.jar: mở khóa tối đa 6 cửa sổ nổi (Floating Windows x6)")
        print("   + [miui-services.jar] Floating Windows x6")

    # 3. CN Notification Fix + Gboard (41 classes)
    if is_china:
        cn_hits = 0
        gb_hits = 0
        for rel in MIUI_SERVICES_CN_CLASSES:
            for sf in _find_smali_files(decomp_dir, rel):
                txt = sf.read_text(encoding="utf-8", errors="replace")
                new_txt = txt
                if "com.baidu.input_mi" in new_txt:
                    new_txt = new_txt.replace("com.baidu.input_mi", "com.google.android.inputmethod.latin")
                    gb_hits += 1
                if xbuild_ready:
                    replaced = SGET_INTL_BUILD_RE.sub(r"\1\2, Lmiui/os/xBuild;->IS_INTERNATIONAL_BUILD:Z", new_txt)
                    if replaced != new_txt:
                        new_txt = replaced
                        cn_hits += 1
                if new_txt != txt:
                    sf.write_text(new_txt, encoding="utf-8", newline="\n")
        if gb_hits:
            notes.append(f"miui-services.jar: tích hợp Gboard ({gb_hits} class)")
            print(f"   + [miui-services.jar] Tích hợp Gboard ({gb_hits} class)")
        if cn_hits:
            notes.append(f"miui-services.jar: vá thông báo CN -> xBuild ({cn_hits} class)")
            print(f"   + [miui-services.jar] Vá thông báo CN -> xBuild ({cn_hits} class)")

    # 4. ContentExtension fix: ProcessPolicy.updateContentCatcherWhitelist()V (runs AFTER CN xBuild swap)
    pp_sf = _find_smali_first(decomp_dir, "com/android/server/am/ProcessPolicy.smali")
    if pp_sf and _replace_intl_check_in_method(pp_sf, "updateContentCatcherWhitelist()V", "0"):
        notes.append("miui-services.jar: sửa ProcessPolicy.updateContentCatcherWhitelist")
        print("   + [miui-services.jar] ProcessPolicy.updateContentCatcherWhitelist -> 0")

    # 5. Strip DrmBroadcast in ActivityManagerServiceImpl
    ams_sf = _find_smali_first(decomp_dir, "com/android/server/am/ActivityManagerServiceImpl.smali")
    if ams_sf and _strip_drm_broadcast(ams_sf):
        notes.append("miui-services.jar: gỡ DrmBroadcast trong ActivityManagerServiceImpl")
        print("   + [miui-services.jar] Gỡ DrmBroadcast trong ActivityManagerServiceImpl")

    return notes


def _find_apk_in_build(build_dir: Path, apk_filename: str) -> Optional[Path]:
    for root in (
        build_dir / "system_ext" / "priv-app",
        build_dir / "system_ext" / "app",
        build_dir / "product" / "priv-app",
        build_dir / "product" / "app",
        build_dir / "system" / "system" / "priv-app",
        build_dir / "system" / "system" / "app",
        build_dir / "system" / "priv-app",
        build_dir / "system" / "app",
    ):
        if not root.is_dir():
            continue
        for hit in root.rglob(apk_filename):
            if hit.is_file():
                return hit
    return None


def _patch_apk_raw_dex(
    apk_path: Path,
    apkeditor_jar: Path,
    work_root: Path,
    label: str,
    target_filenames: List[str],
    replacements: List[Tuple[str, str]],
) -> Optional[str]:
    """
    Decompile APK raw DEX via APKEditor (`d -t raw -f -no-dex-debug`), apply literal string
    replacements on matching smali filenames, rebuild via `b -f`, overwrite APK & clear oat/.
    """
    apk_work = work_root / f"apk_{apk_path.stem}"
    decomp_dir = apk_work / "out"
    rebuilt_apk = apk_work / "final" / apk_path.name
    if apk_work.exists():
        shutil.rmtree(apk_work)
    rebuilt_apk.parent.mkdir(parents=True, exist_ok=True)

    try:
        print(f"[patch-apk] Giải mã raw DEX {apk_path.name} bằng APKEditor...")
        res_d = subprocess.run(
            [
                "java",
                "-Xmx2g",
                "-jar",
                str(apkeditor_jar),
                "d",
                "-t",
                "raw",
                "-f",
                "-no-dex-debug",
                "-i",
                str(apk_path),
                "-o",
                str(decomp_dir),
            ],
            capture_output=True,
            text=True,
        )
        if res_d.returncode != 0 or not decomp_dir.is_dir():
            print(f"[patch-apk] CẢNH BÁO: APKEditor d thất bại cho {apk_path.name} (giữ nguyên file gốc):")
            print((res_d.stderr or res_d.stdout)[-800:])
            return None

        target_set = set(target_filenames)
        modified_files = 0
        for smali_file in decomp_dir.rglob("*.smali"):
            if smali_file.name not in target_set:
                continue
            txt = smali_file.read_text(encoding="utf-8", errors="replace")
            new_txt = txt
            for old_s, new_s in replacements:
                if old_s in new_txt:
                    new_txt = new_txt.replace(old_s, new_s)
            if new_txt != txt:
                smali_file.write_text(new_txt, encoding="utf-8", newline="\n")
                modified_files += 1

        if modified_files == 0:
            print(f"   - [{apk_path.name}] Không có class khớp để vá ({label}), bỏ qua.")
            return None

        print(f"[patch-apk] Biên dịch lại {apk_path.name} ({modified_files} smali đã sửa)...")
        res_b = subprocess.run(
            ["java", "-Xmx2g", "-jar", str(apkeditor_jar), "b", "-f", "-i", str(decomp_dir), "-o", str(rebuilt_apk)],
            capture_output=True,
            text=True,
        )
        if res_b.returncode != 0 or not rebuilt_apk.is_file() or rebuilt_apk.stat().st_size == 0:
            print(f"[patch-apk] CẢNH BÁO: APKEditor b thất bại cho {apk_path.name} (giữ nguyên file gốc):")
            print((res_b.stderr or res_b.stdout)[-800:])
            return None

        shutil.copy2(rebuilt_apk, apk_path)
        oat_dir = apk_path.parent / "oat"
        if oat_dir.is_dir():
            shutil.rmtree(oat_dir, ignore_errors=True)
        note = f"{apk_path.name}: {label} ({modified_files} smali)"
        print(f"   + [patch-apk] {note}")
        return note
    finally:
        shutil.rmtree(apk_work, ignore_errors=True)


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

    src_xml = xml_files[0]
    if active_device and (df_dir / f"{active_device}.xml").is_file():
        src_xml = df_dir / f"{active_device}.xml"

    try:
        tree = ET.parse(src_xml)
        root = tree.getroot()
    except Exception as e:
        print(f"[device-features] CẢNH BÁO: Không parse được {src_xml.name}: {e}")
        return notes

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
    notes.append(f"device_features ({src_xml.name}): đặt fpsList = [144, 120, 90, 60]")

    for int_el in root.findall("integer"):
        if int_el.attrib.get("name") == "defaultFps":
            int_el.text = "120"

    ir_found = False
    for bool_el in root.findall("bool"):
        if bool_el.attrib.get("name") == "support_ir":
            bool_el.text = "false"
            ir_found = True
    if not ir_found:
        b = ET.SubElement(root, "bool", {"name": "support_ir"})
        b.text = "false"
    notes.append(f"device_features ({src_xml.name}): đặt support_ir = false")

    if hasattr(ET, "indent"):
        ET.indent(tree, space="    ")
    tree.write(src_xml, encoding="utf-8", xml_declaration=True)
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
    parser = argparse.ArgumentParser(description="Patch HyperOS framework JARs, APKs & device_features for Lucky 08")
    parser.add_argument("--build-dir", required=True)
    parser.add_argument("--apktool", required=True)
    parser.add_argument("--apkeditor", default="")
    parser.add_argument("--region", default="China")
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    build_dir = Path(args.build_dir).resolve()
    apktool_jar = Path(args.apktool).resolve()
    apkeditor_jar = Path(args.apkeditor).resolve() if args.apkeditor else None
    is_china = "global" not in (args.region or "China").lower()

    work_root = Path(tempfile.mkdtemp(prefix="fw_patch_"))
    all_notes: List[str] = []
    xbuild_ready = False
    corepatch_ready = False

    try:
        if apktool_jar.is_file():
            # 1. miui-framework.jar TRƯỚC (tiêm Lmiui/os/xBuild; + Gboard + CN Notification Fix)
            for jar in (
                build_dir / "system_ext" / "framework" / "miui-framework.jar",
                build_dir / "system" / "system" / "framework" / "miui-framework.jar",
            ):
                if jar.is_file():
                    ok, notes = _run_jar_patch(
                        jar, apktool_jar, work_root, lambda d: _patch_miui_framework_cb(d, is_china)
                    )
                    if ok:
                        xbuild_ready = True
                        all_notes.extend(notes)
                    break

            # 2. framework.jar (Build.isBuildConsistent + Full CorePatch bypass xác minh chữ ký)
            fw_state: Dict[str, bool] = {"corepatch_ok": False}
            for jar in (
                build_dir / "system" / "system" / "framework" / "framework.jar",
                build_dir / "system" / "framework" / "framework.jar",
            ):
                if jar.is_file():
                    ok, notes = _run_jar_patch(
                        jar, apktool_jar, work_root, lambda d: _patch_framework_cb(d, fw_state)
                    )
                    if ok:
                        corepatch_ready = fw_state.get("corepatch_ok", False)
                        all_notes.extend(notes)
                    break

            # 3. miui-services.jar (anti-bootloop, Floating x6, ContentExtension, DrmBroadcast, Gboard, CN Notif Fix)
            for jar in (
                build_dir / "system_ext" / "framework" / "miui-services.jar",
                build_dir / "system" / "system" / "framework" / "miui-services.jar",
                build_dir / "system" / "framework" / "miui-services.jar",
            ):
                if jar.is_file():
                    ok, notes = _run_jar_patch(
                        jar,
                        apktool_jar,
                        work_root,
                        lambda d: _patch_miui_services_cb(d, is_china, xbuild_ready),
                    )
                    if ok:
                        all_notes.extend(notes)
                    break
        else:
            print(f"[patch-framework] CẢNH BÁO: Không thấy {apktool_jar}, bỏ qua vá JAR.")

        # 4. Vá APK bằng APKEditor (Enhanced Keyboard, PowerKeeper & MiuiSystemUI Notification Fix)
        #    Chỉ vá APK chưa ký lại nếu CorePatch đã vá thành công trong framework.jar
        if is_china and apkeditor_jar and apkeditor_jar.is_file():
            if not corepatch_ready:
                print("[patch-apk] CẢNH BÁO: CorePatch chưa kích hoạt -> bỏ qua vá APK để tránh lỗi chữ ký.")
            else:
                freq_apk = _find_apk_in_build(build_dir, "MIUIFrequentPhrase.apk")
                if freq_apk:
                    note = _patch_apk_raw_dex(
                        freq_apk,
                        apkeditor_jar,
                        work_root,
                        "Enhanced Keyboard (Gboard)",
                        ["InputMethodBottomManager.smali"],
                        [("com.baidu.input_mi", "com.google.android.inputmethod.latin")],
                    )
                    if note:
                        all_notes.append(note)

                if xbuild_ready:
                    pk_apk = _find_apk_in_build(build_dir, "PowerKeeper.apk")
                    if pk_apk:
                        note = _patch_apk_raw_dex(
                            pk_apk,
                            apkeditor_jar,
                            work_root,
                            "CN Notification Fix (PowerKeeper -> xBuild)",
                            POWERKEEPER_FILES,
                            [("Lmiui/os/Build;->IS_INTERNATIONAL_BUILD:Z", "Lmiui/os/xBuild;->IS_INTERNATIONAL_BUILD:Z")],
                        )
                        if note:
                            all_notes.append(note)

                    sysui_apk = _find_apk_in_build(build_dir, "MiuiSystemUI.apk")
                    if sysui_apk:
                        note = _patch_apk_raw_dex(
                            sysui_apk,
                            apkeditor_jar,
                            work_root,
                            "CN Notification Fix (SystemUI -> xBuild)",
                            SYSTEMUI_FILES,
                            [
                                ("Lmiui/os/Build;->IS_INTERNATIONAL_BUILD:Z", "Lmiui/os/xBuild;->IS_INTERNATIONAL_BUILD:Z"),
                                (
                                    "Lcom/miui/utils/configs/MiuiConfigs;->IS_INTERNATIONAL_BUILD:Z",
                                    "Lmiui/os/xBuild;->IS_INTERNATIONAL_BUILD:Z",
                                ),
                            ],
                        )
                        if note:
                            all_notes.append(note)
                else:
                    print("[patch-apk] CẢNH BÁO: Lmiui/os/xBuild; chưa tiêm được -> bỏ qua vá PowerKeeper/MiuiSystemUI.")
        elif is_china:
            print("[patch-apk] Không có APKEditor.jar -> bỏ qua vá MIUIFrequentPhrase/PowerKeeper/MiuiSystemUI.")

        # 5. product/etc/device_features/<device>.xml (Lucky 08: 144Hz & disable IR)
        all_notes.extend(patch_device_features(build_dir))

        if all_notes:
            _append_report(
                args.report,
                ["", "=== Các bản vá Framework, CorePatch, Notification Fix & Device Features ==="]
                + [f"- {n}" for n in all_notes],
            )
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    main()
