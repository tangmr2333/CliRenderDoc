#!/usr/bin/env python3
"""
setup.py - Bootstrap all vendor binaries for CliRenderDoc.

Performs the following steps:
  1. Downloads RenderDoc 1.14 from the official release URL
  2. Extracts the APK and pulls the stock Vulkan layer .so
  3. Applies binary patches (opaque address NOP) to produce patched .so and .dll
  4. Builds the native ARM64 trigger binary (requires Android NDK)

Usage:
    python setup.py              # Run all steps
    python setup.py --skip-ndk   # Skip NDK build (step 4)
    python setup.py --force      # Re-download even if files exist

Requirements:
    - Python 3.6+
    - Internet connection (for download)
    - 7z or unzip in PATH (for extraction)
    - Android NDK r21+ with aarch64-linux-android21-clang in PATH (for step 4)
"""

import sys
import os
import struct
import shutil
import subprocess
import zipfile
import argparse
import hashlib
from pathlib import Path
from urllib.request import urlretrieve
from urllib.error import URLError

# ════════════════════════════════════════════════════════════════════════════
#  Configuration
# ════════════════════════════════════════════════════════════════════════════

PROJECT_ROOT = Path(__file__).resolve().parent

VENDOR_DIR = PROJECT_ROOT / "vendor" / "renderdoc"
BIN_DIR = PROJECT_ROOT / "bin" / "android"
SRC_DIR = PROJECT_ROOT / "src"

# RenderDoc 1.14 official release
RENDERDOC_VERSION = "1.14"
RENDERDOC_ZIP_URL = "https://renderdoc.org/stable/1.14/RenderDoc_1.14_64.zip"
RENDERDOC_ZIP_NAME = f"RenderDoc_{RENDERDOC_VERSION}_64.zip"
RENDERDOC_ZIP_SHA256 = None  # Set if known for integrity check

# Paths within the extracted zip
RENDERDOC_INSTALL_DIR = VENDOR_DIR / "rdoc114" / f"RenderDoc_{RENDERDOC_VERSION}_64"
RENDERDOC_APK_REL = Path("plugins") / "android" / "org.renderdoc.renderdoccmd.arm64.apk"
RENDERDOC_DLL_REL = Path("renderdoc.dll")

# Output files
STOCK_SO = VENDOR_DIR / "libVkLayer_GLES_RenderDoc.so"
PATCHED_SO = VENDOR_DIR / "libVkLayer_GLES_RenderDoc_patched.so"
PATCHED_DLL = VENDOR_DIR / "renderdoc_patched.dll"

# NDK compiler
NDK_CC = "aarch64-linux-android21-clang"


# ════════════════════════════════════════════════════════════════════════════
#  Utilities
# ════════════════════════════════════════════════════════════════════════════

class SetupError(Exception):
    pass


def log(msg, *args):
    print(f"  [setup] {msg}" % args if args else f"  [setup] {msg}")


def log_step(n, title):
    print(f"\n{'=' * 70}")
    print(f"  Step {n}: {title}")
    print(f"{'=' * 70}")


