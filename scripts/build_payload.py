#!/usr/bin/env python3
"""
Android A/B OTA payload.bin inspector, generator, vbmeta patcher, and OTA ZIP packer.
Produces 100% AOSP update_engine v2 compatible payload.bin, payload_properties.txt,
and 4096-byte-aligned ZIP_STORED OTA packages with exact META-INF/com/android/metadata offsets.
"""

import argparse
import base64
import bz2
import concurrent.futures
import hashlib
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PAYLOAD_MAGIC = b"CrAU"
SPARSE_MAGIC = b"\x3a\xff\x26\xed"
AVB_MAGIC = b"AVB0"
AVB_FLAGS_OFFSET = 120
DEFAULT_BLOCK_SIZE = 4096
CHUNK_BLOCKS = 512  # 512 * 4096 = 2 MiB (matches AOSP delta_generator full OTA chunk)

# Operation type enum constants matching update_metadata.proto
OP_REPLACE = 0
OP_REPLACE_BZ = 1
OP_ZERO = 6
OP_REPLACE_XZ = 8


def load_proto(proto_dir: str):
    proto_path = os.path.abspath(proto_dir)
    if proto_path not in sys.path:
        sys.path.insert(0, proto_path)
    import update_metadata_pb2  # type: ignore

    return update_metadata_pb2


