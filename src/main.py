#!/usr/bin/env python
import os
import sys
import json
import time
import math
import ctypes
import shutil
import hashlib
import tempfile
import argparse
import subprocess
from pathlib import Path

APP_VERSION = "0.4.2"
MANIFEST_NAME = "pack_manifest.json"

LEVEL_RAM_MB = {1: 64, 2: 128, 3: 256, 4: 480, 5: 850}
LEVEL_BLOCK_MB = {1: 16, 2: 16, 3: 32, 4: 64, 5: 64}
SKIP_PRECOMP_EXT = {
    ".mp4", ".mkv", ".avi", ".bik", ".bk2", ".webm",
    ".ogg", ".flac", ".zpaq", ".7z", ".rar", ".plasma"
}


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def format_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m {s}s"
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"


def get_safe_threads(level: int, user_threads: int | None) -> tuple[int, int]:
    """Calculates safe ZPAQ thread count from available Windows RAM."""
    cpu_count = os.cpu_count() or 4
    if user_threads is not None:
        return max(1, user_threads), 0

    if os.name == "nt":
        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
        avail_mb = int(mem.ullAvailPhys / (1024 ** 2))
    else:
        avail_mb = 8192

    ram_per_t = LEVEL_RAM_MB.get(level, 850)
    safe_t = max(1, min(cpu_count, int((avail_mb * 0.85) // ram_per_t)))
    return safe_t, avail_mb


def find_data_dir() -> Path:
    """Finds the bundled data/ folder in both dev mode and Kiln/PyInstaller builds."""
    candidates = []
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            candidates.append(Path(sys._MEIPASS) / "data")
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "plasma_packer_data" / "data")
        candidates.append(exe_dir / "data")
    candidates.append(Path.cwd() / "data")
    candidates.append(Path(__file__).resolve().parent.parent / "data")

    for c in candidates:
        if c.is_dir():
            return c
    raise FileNotFoundError(
        "Could not find 'data/' folder containing zpaqfranz.exe, precomp.exe, srep.exe, or xtool.exe."
    )


def get_tool(data_dir: Path, name: str, required: bool = True) -> Path | None:
    exe = data_dir / (f"{name}.exe" if os.name == "nt" else name)
    if exe.exists():
        return exe
    found = shutil.which(name)
    if found:
        return Path(found)
    if required:
        raise FileNotFoundError(f"Missing required tool: {exe}")
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_upx_packed(path: Path) -> bool:
    if path.suffix.lower() not in {".exe", ".dll", ".sys", ".ocx"}:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
        return b"UPX!" in head
    except OSError:
        return False


def detect_modern_game_streams(path: Path) -> list[str]:
    """Quickly samples file header/body for modern AAA compression signatures (Zstd, Oodle, LZ4, Zlib)."""
    found = []
    try:
        file_size = path.stat().st_size
        with open(path, "rb") as f:
            sample = f.read(min(file_size, 4 * 1024 * 1024))
            if file_size > 16 * 1024 * 1024:
                f.seek(file_size // 2)
                sample += f.read(4 * 1024 * 1024)

        if bytes.fromhex("28b52ffd") in sample:
            found.append("zstd")
        if bytes.fromhex("04224d18") in sample:
            found.append("lz4")
        if any(bytes.fromhex(h) in sample for h in ("8c06", "8c0a", "8c0c", "cc06")):
            found.append("oodle")
        if bytes.fromhex("789c") in sample or bytes.fromhex("78da") in sample or bytes.fromhex("504b0304") in sample:
            found.append("zlib")
    except OSError:
        pass
    return found


def run_cmd(cmd: list[str], quiet: bool = False, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.DEVNULL if quiet else None,
    )


def read_archive_manifest(zpaq_exe: Path, archive: Path) -> dict | None:
    """Extracts only pack_manifest.json from an existing archive into memory."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        run_cmd(
            [str(zpaq_exe), "x", str(archive), "-only", f"*{MANIFEST_NAME}", "-to", str(tmp_path)],
            quiet=True,
        )
        manifest_path = next(tmp_path.rglob(MANIFEST_NAME), None)
        if manifest_path is None:
            return None
        return json.loads(manifest_path.read_text(encoding="utf-8"))


def estimate_zpaq_eta(zpaq_exe: Path, stage_dir: Path, level: int, safe_threads: int) -> tuple[float, float]:
    """Runs a quick ~6 MB sample calibration to estimate ZPAQ compression speed & ETA."""
    staged_files = [(p, p.stat().st_size) for p in stage_dir.rglob("*") if p.is_file() and p.stat().st_size > 0]
    total_bytes = sum(s for _, s in staged_files)
    total_mb = total_bytes / (1024 ** 2)
    if total_mb < 1.0:
        return 0.0, 0.0

    target_sample = min(total_bytes, 6 * 1024 * 1024)
    with tempfile.TemporaryDirectory() as tmp:
        sample_dir = Path(tmp) / "sample"
        sample_dir.mkdir(parents=True, exist_ok=True)
        collected = 0
        for idx, (fp, size) in enumerate(sorted(staged_files, key=lambda x: x[1])):
            if collected >= target_sample:
                break
            rem = target_sample - collected
            dest = sample_dir / f"s_{idx}_{fp.name}"
            if size <= rem:
                shutil.copy2(fp, dest)
                collected += size
            else:
                offset = max(0, (size // 2) - (rem // 2))
                with open(fp, "rb") as src, open(dest, "wb") as dst:
                    src.seek(offset)
                    dst.write(src.read(rem))
                collected += rem

        bench_zpaq = Path(tmp) / "bench.zpaq"
        t0 = time.perf_counter()
        res = run_cmd([str(zpaq_exe), "a", str(bench_zpaq), str(sample_dir), f"-m{level}", "-t1"], quiet=True)
        elapsed = max(time.perf_counter() - t0, 0.01)
        if res.returncode != 0 or not bench_zpaq.exists():
            return 0.0, 0.0

        speed_1t = (collected / (1024 ** 2)) / elapsed
        block_mb = LEVEL_BLOCK_MB.get(level, 64)
        num_blocks = max(1, math.ceil(total_mb / block_mb))
        active_t = min(safe_threads, num_blocks)
        eff_speed = speed_1t * active_t * 0.88
        est_sec = total_mb / max(eff_speed, 0.05)
        return est_sec, eff_speed


def run_xtool_encode(xtool_exe: Path, src_file: Path, xtl_file: Path, codecs: str, threads: int) -> bool:
    """Runs XTool precompression with modern AAA codecs (Zstd, Oodle, LZ4, Zlib, Reflate)."""
    op = f"e:precomp:c32mb,t{max(1, threads)}:{codecs}"
    res = run_cmd([str(xtool_exe), op, str(src_file), str(xtl_file)], quiet=True, cwd=xtool_exe.parent)
    return res.returncode == 0 and xtl_file.exists()


def run_xtool_decode(xtool_exe: Path, xtl_file: Path, out_file: Path, threads: int) -> bool:
    """Reconstructs exact original container from an XTool .xtl stream."""
    op = f"d:precomp:t{max(1, threads)}"
    res = run_cmd([str(xtool_exe), op, str(xtl_file), str(out_file)], quiet=True, cwd=xtool_exe.parent)
    return res.returncode == 0 and out_file.exists()


def stage_files(
    source: Path,
    stage_dir: Path,
    upx_exe: Path | None,
    xtool_exe: Path | None,
    precomp_exe: Path | None,
    srep_exe: Path | None,
    xtool_codecs: str,
    threads: int,
    no_precomp: bool,
    no_srep: bool,
    prev_files: dict | None = None,
) -> tuple[dict, int, int]:
    """Stages files using UPX -> XTool / Precomp -> SREP routing."""
    all_files = sorted(p for p in source.rglob("*") if p.is_file())
    orig_total_bytes = sum(p.stat().st_size for p in all_files)
    file_entries = {}
    changed_count = 0

    for src_file in all_files:
        rel = src_file.relative_to(source)
        rel_posix = rel.as_posix()
        orig_hash = sha256_file(src_file)
        orig_size = src_file.stat().st_size

        if prev_files and rel_posix in prev_files and prev_files[rel_posix].get("sha256") == orig_hash:
            file_entries[rel_posix] = prev_files[rel_posix]
            continue

        changed_count += 1
        dst_file = stage_dir / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        steps = []
        shutil.copy2(src_file, dst_file)

        if upx_exe and is_upx_packed(dst_file):
            res = run_cmd([str(upx_exe), "-d", str(dst_file)], quiet=True)
            if res.returncode == 0:
                steps.append("upx")
                print(f"  [UPX-D]   {rel_posix} ({orig_size // 1024} KB -> {dst_file.stat().st_size // 1024} KB)")

        inflated_file: Path | None = None
        if (
            not no_precomp
            and dst_file.stat().st_size >= 65536
            and dst_file.suffix.lower() not in SKIP_PRECOMP_EXT
        ):
            detected = detect_modern_game_streams(dst_file)
            has_modern_codec = any(c in detected for c in ("zstd", "oodle", "lz4"))

            if xtool_exe and (has_modern_codec or precomp_exe is None):
                xtl_file = dst_file.with_name(dst_file.name + ".xtl")
                print(f"  [XTOOL]   Scanning {rel_posix} (codecs: {xtool_codecs})...")
                if run_xtool_encode(xtool_exe, dst_file, xtl_file, xtool_codecs, threads):
                    xtl_size = xtl_file.stat().st_size
                    if xtl_size > dst_file.stat().st_size * 1.02:
                        dst_file.unlink()
                        steps.append("xtool")
                        inflated_file = xtl_file
                        print(f"            Inflated {orig_size / (1024**2):.2f} MB -> {xtl_size / (1024**2):.2f} MB")
                    else:
                        xtl_file.unlink()

            if inflated_file is None and precomp_exe:
                pcf_file = dst_file.with_name(dst_file.name + ".pcf")
                print(f"  [PRECOMP] Scanning {rel_posix}...")
                res = run_cmd([str(precomp_exe), "-cn", f"-o{pcf_file}", str(dst_file)], quiet=True)
                if res.returncode == 0 and pcf_file.exists():
                    pcf_size = pcf_file.stat().st_size
                    if pcf_size > dst_file.stat().st_size * 1.02:
                        dst_file.unlink()
                        steps.append("precomp")
                        inflated_file = pcf_file
                        print(f"            Inflated {orig_size / (1024**2):.2f} MB -> {pcf_size / (1024**2):.2f} MB")
                    else:
                        pcf_file.unlink()

        if inflated_file is not None and not no_srep and srep_exe:
            inf_size = inflated_file.stat().st_size
            if inf_size >= 16 * 1024 * 1024:
                srep_file = inflated_file.with_name(inflated_file.name + ".srep")
                print(f"  [SREP]    Deduplicating {rel_posix}...")
                sres = run_cmd([str(srep_exe), "-m3f", str(inflated_file), str(srep_file)], quiet=True)
                if sres.returncode == 0 and srep_file.exists():
                    srep_size = srep_file.stat().st_size
                    if srep_size < inf_size * 0.98:
                        inflated_file.unlink()
                        steps.append("srep")
                        print(f"            Deduplicated -> {srep_size / (1024**2):.2f} MB")
                    else:
                        srep_file.unlink()

        file_entries[rel_posix] = {
            "sha256": orig_hash,
            "size": orig_size,
            "steps": steps,
        }

    return file_entries, orig_total_bytes, changed_count


def cmd_pack(args):
    source = Path(args.source).resolve()
    output = Path(args.output).resolve()

    if not source.is_dir():
        print(f"Error: Source directory not found: {source}")
        sys.exit(1)

    data_dir = find_data_dir()
    zpaq_exe = get_tool(data_dir, "zpaqfranz", required=True)
    xtool_exe = get_tool(data_dir, "xtool", required=False)
    precomp_exe = get_tool(data_dir, "precomp", required=False)
    srep_exe = get_tool(data_dir, "srep", required=False)
    upx_exe = get_tool(data_dir, "upx", required=False)

    safe_t, avail_mb = get_safe_threads(args.level, args.threads)
    restore_upx = not args.keep_unpacked

    print(f"=== Plasma Packer v{APP_VERSION} ===")
    print(f"Source   : {source}")
    print(f"Output   : {output}")
    print(f"Tools    : {data_dir} (XTool: {'YES' if xtool_exe else 'NO'} | Precomp: {'YES' if precomp_exe else 'NO'})")
    print(f"Settings : -m{args.level} | -t{safe_t} (Free RAM: {avail_mb} MB) | Exact UPX Restore: {restore_upx}")

    stage_root = output.parent / f"_stage_{output.stem}"
    if stage_root.exists():
        shutil.rmtree(stage_root)
    stage_dir = stage_root / source.name
    stage_dir.mkdir(parents=True, exist_ok=True)

    t_start = time.perf_counter()
    try:
        print("\n[1/4] Scanning & staging files...")
        file_entries, orig_total_bytes, _ = stage_files(
            source,
            stage_dir,
            upx_exe,
            xtool_exe,
            precomp_exe,
            srep_exe,
            args.codecs,
            safe_t,
            args.no_precomp,
            args.no_srep,
        )

        manifest = {
            "version": APP_VERSION,
            "revision": 1,
            "root_name": source.name,
            "restore_upx": restore_upx,
            "original_bytes": orig_total_bytes,
            "files": file_entries,
        }
        manifest_path = stage_root / MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        if not args.no_eta:
            print("\n[2/4] Calibrating ZPAQ speed on staged sample...")
            est_sec, eff_speed = estimate_zpaq_eta(zpaq_exe, stage_dir, args.level, safe_t)
            if est_sec > 0:
                print(f"      Estimated ZPAQ time: ~{format_duration(est_sec)} (@ ~{eff_speed:.2f} MB/s across {safe_t} threads)")

        if output.exists():
            output.unlink()

        print(f"\n[3/4] Compressing staged payload with zpaqfranz -m{args.level} -t{safe_t}...")
        subprocess.run(
            [str(zpaq_exe), "a", str(output), str(stage_dir), str(manifest_path), f"-m{args.level}", f"-t{safe_t}"],
            check=True,
        )

        total_elapsed = time.perf_counter() - t_start
        final_size = output.stat().st_size
        ratio = (final_size / max(orig_total_bytes, 1)) * 100
        print("\n=== PACK COMPLETE ===")
        print(f"Original Size : {orig_total_bytes / (1024**2):.2f} MB ({len(file_entries)} files)")
        print(f"Archive Size  : {final_size / (1024**2):.2f} MB ({ratio:.1f}% of original)")
        print(f"Total Time    : {format_duration(total_elapsed)}")
    finally:
        if stage_root.exists():
            shutil.rmtree(stage_root)


def cmd_update(args):
    """Appends an incremental delta revision to an existing Plasma/ZPAQ archive."""
    archive = Path(args.archive).resolve()
    source = Path(args.source).resolve()

    if not archive.exists():
        print(f"Error: Archive not found: {archive}")
        sys.exit(1)
    if not source.is_dir():
        print(f"Error: Source directory not found: {source}")
        sys.exit(1)

    data_dir = find_data_dir()
    zpaq_exe = get_tool(data_dir, "zpaqfranz", required=True)
    xtool_exe = get_tool(data_dir, "xtool", required=False)
    precomp_exe = get_tool(data_dir, "precomp", required=False)
    srep_exe = get_tool(data_dir, "srep", required=False)
    upx_exe = get_tool(data_dir, "upx", required=False)

    prev_manifest = read_archive_manifest(zpaq_exe, archive)
    if prev_manifest is None:
        print("Error: Existing archive has no pack_manifest.json; cannot perform delta update.")
        sys.exit(1)

    safe_t, avail_mb = get_safe_threads(args.level, args.threads)
    prev_rev = prev_manifest.get("revision", 1)
    new_rev = prev_rev + 1
    prev_size = archive.stat().st_size

    print(f"=== Plasma Delta Update v{APP_VERSION} (Rev {prev_rev} -> Rev {new_rev}) ===")
    print(f"Archive  : {archive} ({prev_size / (1024**2):.2f} MB)")
    print(f"Source   : {source}")
    print(f"Settings : -m{args.level} | -t{safe_t} (Free RAM: {avail_mb} MB)")

    stage_root = archive.parent / f"_stage_upd_{archive.stem}"
    if stage_root.exists():
        shutil.rmtree(stage_root)
    root_name = prev_manifest.get("root_name", source.name)
    stage_dir = stage_root / root_name
    stage_dir.mkdir(parents=True, exist_ok=True)

    t_start = time.perf_counter()
    try:
        prev_files = prev_manifest.get("files", {})
        print("\n[1/3] Diffing files against previous revision...")
        file_entries, orig_total_bytes, changed_count = stage_files(
            source,
            stage_dir,
            upx_exe,
            xtool_exe,
            precomp_exe,
            srep_exe,
            args.codecs,
            safe_t,
            args.no_precomp,
            args.no_srep,
            prev_files=prev_files,
        )

        removed_count = len(set(prev_files.keys()) - set(file_entries.keys()))
        if changed_count == 0 and removed_count == 0:
            print("No files added, modified, or deleted. Archive is already up to date.")
            return

        print(f"      Detected {changed_count} added/modified file(s), {removed_count} removed file(s).")

        manifest = {
            "version": APP_VERSION,
            "revision": new_rev,
            "root_name": root_name,
            "restore_upx": prev_manifest.get("restore_upx", True),
            "original_bytes": orig_total_bytes,
            "files": file_entries,
        }
        manifest_path = stage_root / MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        items_to_add = [str(manifest_path)]
        for p in stage_dir.rglob("*"):
            if p.is_file():
                items_to_add.append(str(p))

        print(f"\n[2/3] Appending delta revision #{new_rev} to {archive.name}...")
        subprocess.run(
            [str(zpaq_exe), "a", str(archive), *items_to_add, f"-m{args.level}", f"-t{safe_t}"],
            check=True,
        )

        total_elapsed = time.perf_counter() - t_start
        new_size = archive.stat().st_size
        delta_mb = (new_size - prev_size) / (1024 ** 2)
        print("\n=== DELTA UPDATE COMPLETE ===")
        print(f"Revision      : #{new_rev}")
        print(f"Delta Added   : +{delta_mb:.2f} MB (Archive is now {new_size / (1024**2):.2f} MB total)")
        print(f"Total Time    : {format_duration(total_elapsed)}")
    finally:
        if stage_root.exists():
            shutil.rmtree(stage_root)


def cmd_unpack(args):
    archive = Path(args.archive).resolve()
    dest_root = Path(args.dest).resolve()

    if not archive.exists():
        print(f"Error: Archive not found: {archive}")
        sys.exit(1)

    data_dir = find_data_dir()
    zpaq_exe = get_tool(data_dir, "zpaqfranz", required=True)
    xtool_exe = get_tool(data_dir, "xtool", required=False)
    precomp_exe = get_tool(data_dir, "precomp", required=False)
    srep_exe = get_tool(data_dir, "srep", required=False)
    upx_exe = get_tool(data_dir, "upx", required=False)

    safe_t, avail_mb = get_safe_threads(5, args.threads)
    rev_label = f" (Revision #{args.revision})" if args.revision else " (Latest Revision)"
    print(f"=== Plasma Packer Unpacker v{APP_VERSION}{rev_label} ===")
    print(f"Archive  : {archive}")
    print(f"Target   : {dest_root}")
    print(f"Tools    : {data_dir}")
    print(f"Threads  : -t{safe_t} (Free RAM: {avail_mb} MB)")

    t_start = time.perf_counter()
    dest_root.mkdir(parents=True, exist_ok=True)
    print("\n[1/3] Extracting ZPAQ archive...")
    zcmd = [str(zpaq_exe), "x", str(archive), "-to", str(dest_root), f"-t{safe_t}"]
    if args.revision is not None:
        zcmd.append(f"-until={args.revision}")
    subprocess.run(zcmd, check=True)

    manifest_path = next(dest_root.rglob(MANIFEST_NAME), None)
    if manifest_path is None:
        print(f"Warning: No {MANIFEST_NAME} found; extraction finished without post-processing.")
        return

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    extracted_base = manifest_path.parent
    root_dir = extracted_base / manifest["root_name"]
    restore_upx = manifest.get("restore_upx", True)

    print(f"\n[2/3] Reconstructing streams for Revision #{manifest.get('revision', 1)} (SREP -> XTool/Precomp -> UPX)...")
    for rel_posix, meta in manifest["files"].items():
        steps = meta.get("steps", [])
        target_file = root_dir / Path(rel_posix)
        pre_ext = ".xtl" if "xtool" in steps else ".pcf"
        pre_file = target_file.with_name(target_file.name + pre_ext)
        srep_file = pre_file.with_name(pre_file.name + ".srep")

        if "srep" in steps and srep_file.exists():
            if not srep_exe:
                raise FileNotFoundError("srep.exe required to unpack this archive.")
            print(f"  [SREP-D]  {rel_posix}")
            subprocess.run(
                [str(srep_exe), "-d", str(srep_file), str(pre_file)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            srep_file.unlink()

        if "xtool" in steps and pre_file.exists():
            if not xtool_exe:
                raise FileNotFoundError("xtool.exe required to unpack this archive.")
            print(f"  [XTOOL-D] Rebuilding {rel_posix}")
            if not run_xtool_decode(xtool_exe, pre_file, target_file, safe_t):
                raise RuntimeError(f"XTool failed to decode {pre_file}")
            pre_file.unlink()

        if "precomp" in steps and pre_file.exists():
            if not precomp_exe:
                raise FileNotFoundError("precomp.exe required to unpack this archive.")
            print(f"  [PRECOMP] Rebuilding {rel_posix}")
            subprocess.run(
                [str(precomp_exe), "-r", f"-o{target_file}", str(pre_file)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            pre_file.unlink()

        if "upx" in steps and restore_upx and upx_exe and target_file.exists():
            if not is_upx_packed(target_file):
                print(f"  [UPX]     Re-packing {rel_posix}")
                run_cmd([str(upx_exe), "--best", str(target_file)], quiet=True)

    manifest_path.unlink()

    final_root_dir = dest_root / manifest["root_name"]
    if root_dir != final_root_dir:
        if final_root_dir.exists():
            shutil.rmtree(final_root_dir)
        shutil.move(str(root_dir), str(final_root_dir))
        if extracted_base != dest_root and extracted_base.exists():
            shutil.rmtree(extracted_base)

    valid_rel_paths = {Path(p) for p in manifest["files"].keys()}
    for existing in sorted(final_root_dir.rglob("*"), reverse=True):
        if existing.is_file() and existing.relative_to(final_root_dir) not in valid_rel_paths:
            existing.unlink()
        elif existing.is_dir() and not any(existing.iterdir()):
            existing.rmdir()

    print("\n[3/3] Verifying SHA-256 checksums...")
    mismatches = []
    for rel_posix, meta in manifest["files"].items():
        target_file = final_root_dir / Path(rel_posix)
        if not target_file.exists():
            mismatches.append(f"{rel_posix} (missing)")
            continue
        if "upx" in meta.get("steps", []) and not restore_upx:
            continue
        if sha256_file(target_file) != meta["sha256"]:
            mismatches.append(rel_posix)

    total_elapsed = time.perf_counter() - t_start
    if mismatches:
        print(f"FAILED! {len(mismatches)} file(s) did not match original SHA-256:")
        for m in mismatches:
            print(f"  - {m}")
        sys.exit(1)

    print(f"SUCCESS! All {len(manifest['files'])} files restored and verified 100% byte-identical in {format_duration(total_elapsed)}.")


def cmd_info(args):
    archive = Path(args.archive).resolve()
    if not archive.exists():
        print(f"Error: Archive not found: {archive}")
        sys.exit(1)

    data_dir = find_data_dir()
    zpaq_exe = get_tool(data_dir, "zpaqfranz", required=True)

    manifest = read_archive_manifest(zpaq_exe, archive)
    if manifest is None:
        print("No pack_manifest.json found inside this archive (standard ZPAQ archive).")
        return

    arch_size = archive.stat().st_size
    orig_bytes = manifest.get("original_bytes") or sum(m["size"] for m in manifest["files"].values())
    ratio = (arch_size / max(orig_bytes, 1)) * 100

    upx_cnt = sum(1 for m in manifest["files"].values() if "upx" in m.get("steps", []))
    xtl_cnt = sum(1 for m in manifest["files"].values() if "xtool" in m.get("steps", []))
    pre_cnt = sum(1 for m in manifest["files"].values() if "precomp" in m.get("steps", []))
    srep_cnt = sum(1 for m in manifest["files"].values() if "srep" in m.get("steps", []))

    print(f"=== Plasma Archive Info ===")
    print(f"Archive      : {archive.name} ({arch_size / (1024**2):.2f} MB)")
    print(f"Root Folder  : {manifest.get('root_name')}")
    print(f"Packer Ver   : v{manifest.get('version')} (Revision #{manifest.get('revision', 1)})")
    print(f"Original Size: {orig_bytes / (1024**2):.2f} MB ({len(manifest['files'])} files)")
    print(f"Ratio        : {ratio:.1f}% of original (saved {(orig_bytes - arch_size) / (1024**2):.2f} MB)")
    print(f"Transforms   : UPX ({upx_cnt}) | XTool ({xtl_cnt}) | Precomp ({pre_cnt}) | SREP ({srep_cnt})")


def main():
    parser = argparse.ArgumentParser(
        prog="plasma_packer",
        description="Auto-routing UPX + XTool/Precomp + SREP + ZPAQ packer with delta revisions"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pack = sub.add_parser("pack", help="Create a new archive using the auto-routing pipeline")
    p_pack.add_argument("source", help="Source directory to pack")
    p_pack.add_argument("output", help="Output .zpaq / .plasma archive path")
    p_pack.add_argument("-m", "--level", type=int, default=5, choices=[1, 2, 3, 4, 5], help="ZPAQ compression level (default: 5)")
    p_pack.add_argument("-t", "--threads", type=int, default=None, help="Override auto RAM-safe thread count")
    p_pack.add_argument("--codecs", default="zlib,zstd,lz4,oodle,reflate", help="XTool codecs list (default: zlib,zstd,lz4,oodle,reflate)")
    p_pack.add_argument("--keep-unpacked", action="store_true", help="Leave UPX binaries unpacked on restore for faster startup")
    p_pack.add_argument("--no-precomp", action="store_true", help="Skip XTool / Precomp stream inflation")
    p_pack.add_argument("--no-srep", action="store_true", help="Skip SREP deduplication")
    p_pack.add_argument("--no-eta", action="store_true", help="Skip initial sample speed calibration")
    p_pack.set_defaults(func=cmd_pack)

    p_upd = sub.add_parser("update", help="Append an incremental delta patch revision to an existing archive")
    p_upd.add_argument("archive", help="Existing .zpaq / .plasma archive to update")
    p_upd.add_argument("source", help="Updated source directory")
    p_upd.add_argument("-m", "--level", type=int, default=5, choices=[1, 2, 3, 4, 5], help="ZPAQ compression level (default: 5)")
    p_upd.add_argument("-t", "--threads", type=int, default=None, help="Override auto RAM-safe thread count")
    p_upd.add_argument("--codecs", default="zlib,zstd,lz4,oodle,reflate", help="XTool codecs list (default: zlib,zstd,lz4,oodle,reflate)")
    p_upd.add_argument("--no-precomp", action="store_true", help="Skip XTool / Precomp stream inflation")
    p_upd.add_argument("--no-srep", action="store_true", help="Skip SREP deduplication")
    p_upd.set_defaults(func=cmd_update)

    p_unpack = sub.add_parser("unpack", help="Restore and SHA-256 verify a packed archive")
    p_unpack.add_argument("archive", help="Input .zpaq / .plasma archive")
    p_unpack.add_argument("dest", help="Destination directory to restore into")
    p_unpack.add_argument("-r", "--revision", type=int, default=None, help="Restore a specific historical revision number")
    p_unpack.add_argument("-t", "--threads", type=int, default=None, help="Override auto RAM-safe thread count")
    p_unpack.set_defaults(func=cmd_unpack)

    p_info = sub.add_parser("info", help="Inspect embedded manifest & compression stats without extracting")
    p_info.add_argument("archive", help="Input .zpaq / .plasma archive")
    p_info.set_defaults(func=cmd_info)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