def download_file(url, dest, desc="file"):
    """Download a file with progress indication."""
    if dest.exists():
        log(f"Already exists: {dest.name}")
        return

    log(f"Downloading {desc}...")
    log(f"  URL: {url}")
    log(f"  Dest: {dest}")

    def progress(block_num, block_size, total_size):
        downloaded = block_num * block_size
        if total_size > 0:
            pct = min(100, downloaded * 100 // total_size)
            mb = downloaded / (1024 * 1024)
            total_mb = total_size / (1024 * 1024)
            print(f"\r  [{pct:3d}%] {mb:.1f} / {total_mb:.1f} MB", end="", flush=True)

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        urlretrieve(url, str(dest), reporthook=progress)
        print()  # newline after progress
        log(f"Downloaded: {dest.name} ({dest.stat().st_size / 1024 / 1024:.1f} MB)")
    except URLError as e:
        raise SetupError(f"Download failed: {e}")


def find_in_zip(zf, suffix):
    """Find a file in a zip by suffix."""
    for name in zf.namelist():
        if name.endswith(suffix):
            return name
    return None


# ════════════════════════════════════════════════════════════════════════════
#  Step 1: Download RenderDoc
# ════════════════════════════════════════════════════════════════════════════

def step1_download(force=False):
    log_step(1, "Download RenderDoc")

    zip_path = VENDOR_DIR / RENDERDOC_ZIP_NAME

    if force and zip_path.exists():
        zip_path.unlink()

    download_file(RENDERDOC_ZIP_URL, zip_path, f"RenderDoc {RENDERDOC_VERSION}")

    # Verify integrity if hash is known
    if RENDERDOC_ZIP_SHA256:
        log("Verifying SHA256...")
        h = hashlib.sha256()
        with open(zip_path, "rb") as f:
            while chunk := f.read(8192):
                h.update(chunk)
        if h.hexdigest() != RENDERDOC_ZIP_SHA256:
            raise SetupError(f"SHA256 mismatch! Expected {RENDERDOC_ZIP_SHA256}, got {h.hexdigest()}")
        log("SHA256 OK")

    return zip_path


# ════════════════════════════════════════════════════════════════════════════
#  Step 2: Extract APK and stock Vulkan layer .so
# ════════════════════════════════════════════════════════════════════════════

def step2_extract(zip_path):
    log_step(2, "Extract APK and Vulkan layer .so")

    extract_dir = VENDOR_DIR / "rdoc114"

    # Extract the main zip if not already done
    if not extract_dir.exists() or not any(extract_dir.iterdir()):
        log(f"Extracting {zip_path.name}...")
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, 'r') as zf:
            zf.extractall(extract_dir)
        log(f"Extracted to {extract_dir}")
    else:
        log(f"Already extracted: {extract_dir}")

    # Locate the APK
    apk_path = None
    for candidate in [
        RENDERDOC_INSTALL_DIR / RENDERDOC_APK_REL,
        extract_dir / RENDERDOC_APK_REL,
    ]:
        if candidate.exists():
            apk_path = candidate
            break

    # Search recursively if not found at expected path
    if not apk_path:
        for p in extract_dir.rglob("org.renderdoc.renderdoccmd.arm64.apk"):
            apk_path = p
            break

    if not apk_path:
        raise SetupError(
            f"Could not find arm64 APK in {extract_dir}.\n"
            f"Expected at: {RENDERDOC_INSTALL_DIR / RENDERDOC_APK_REL}"
        )

    log(f"Found APK: {apk_path}")

    # Extract the Vulkan layer .so from the APK (APK is a zip)
    if STOCK_SO.exists():
        log(f"Stock .so already exists: {STOCK_SO.name}")
    else:
        log("Extracting Vulkan layer from APK...")
        with zipfile.ZipFile(apk_path, 'r') as apk:
            # The layer is at lib/arm64-v8a/libVkLayer_GLES_RenderDoc.so
            so_name = find_in_zip(apk, "libVkLayer_GLES_RenderDoc.so")
            if not so_name:
                # Fallback: any .so with RenderDoc in name
                so_name = find_in_zip(apk, "RenderDoc.so")
            if not so_name:
                raise SetupError(
                    "Could not find libVkLayer_GLES_RenderDoc.so in APK.\n"
                    f"APK contents: {[n for n in apk.namelist() if n.endswith('.so')]}"
                )

            log(f"  Found: {so_name}")
            with apk.open(so_name) as src, open(STOCK_SO, 'wb') as dst:
                shutil.copyfileobj(src, dst)
            log(f"  Extracted: {STOCK_SO.name} ({STOCK_SO.stat().st_size / 1024 / 1024:.1f} MB)")

    # Also locate renderdoc.dll for patching
    dll_path = None
    for candidate in [
        RENDERDOC_INSTALL_DIR / RENDERDOC_DLL_REL,
        extract_dir / RENDERDOC_DLL_REL,
    ]:
        if candidate.exists():
            dll_path = candidate
            break
    if not dll_path:
        for p in extract_dir.rglob("renderdoc.dll"):
            dll_path = p
            break

    return apk_path, dll_path