def align_up(value: int, alignment: int) -> int:
    return ((value + alignment - 1) // alignment) * alignment


def parse_kv_text(text: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        result[k.strip()] = v.strip()
    return result


def read_payload_manifest_from_stream(stream, pb2):
    header = stream.read(24)
    if len(header) < 24 or header[:4] != PAYLOAD_MAGIC:
        raise ValueError("Invalid payload.bin header (missing CrAU magic)")
    file_format_version, manifest_size, metadata_sig_size = struct.unpack(">QQI", header[4:24])
    if file_format_version < 2:
        raise ValueError(f"Unsupported payload format version: {file_format_version}")
    manifest_bytes = stream.read(manifest_size)
    if len(manifest_bytes) != manifest_size:
        raise ValueError("Truncated payload.bin manifest")
    manifest = pb2.DeltaArchiveManifest()
    manifest.ParseFromString(manifest_bytes)
    return manifest, file_format_version, manifest_size, metadata_sig_size


def cmd_inspect(args):
    pb2 = load_proto(args.proto_dir)
    input_path = Path(args.input)
    if not input_path.is_file():
        raise FileNotFoundError(f"Input not found: {input_path}")

    info: Dict = {
        "input": str(input_path),
        "has_payload": False,
        "has_new_dat_br": False,
        "new_dat_br_partitions": [],
        "block_size": DEFAULT_BLOCK_SIZE,
        "minor_version": 0,
        "max_timestamp": 0,
        "partitions": [],
        "dynamic_partition_metadata": None,
        "ota_metadata": {},
        "dp_info_txt": {},
    }

    if zipfile.is_zipfile(input_path):
        with zipfile.ZipFile(input_path, "r") as zf:
            names = zf.namelist()
            if "META-INF/com/android/metadata" in names:
                raw_meta = zf.read("META-INF/com/android/metadata").decode("utf-8", errors="replace")
                info["ota_metadata"] = parse_kv_text(raw_meta)

            for name in names:
                if name.endswith("dynamic_partitions_info.txt"):
                    raw_dp = zf.read(name).decode("utf-8", errors="replace")
                    info["dp_info_txt"] = parse_kv_text(raw_dp)
                    break

            for name in names:
                if name.endswith(".new.dat.br"):
                    info["has_new_dat_br"] = True
                    part = os.path.basename(name)[: -len(".new.dat.br")]
                    info["new_dat_br_partitions"].append(part)

            payload_entry = None
            for candidate in ("payload.bin",):
                if candidate in names:
                    payload_entry = candidate
                    break
            if payload_entry is None:
                for name in names:
                    if name.endswith("/payload.bin"):
                        payload_entry = name
                        break

            if payload_entry is not None:
                info["has_payload"] = True
                with zf.open(payload_entry, "r") as pf:
                    manifest, fmt_ver, _, _ = read_payload_manifest_from_stream(pf, pb2)
                    _populate_manifest_info(info, manifest, fmt_ver)
    else:
        with open(input_path, "rb") as pf:
            manifest, fmt_ver, _, _ = read_payload_manifest_from_stream(pf, pb2)
            info["has_payload"] = True
            _populate_manifest_info(info, manifest, fmt_ver)

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    part_names = [p["name"] for p in info["partitions"]]
    print(f"[inspect] {input_path.name}: payload={info['has_payload']}, partitions={len(part_names)}")
    if part_names:
        print(f"          partitions: {', '.join(part_names)}")
    if info["dynamic_partition_metadata"]:
        dpm = info["dynamic_partition_metadata"]
        for g in dpm.get("groups", []):
            print(
                f"          group={g['name']} size={g['size']} ({g['size'] / (1024**3):.2f} GiB) "
                f"parts={','.join(g['partition_names'])}"
            )
        print(
            f"          snapshot_enabled={dpm.get('snapshot_enabled')} "
            f"vabc_enabled={dpm.get('vabc_enabled')} "
            f"vabc_param={dpm.get('vabc_compression_param')}"
        )


def _populate_manifest_info(info: Dict, manifest, fmt_ver: int):
    info["file_format_version"] = fmt_ver
    info["block_size"] = manifest.block_size or DEFAULT_BLOCK_SIZE
    info["minor_version"] = manifest.minor_version
    info["max_timestamp"] = manifest.max_timestamp

    for p in manifest.partitions:
        info["partitions"].append(
            {
                "name": p.partition_name,
                "size": p.new_partition_info.size if p.HasField("new_partition_info") else 0,
                "sha256_hex": p.new_partition_info.hash.hex()
                if p.HasField("new_partition_info") and p.new_partition_info.hash
                else "",
            }
        )

    if manifest.HasField("dynamic_partition_metadata"):
        dpm = manifest.dynamic_partition_metadata
        groups = []
        for g in dpm.groups:
            groups.append(
                {
                    "name": g.name,
                    "size": g.size,
                    "partition_names": list(g.partition_names),
                }
            )
        info["dynamic_partition_metadata"] = {
            "groups": groups,
            "snapshot_enabled": bool(dpm.snapshot_enabled) if dpm.HasField("snapshot_enabled") else False,
            "vabc_enabled": bool(dpm.vabc_enabled) if dpm.HasField("vabc_enabled") else False,
            "vabc_compression_param": dpm.vabc_compression_param
            if dpm.HasField("vabc_compression_param")
            else "",
            "cow_version": int(dpm.cow_version) if dpm.HasField("cow_version") else 0,
            "compression_factor": int(dpm.compression_factor)
            if dpm.HasField("compression_factor")
            else 0,
            "raw_b64": base64.b64encode(dpm.SerializeToString()).decode("ascii"),
        }


def cmd_patch_vbmeta(args):
    src = Path(args.input)
    dst = Path(args.output)
    data = bytearray(src.read_bytes())
    if len(data) < 256 or data[:4] != AVB_MAGIC:
        raise ValueError(f"{src} is not a valid AVB vbmeta image (missing AVB0 magic)")
    old_flags = struct.unpack(">I", data[AVB_FLAGS_OFFSET : AVB_FLAGS_OFFSET + 4])[0]
    new_flags = old_flags | 0x3  # HASHTREE_DISABLED (1) | VERIFICATION_DISABLED (2)
    struct.pack_into(">I", data, AVB_FLAGS_OFFSET, new_flags)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(bytes(data))
    print(f"[patch-vbmeta] {src.name}: flags {old_flags} -> {new_flags} ({len(data)} bytes)")


def _compress_chunk(task: Tuple[int, int, bytes, str, int]) -> Tuple[int, int, int, Optional[bytes], Optional[bytes]]:
    """Worker: compress one chunk of blocks. Runs in ProcessPoolExecutor."""
    start_block, num_blocks, raw_chunk, compression, xz_preset = task
    # Fast check for all-zero chunk
    if raw_chunk == b"\x00" * len(raw_chunk):
        return (start_block, num_blocks, OP_ZERO, None, None)

    compressed = None
    op_type = OP_REPLACE
    if compression == "xz":
        # CRITICAL: Android update_engine uses xz-embedded which requires CRC32 check (NOT CRC64!)
        # and dictionary size <= 2 MiB for reliable streaming decompression.
        compressed = lzma.compress(
            raw_chunk,
            format=lzma.FORMAT_XZ,
            check=lzma.CHECK_CRC32,
            filters=[{"id": lzma.FILTER_LZMA2, "preset": xz_preset, "dict_size": 2 * 1024 * 1024}],
        )
        op_type = OP_REPLACE_XZ
    elif compression == "bz2":
        compressed = bz2.compress(raw_chunk, compresslevel=6)
        op_type = OP_REPLACE_BZ

    if compressed is not None and len(compressed) < len(raw_chunk):
        blob = compressed
    else:
        op_type = OP_REPLACE
        blob = raw_chunk

    blob_sha = hashlib.sha256(blob).digest()
    return (start_block, num_blocks, op_type, blob, blob_sha)


def ensure_raw_image(img_path: Path, work_dir: Path, simg2img: Optional[str]) -> Tuple[Path, bool]:
    """Ensure image is raw (not Android sparse). Returns (path, is_temp_copy)."""
    with open(img_path, "rb") as f:
        magic = f.read(4)
    if magic == SPARSE_MAGIC:
        if not simg2img or not os.path.exists(simg2img):
            raise RuntimeError(f"{img_path.name} is an Android sparse image, but simg2img was not found!")
        raw_path = work_dir / f"{img_path.stem}.raw.img"
        print(f"   Converting sparse image {img_path.name} -> raw...")
        subprocess.run([simg2img, str(img_path), str(raw_path)], check=True)
        return raw_path, True
    return img_path, False


def _read_local_header_data_offset(zip_path: Path, header_offset: int) -> int:
    with open(zip_path, "rb") as f:
        f.seek(header_offset)
        lh = f.read(30)
        if len(lh) < 30 or lh[:4] != b"PK\x03\x04":
            raise RuntimeError(f"Invalid ZIP local file header at offset {header_offset}")
        fname_len, extra_len = struct.unpack("<HH", lh[26:30])
        return header_offset + 30 + fname_len + extra_len


def _stream_file_into_zip(zf: zipfile.ZipFile, src_path: Path, arcname: str, align: int = 0):
    file_size = src_path.stat().st_size
    st = src_path.stat()
    zinfo = zipfile.ZipInfo(filename=arcname, date_time=(2009, 1, 1, 0, 0, 0))
    zinfo.compress_type = zipfile.ZIP_STORED
    zinfo.external_attr = (st.st_mode & 0xFFFF) << 16

    # CRITICAL: Python's zipfile.ZIP64_LIMIT is (1 << 31) - 1 (~2 GiB), NOT 4 GiB!
    use_zip64 = file_size > zipfile.ZIP64_LIMIT

    if align > 0:
        cur_pos = zf.fp.tell()  # type: ignore[union-attr]
        zinfo.file_size = 0
        zinfo.compress_size = 0
        zinfo.CRC = 0
        base_hdr_len = len(zinfo.FileHeader(zip64=use_zip64))
        rem = (cur_pos + base_hdr_len) % align
        if rem != 0:
            pad = align - rem
            if pad < 4:
                pad += align
            zinfo.extra = struct.pack("<HH", 0xFFFF, pad - 4) + (b"\x00" * (pad - 4))

    # Stream in 4 MiB blocks so RAM usage stays tiny even for multi-GB payload.bin
    with zf.open(zinfo, mode="w", force_zip64=use_zip64) as dst_f:
        with open(src_path, "rb") as src_f:
            while True:
                buf = src_f.read(4 * 1024 * 1024)
                if not buf:
                    break
                dst_f.write(buf)
    return zinfo


def build_ota_metadata_text(
    base_meta: Dict[str, str],
    device: str,
    hyperos_version: str,
    post_build: str,
    post_sdk: str,
    post_security_patch: str,
    timestamp: int,
    prop_files: str,
) -> str:
    pre_device = base_meta.get("pre-device") or device
    lines = [
        f"ota-property-files={prop_files}",
        f"ota-streaming-property-files={prop_files}",
        "ota-type=AB",
    ]
    if post_build:
        lines.append(f"post-build={post_build}")
    elif base_meta.get("post-build"):
        lines.append(f"post-build={base_meta['post-build']}")
    if hyperos_version:
        lines.append(f"post-build-incremental={hyperos_version}")
    if post_sdk:
        lines.append(f"post-sdk-level={post_sdk}")
    if post_security_patch:
        lines.append(f"post-security-patch-level={post_security_patch}")
    lines.append(f"post-timestamp={timestamp}")
    lines.append(f"pre-device={pre_device}")
    return "\n".join(lines) + "\n"


def cmd_build(args):
    pb2 = load_proto(args.proto_dir)
    images_dir = Path(args.images_dir)
    work_dir = Path(args.work_dir)
    output_zip = Path(args.output_zip)
    work_dir.mkdir(parents=True, exist_ok=True)
    output_zip.parent.mkdir(parents=True, exist_ok=True)

    base_info: Dict = {}
    if args.base_info and Path(args.base_info).is_file():
        base_info = json.loads(Path(args.base_info).read_text(encoding="utf-8"))

    block_size = int(base_info.get("block_size") or DEFAULT_BLOCK_SIZE)
    chunk_size = CHUNK_BLOCKS * block_size

    if args.partitions:
        requested = [p.strip() for p in args.partitions.split(",") if p.strip()]
        part_files: List[Tuple[str, Path]] = []
        for name in requested:
            p = images_dir / f"{name}.img"
            if p.is_file():
                part_files.append((name, p))
            else:
                print(f"[build] Bỏ qua phân vùng không có file: {name}.img")
    else:
        part_files = sorted(
            [(p.stem, p) for p in images_dir.glob("*.img") if p.is_file()],
            key=lambda x: x[0],
        )

    if not part_files:
        raise RuntimeError(f"Không tìm thấy file .img nào trong {images_dir} để tạo payload.bin!")

    included_names = [name for name, _ in part_files]
    print(f"=== [Payload Builder] Đóng gói {len(part_files)} phân vùng vào payload.bin ===")
    print(f"    Phân vùng: {', '.join(included_names)}")
    print(f"    Nén: {args.compression} (preset={args.xz_preset}), workers={args.workers}")

    manifest = pb2.DeltaArchiveManifest()
    manifest.block_size = block_size
    manifest.minor_version = 0  # Full payload
    now_ts = int(time.time())
    base_ts = int(base_info.get("max_timestamp") or 0)
    manifest.max_timestamp = max(now_ts, base_ts)

    # Configure dynamic_partition_metadata from Base ROM (or fallback)
    dynamic_part_set = set()
    vabc_enabled = False
    base_dpm = base_info.get("dynamic_partition_metadata")
    if base_dpm and base_dpm.get("raw_b64"):
        manifest.dynamic_partition_metadata.ParseFromString(base64.b64decode(base_dpm["raw_b64"]))
        # Filter group partition_names to partitions actually present in payload
        included_set = set(included_names)
        for group in manifest.dynamic_partition_metadata.groups:
            kept = [pn for pn in group.partition_names if pn in included_set]
            # Ensure core logical partitions are in the first group if present
            del group.partition_names[:]
            group.partition_names.extend(kept)
            dynamic_part_set.update(kept)
        if manifest.dynamic_partition_metadata.HasField("vabc_enabled"):
            vabc_enabled = bool(manifest.dynamic_partition_metadata.vabc_enabled)
    else:
        # Fallback if Base ROM wasn't a payload.bin (e.g. .new.dat.br)
        default_dynamic = [
            p
            for p in included_names
            if p in ("system", "system_ext", "product", "vendor", "odm", "vendor_dlkm", "odm_dlkm", "system_dlkm")
        ]
        if default_dynamic:
            grp = manifest.dynamic_partition_metadata.groups.add()
            grp.name = "qti_dynamic_partitions"
            grp.partition_names.extend(default_dynamic)
            dynamic_part_set.update(default_dynamic)
            manifest.dynamic_partition_metadata.snapshot_enabled = True
            manifest.dynamic_partition_metadata.vabc_enabled = False

    blobs_path = work_dir / "payload_blobs.tmp"
    payload_path = work_dir / "payload.bin"
    props_path = work_dir / "payload_properties.txt"

    part_sizes: Dict[str, int] = {}
    current_blob_offset = 0

    try:
        with open(blobs_path, "wb") as blob_out:
            with concurrent.futures.ProcessPoolExecutor(max_workers=args.workers) as executor:
                for part_name, orig_img_path in part_files:
                    t0 = time.time()
                    raw_path, is_tmp = ensure_raw_image(orig_img_path, work_dir, args.simg2img)
                    try:
                        raw_size = raw_path.stat().st_size
                        padded_size = align_up(raw_size, block_size)
                        total_blocks = padded_size // block_size
                        part_sizes[part_name] = padded_size

                        pu = manifest.partitions.add()
                        pu.partition_name = part_name

                        part_hasher = hashlib.sha256()
                        max_in_flight = max(args.workers * 2, 4)
                        pending: List[concurrent.futures.Future] = []

                        def flush_one():
                            nonlocal current_blob_offset
                            fut = pending.pop(0)
                            sb, nb, op_type, blob, blob_sha = fut.result()
                            op = pu.operations.add()
                            op.type = op_type
                            ext = op.dst_extents.add()
                            ext.start_block = sb
                            ext.num_blocks = nb
                            if op_type != OP_ZERO and blob is not None and blob_sha is not None:
                                op.data_offset = current_blob_offset
                                op.data_length = len(blob)
                                op.data_sha256_hash = blob_sha
                                blob_out.write(blob)
                                current_blob_offset += len(blob)

                        with open(raw_path, "rb") as img_f:
                            block_cursor = 0
                            while block_cursor < total_blocks:
                                blocks_to_read = min(CHUNK_BLOCKS, total_blocks - block_cursor)
                                bytes_to_read = blocks_to_read * block_size
                                data = img_f.read(bytes_to_read)
                                if len(data) < bytes_to_read:
                                    data += b"\x00" * (bytes_to_read - len(data))
                                part_hasher.update(data)
                                pending.append(
                                    executor.submit(
                                        _compress_chunk,
                                        (block_cursor, blocks_to_read, data, args.compression, args.xz_preset),
                                    )
                                )
                                block_cursor += blocks_to_read
                                if len(pending) >= max_in_flight:
                                    flush_one()

                        while pending:
                            flush_one()

                        pu.new_partition_info.size = padded_size
                        pu.new_partition_info.hash = part_hasher.digest()

                        if vabc_enabled and part_name in dynamic_part_set:
                            # Safe conservative COW size estimate for libsnapshot / snapuserd (Full OTA)
                            pu.estimate_cow_size = align_up(int(padded_size * 1.05) + 4 * 1024 * 1024, block_size)
                            pu.estimate_op_count_max = total_blocks + 1024

                        dt = time.time() - t0
                        print(
                            f"   + {part_name:15s}: {padded_size / (1024*1024):7.2f} MiB "
                            f"({len(pu.operations):4d} ops, {dt:.1f}s)"
                        )
                    finally:
                        if is_tmp and raw_path.exists():
                            raw_path.unlink()

                    if args.remove_input_images and orig_img_path.exists():
                        orig_img_path.unlink()

        # Verify dynamic partition group size constraints
        if manifest.HasField("dynamic_partition_metadata"):
            for group in manifest.dynamic_partition_metadata.groups:
                group_sum = sum(part_sizes.get(pn, 0) for pn in group.partition_names)
                if group.size == 0:
                    # Fallback computed group size with 256 MiB headroom
                    group.size = align_up(group_sum + 256 * 1024 * 1024, 4 * 1024 * 1024)
                print(
                    f"[check] Dynamic group '{group.name}': "
                    f"{group_sum / (1024*1024):.2f} MiB / {group.size / (1024*1024):.2f} MiB"
                )
                if group_sum > group.size:
                    raise RuntimeError(
                        f"LỖI VƯỢT QUÁ GIỚI HẠN GROUP '{group.name}': "
                        f"Tổng phân vùng logic = {group_sum} bytes > giới hạn {group.size} bytes! "
                        f"Hãy bật debloat hoặc giảm dung lượng phân vùng."
                    )

        # Serialize manifest and assemble payload.bin
        manifest_bytes = manifest.SerializeToString()
        header = PAYLOAD_MAGIC + struct.pack(">QQI", 2, len(manifest_bytes), 0)
        metadata_bytes = header + manifest_bytes
        metadata_size = len(metadata_bytes)
        metadata_hash = base64.b64encode(hashlib.sha256(metadata_bytes).digest()).decode("ascii")

        print(f"[build] Ghi payload.bin (manifest={len(manifest_bytes)} bytes, blobs={current_blob_offset / (1024*1024):.2f} MiB)...")
        file_hasher = hashlib.sha256()
        with open(payload_path, "wb") as out_f:
            out_f.write(metadata_bytes)
            file_hasher.update(metadata_bytes)
            with open(blobs_path, "rb") as blob_in:
                while True:
                    buf = blob_in.read(4 * 1024 * 1024)
                    if not buf:
                        break
                    out_f.write(buf)
                    file_hasher.update(buf)
    finally:
        if blobs_path.exists():
            blobs_path.unlink()

    file_size = payload_path.stat().st_size
    file_hash = base64.b64encode(file_hasher.digest()).decode("ascii")

    props_text = (
        f"FILE_HASH={file_hash}\n"
        f"FILE_SIZE={file_size}\n"
        f"METADATA_HASH={metadata_hash}\n"
        f"METADATA_SIZE={metadata_size}\n"
    )
    props_path.write_text(props_text, encoding="utf-8", newline="\n")
    print(f"[build] payload.bin xong: {file_size / (1024*1024):.2f} MiB")
    print(props_text.strip())

    # Pack final OTA ZIP (ZIP_STORED, ZIP64, 4096-byte aligned payload.bin, exact metadata offsets)
    print(f"[build] Đóng gói file ZIP thành phẩm: {output_zip}")
    base_meta = base_info.get("ota_metadata") or {}
    meta_arcname = "META-INF/com/android/metadata"

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        z_payload = _stream_file_into_zip(zf, payload_path, "payload.bin", align=4096)
        z_props = _stream_file_into_zip(zf, props_path, "payload_properties.txt", align=0)

        # Flush current fp before reading actual local header offsets
        zf.fp.flush()  # type: ignore[union-attr]
        payload_data_offset = _read_local_header_data_offset(output_zip, z_payload.header_offset)
        props_data_offset = _read_local_header_data_offset(output_zip, z_props.header_offset)

        meta_header_offset = zf.fp.tell()  # type: ignore[union-attr]
        meta_data_offset = meta_header_offset + 30 + len(meta_arcname.encode("utf-8"))

        # Iteratively converge exact metadata:OFFSET:SIZE self-reference (AOSP ComputePropertyFiles)
        meta_size_guess = 0
        meta_bytes = b""
        for _ in range(5):
            prop_files = (
                f"payload_metadata.bin:{payload_data_offset}:{metadata_size},"
                f"payload.bin:{payload_data_offset}:{file_size},"
                f"payload_properties.txt:{props_data_offset}:{len(props_text.encode('utf-8'))},"
                f"metadata:{meta_data_offset}:{meta_size_guess}"
            )
            meta_text = build_ota_metadata_text(
                base_meta=base_meta,
                device=args.device,
                hyperos_version=args.hyperos_version,
                post_build=args.post_build or "",
                post_sdk=args.post_sdk or "",
                post_security_patch=args.post_security_patch or "",
                timestamp=now_ts,
                prop_files=prop_files,
            )
            meta_bytes = meta_text.encode("utf-8")
            if len(meta_bytes) == meta_size_guess:
                break
            meta_size_guess = len(meta_bytes)

        z_meta = zipfile.ZipInfo(filename=meta_arcname, date_time=(2009, 1, 1, 0, 0, 0))
        z_meta.compress_type = zipfile.ZIP_STORED
        zf.writestr(z_meta, meta_bytes)

    # Self-verify byte offsets and 4096-byte alignment in the final ZIP
    with zipfile.ZipFile(output_zip, "r") as zf:
        zp = zf.getinfo("payload.bin")
        zpr = zf.getinfo("payload_properties.txt")
        zm = zf.getinfo(meta_arcname)
        actual_p_off = _read_local_header_data_offset(output_zip, zp.header_offset)
        actual_pr_off = _read_local_header_data_offset(output_zip, zpr.header_offset)
        actual_m_off = _read_local_header_data_offset(output_zip, zm.header_offset)

    with open(output_zip, "rb") as raw_zf:
        raw_zf.seek(actual_p_off)
        assert raw_zf.read(4) == PAYLOAD_MAGIC, "ZIP payload.bin offset verification failed!"
        raw_zf.seek(actual_pr_off)
        assert raw_zf.read(len(props_text.encode("utf-8"))) == props_text.encode("utf-8"), (
            "ZIP payload_properties.txt offset verification failed!"
        )
        raw_zf.seek(actual_m_off)
        assert raw_zf.read(len(meta_bytes)) == meta_bytes, (
            "ZIP metadata offset verification failed!"
        )

    assert actual_p_off % 4096 == 0, f"payload.bin offset {actual_p_off} is not 4096-byte aligned!"
    print(f"[verify] ZIP OK! payload.bin offset={actual_p_off} (4096-aligned), metadata offset={actual_m_off}")

    if args.save_properties:
        Path(args.save_properties).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(props_path, args.save_properties)

    if args.remove_temp_payload:
        for p in (payload_path, props_path):
            if p.exists():
                p.unlink()


def main():
    parser = argparse.ArgumentParser(description="Android A/B OTA payload.bin & ZIP builder")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="Inspect Base/Port ROM ZIP or payload.bin")
    p_ins.add_argument("--input", required=True)
    p_ins.add_argument("--proto-dir", required=True)
    p_ins.add_argument("--out-json", required=True)
    p_ins.set_defaults(func=cmd_inspect)

    p_vb = sub.add_parser("patch-vbmeta", help="Patch AVB vbmeta flags |= 3 (disable verity & verification)")
    p_vb.add_argument("--input", required=True)
    p_vb.add_argument("--output", required=True)
    p_vb.set_defaults(func=cmd_patch_vbmeta)

    p_bld = sub.add_parser("build", help="Generate payload.bin, payload_properties.txt, and OTA ZIP")
    p_bld.add_argument("--proto-dir", required=True)
    p_bld.add_argument("--base-info", default="")
    p_bld.add_argument("--images-dir", required=True)
    p_bld.add_argument("--partitions", default="")
    p_bld.add_argument("--output-zip", required=True)
    p_bld.add_argument("--work-dir", required=True)
    p_bld.add_argument("--simg2img", default="")
    p_bld.add_argument("--hyperos-version", default="HyperOS")
    p_bld.add_argument("--device", default="lucky08")
    p_bld.add_argument("--post-build", default="")
    p_bld.add_argument("--post-sdk", default="")
    p_bld.add_argument("--post-security-patch", default="")
    p_bld.add_argument("--compression", choices=["xz", "bz2", "none"], default="xz")
    p_bld.add_argument("--xz-preset", type=int, default=2)
    p_bld.add_argument("--workers", type=int, default=max(1, os.cpu_count() or 2))
    p_bld.add_argument("--remove-input-images", action="store_true")
    p_bld.add_argument("--remove-temp-payload", action="store_true")
    p_bld.add_argument("--save-properties", default="")
    p_bld.set_defaults(func=cmd_build)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