# ════════════════════════════════════════════════════════════════════════════
#  Step 3: Apply binary patches (opaque address fix)
# ════════════════════════════════════════════════════════════════════════════

def patch_arm64_so(src_path, dst_path):
    """
    Patch the ARM64 .so to skip the opaque address mismatch fatal error.

    The RenderDoc replay code in vk_resource_funcs.cpp checks:
        if(m_CreationInfo.m_Memory[live].opaqueAddr != opaque)
            SET_ERROR_RESULT(m_FailedReplayResult, ...)

    We find the B.NE instruction that branches to the error path (identified
    by locating the ADRP+ADD pair that loads the error string "Allocating
    memory failed, opaque address") and NOP it so execution always continues.

    Patch: B.NE -> NOP (0xD503201F)
    """
    log(f"Patching ARM64 .so: {src_path.name} -> {dst_path.name}")

    with open(src_path, "rb") as f:
        data = bytearray(f.read())

    # Locate the error string
    error_str = b"Allocating memory failed, opaque address"
    error_offset = data.find(error_str)
    if error_offset < 0:
        raise SetupError("Could not find error string in .so — wrong RenderDoc version?")

    error_page = error_offset & ~0xFFF
    error_page_off = error_offset & 0xFFF
    log(f"  Error string at 0x{error_offset:x} (page 0x{error_page:x}, offset 0x{error_page_off:x})")

    # Find ADRP instructions targeting this page, then check for ADD with correct offset
    patch_addr = None

    for i in range(0, len(data) - 4, 4):
        insn = struct.unpack_from("<I", data, i)[0]

        # Check ADRP: bit pattern x00 10000 ...
        if (insn & 0x9F000000) != 0x90000000:
            continue

        # Decode ADRP immediate
        rd = insn & 0x1F
        immhi = (insn >> 5) & 0x7FFFF
        immlo = (insn >> 29) & 0x3
        imm = (immhi << 2) | immlo
        if imm & 0x100000:
            imm -= 0x200000
        target_page = (i & ~0xFFF) + (imm << 12)

        if target_page != error_page:
            continue

        # Check next instruction is ADD with matching page offset
        if i + 4 >= len(data):
            continue
        next_insn = struct.unpack_from("<I", data, i + 4)[0]
        if (next_insn & 0xFFC00000) != 0x91000000:  # ADD immediate
            continue
        add_imm = (next_insn >> 10) & 0xFFF
        add_rn = (next_insn >> 5) & 0x1F
        if add_rn != rd or add_imm != error_page_off:
            continue

        # Found ADRP+ADD loading the error string. Now look backward for B.NE
        log(f"  ADRP+ADD at 0x{i:x} loads error string")
        for back in range(4, 80, 4):
            prev = struct.unpack_from("<I", data, i - back)[0]
            # B.NE: 0101010_0 ... 0_0001
            if (prev & 0xFF00001F) == 0x54000001:
                patch_addr = i - back
                log(f"  B.NE at 0x{patch_addr:x} (insn: 0x{prev:08x})")
                break

        if patch_addr is not None:
            break

    if patch_addr is None:
        raise SetupError("Could not locate B.NE instruction for opaque address check")

    # Apply patch: NOP the B.NE
    NOP = 0xD503201F
    struct.pack_into("<I", data, patch_addr, NOP)
    log(f"  Patched: B.NE at 0x{patch_addr:x} -> NOP (0x{NOP:08X})")

    with open(dst_path, "wb") as f:
        f.write(data)
    log(f"  Written: {dst_path.name} ({dst_path.stat().st_size / 1024 / 1024:.1f} MB)")


def patch_x64_dll(src_path, dst_path):
    """
    Patch the x86_64 renderdoc.dll to skip the opaque address mismatch check.

    The code does:
        CMP [rax+0x20], rdi     ; compare opaque addresses
        JE  skip_error           ; if equal, skip error (0F 84 xx xx xx xx)
        LEA rax, [rip+disp]     ; load error string
        ...
    skip_error:

    We change JE (jump if equal, skip error) to JMP (always skip error):
        0F 84 xx xx xx xx  ->  E9 (xx+1) xx xx xx 90

    This ensures the error path is never executed regardless of address match.
    """
    log(f"Patching x64 DLL: {src_path.name} -> {dst_path.name}")

    with open(src_path, "rb") as f:
        data = bytearray(f.read())

    # Locate the error string
    error_str = b"Allocating memory failed, opaque address"
    error_offset = data.find(error_str)
    if error_offset < 0:
        raise SetupError("Could not find error string in DLL — wrong RenderDoc version?")

    log(f"  Error string at 0x{error_offset:x}")

    # Find LEA instruction that loads this string (RIP-relative)
    lea_addr = None
    for i in range(len(data) - 7):
        # LEA r64, [rip+disp32]: 48 8D xx (modrm with mod=00, rm=101)
        if data[i] in (0x48, 0x4C) and data[i + 1] == 0x8D:
            modrm = data[i + 2]
            if (modrm & 0xC7) != 0x05:
                continue
            disp = struct.unpack_from("<i", data, i + 3)[0]
            target = i + 7 + disp
            if target == error_offset:
                lea_addr = i
                break

    if lea_addr is None:
        raise SetupError("Could not find LEA loading error string address")

    log(f"  LEA at 0x{lea_addr:x} references error string")

    # Look backward for JE rel32 (0F 84) that skips past the error block
    patch_addr = None
    for offset in range(lea_addr - 1, max(lea_addr - 500, 0), -1):
        if data[offset] == 0x0F and data[offset + 1] == 0x84:
            disp = struct.unpack_from("<i", data, offset + 2)[0]
            target = offset + 6 + disp
            # Must jump past the LEA (skipping the error path)
            if target > lea_addr + 20:
                patch_addr = offset
                log(f"  JE rel32 at 0x{patch_addr:x} -> 0x{target:x} (skips error block)")
                break

    if patch_addr is None:
        raise SetupError("Could not find JE instruction that skips the error path")

    # Patch JE rel32 (6 bytes) -> JMP rel32 (5 bytes) + NOP (1 byte)
    # JE: 0F 84 [disp32]  (6 bytes, disp relative to end of JE)
    # JMP: E9 [disp32]    (5 bytes, disp relative to end of JMP)
    # Since JMP is 1 byte shorter, new_disp = old_disp + 1
    old_disp = struct.unpack_from("<i", data, patch_addr + 2)[0]
    new_disp = old_disp + 1

    data[patch_addr] = 0xE9
    struct.pack_into("<i", data, patch_addr + 1, new_disp)
    data[patch_addr + 5] = 0x90  # NOP

    # Verify jump target
    verify_target = patch_addr + 5 + new_disp
    expected_target = patch_addr + 6 + old_disp
    assert verify_target == expected_target, \
        f"Jump target mismatch: 0x{verify_target:x} != 0x{expected_target:x}"

    log(f"  Patched: JE at 0x{patch_addr:x} -> JMP (always skip error)")

    with open(dst_path, "wb") as f:
        f.write(data)
    log(f"  Written: {dst_path.name} ({dst_path.stat().st_size / 1024 / 1024:.1f} MB)")


def step3_patch(dll_path):
    log_step(3, "Apply binary patches (opaque address fix)")

    # Patch ARM64 .so
    if PATCHED_SO.exists():
        log(f"Already exists: {PATCHED_SO.name} (delete to re-patch)")
    else:
        if not STOCK_SO.exists():
            raise SetupError(f"Stock .so not found: {STOCK_SO}")
        patch_arm64_so(STOCK_SO, PATCHED_SO)

    # Patch x64 DLL
    if PATCHED_DLL.exists():
        log(f"Already exists: {PATCHED_DLL.name} (delete to re-patch)")
    else:
        if dll_path is None or not dll_path.exists():
            # Try to find it from system install
            system_dll = Path(r"C:\Program Files\RenderDoc\renderdoc.dll")
            if system_dll.exists():
                dll_path = system_dll
                log(f"Using system DLL: {dll_path}")
            else:
                log("WARNING: renderdoc.dll not found — skipping DLL patch")
                log("  Install RenderDoc 1.14 or place renderdoc.dll in vendor/renderdoc/rdoc114/")
                return

        patch_x64_dll(dll_path, PATCHED_DLL)


# ════════════════════════════════════════════════════════════════════════════
#  Step 4: Build native ARM64 trigger binary
# ════════════════════════════════════════════════════════════════════════════

def step4_build_trigger(skip=False):
    log_step(4, "Build native ARM64 trigger binary")

    if skip:
        log("Skipped (--skip-ndk)")
        return

    src_file = SRC_DIR / "rdoc_trigger.c"
    out_file = BIN_DIR / "rdoc_trigger"

    if not src_file.exists():
        raise SetupError(f"Source not found: {src_file}")

    # Check NDK compiler availability
    cc = shutil.which(NDK_CC)
    if cc is None:
        log(f"WARNING: {NDK_CC} not found in PATH")
        log("  Install Android NDK and add to PATH, or build manually:")
        log(f"  {NDK_CC} -O2 -Wall -static -o {out_file} {src_file}")
        return

    BIN_DIR.mkdir(parents=True, exist_ok=True)

    log(f"Compiling {src_file.name} -> {out_file.name}")
    log(f"  Compiler: {cc}")

    result = subprocess.run(
        [NDK_CC, "-O2", "-Wall", "-Wextra", "-static", "-o", str(out_file), str(src_file)],
        capture_output=True, text=True
    )

    if result.returncode != 0:
        log(f"  STDERR: {result.stderr.strip()}")
        raise SetupError(f"Compilation failed (exit {result.returncode})")

    size = out_file.stat().st_size
    log(f"  Built: {out_file} ({size / 1024 / 1024:.1f} MB, static ARM64)")


# ════════════════════════════════════════════════════════════════════════════
#  Main
# ════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Bootstrap CliRenderDoc vendor binaries and build artifacts."
    )
    parser.add_argument("--skip-ndk", action="store_true",
                        help="Skip NDK compilation (step 4)")
    parser.add_argument("--force", action="store_true",
                        help="Re-download even if files exist")
    args = parser.parse_args()

    print("""
======================================================================
  CliRenderDoc Setup
  Bootstraps all vendor binaries from source/download
======================================================================""")

    try:
        # Step 1: Download
        zip_path = step1_download(force=args.force)

        # Step 2: Extract
        _, dll_path = step2_extract(zip_path)

        # Step 3: Patch
        step3_patch(dll_path)

        # Step 4: Build
        step4_build_trigger(skip=args.skip_ndk)

        print(f"\n{'=' * 70}")
        print("  Setup complete!")
        print(f"{'=' * 70}")
        print(f"  Stock layer:   {STOCK_SO}")
        print(f"  Patched layer: {PATCHED_SO}")
        print(f"  Patched DLL:   {PATCHED_DLL}")
        print(f"  Trigger bin:   {BIN_DIR / 'rdoc_trigger'}")
        print()
        print("  Run capture:   python run.py")
        print(f"{'=' * 70}\n")
        return 0

    except SetupError as e:
        print(f"\n  ERROR: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n  Interrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
