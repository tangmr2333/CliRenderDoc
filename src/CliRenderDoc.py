#!/usr/bin/env python3
"""
Headless Android Vulkan Frame Capture for UE5 via RenderDoc 1.14.

Truly headless — runs from any system Python. No GUI needed.
Requires: rooted device (Magisk), debuggable app, USB-ADB connection.

Pipeline:
  1. Verify ADB device connectivity
  2. Install the RenderDoc server APK on the Android device
  3. Configure Android Vulkan debug layers to inject RenderDoc
  4. Launch the target UE5 application (layer auto-injects)
  5. Wait for RenderDoc injection + target-control socket
  6. Trigger capture via native binary on device (correct 64B-aligned protocol)
  7. Pull .rdc capture files from device to host
  8. Clean up

Usage:
    python CliRenderDoc.py                   # capture with defaults
    python CliRenderDoc.py --frames 3        # capture 3 frames
    python CliRenderDoc.py --delay 15        # wait 15s before capture
    python CliRenderDoc.py --no-cleanup      # leave layers configured

Device:   Samsung SM-S9110 / RFCW41NY9KE (rooted via Magisk)
Target:   com.tx.dream / com.epicgames.unreal.GameActivity  (Vulkan UE5)
RenderDoc: 1.14  @ C:\\Program Files\\RenderDoc

IMPORTANT PROTOCOL NOTES:
  RenderDoc's target-control uses a streaming serialiser with 64-byte chunk
  alignment. Each chunk on the wire is:
    [4B LE] chunkID (bottom 16 bits) | flags (top 16 bits)
    [4B LE] length = 0  (streaming mode!)
    [payload bytes]
    [zero-padding to next 64-byte boundary]
  The server's EndChunk() calls AlignTo<64>(), so both sides must pad
  and consume to 64-byte boundaries. This is why we use a native binary
  (rdoc_trigger) running directly on the device to communicate with the
  abstract Unix domain socket @renderdoc_38920.
"""

import sys
import os
import subprocess
import struct
import socket
import time
import logging
import argparse
from pathlib import Path

# ════════════════════════════════════════════════════════════════════════
#  Configuration
# ════════════════════════════════════════════════════════════════════════

DEVICE_ID             = "RFCW41NY9KE"
PACKAGE_NAME          = "com.tx.dream"
# Real activity discovered via `dumpsys package`:
ACTIVITY_CLASS        = "com.epicgames.unreal.GameActivity"
COMPONENT             = f"{PACKAGE_NAME}/{ACTIVITY_CLASS}"

RENDERDOC_INSTALL     = Path(r"C:\Program Files\RenderDoc")
RENDERDOC_APK_DIR     = RENDERDOC_INSTALL / "plugins" / "android"

# The installed APK package names include the arch suffix:
#   org.renderdoc.renderdoccmd.arm64
#   org.renderdoc.renderdoccmd.arm32
RENDERDOC_PKG_ARM64   = "org.renderdoc.renderdoccmd.arm64"
RENDERDOC_PKG_ARM32   = "org.renderdoc.renderdoccmd.arm32"

# The injected RenderDoc layer listens on an abstract Unix domain socket:
#   @renderdoc_38920
# NOT a TCP port. This is why we use a native binary on device.
RENDERDOC_TARGET_PORT = 38920

PROJECT_ROOT          = Path(__file__).resolve().parent.parent
CAPTURE_OUTPUT_DIR    = PROJECT_ROOT / "captures"

# Actual capture location on device (RenderDoc writes here):
DEVICE_CAPTURE_DIRS   = [
    f"/sdcard/Android/media/{PACKAGE_NAME}/files/RenderDoc",
    "/sdcard/RenderDoc",
    "/sdcard/Download",
    f"/data/data/{PACKAGE_NAME}",
]

# Path to the native trigger binary (must be cross-compiled for ARM64)
NATIVE_TRIGGER_LOCAL  = PROJECT_ROOT / "bin" / "android" / "rdoc_trigger"
NATIVE_TRIGGER_DEVICE = "/data/local/tmp/rdoc_trigger"

NUM_FRAMES            = 1
CAPTURE_DELAY_SEC     = 10      # UE5 needs time to init Vulkan
POLL_TIMEOUT_SEC      = 60
COPY_TIMEOUT_SEC      = 120

# ════════════════════════════════════════════════════════════════════════
#  Logging
# ════════════════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)-7s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("CliRenderDoc")

# ════════════════════════════════════════════════════════════════════════
#  ADB helpers
# ════════════════════════════════════════════════════════════════════════

# IMPORTANT: Always use system ADB, not the one bundled with RenderDoc.
# RenderDoc's bundled ADB starts a separate ADB server that conflicts with
# the system ADB server, causing the device to go "offline".
ADB_EXE = "adb"


def adb(*args, check=True, timeout=30):
    cmd = [ADB_EXE, "-s", DEVICE_ID] + list(args)
    log.debug("$ %s", " ".join(cmd))
    # Set MSYS_NO_PATHCONV to prevent Git Bash from mangling Unix paths
    env = os.environ.copy()
    env["MSYS_NO_PATHCONV"] = "1"
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, check=check, env=env)


def sh(*args, check=True, timeout=30):
    """adb shell shorthand."""
    return adb("shell", *args, check=check, timeout=timeout)


def su(*args, check=True, timeout=30):
    """adb shell su -c shorthand (for rooted devices)."""
    cmd_str = " ".join(str(a) for a in args)
    return adb("shell", "su", "-c", cmd_str, check=check, timeout=timeout)


# ════════════════════════════════════════════════════════════════════════
#  Step 1: Device verification
# ════════════════════════════════════════════════════════════════════════

def ensure_device_connected():
    log.info("Checking ADB device …")
    r = subprocess.run([ADB_EXE, "devices"], capture_output=True, text=True, timeout=10)
    for line in r.stdout.strip().splitlines()[1:]:
        if line.startswith(DEVICE_ID):
            if "device" in line.split():
                model = sh("getprop", "ro.product.model", check=False).stdout.strip()
                sdk   = sh("getprop", "ro.build.version.sdk", check=False).stdout.strip()
                abi   = sh("getprop", "ro.product.cpu.abi", check=False).stdout.strip()
                log.info("  %s  |  %s  |  API %s  |  ABI %s", DEVICE_ID, model, sdk, abi)

                # Verify root
                root_check = adb("shell", "su", "-c", "id", check=False).stdout
                if "uid=0" in root_check:
                    log.info("  Root access: YES (Magisk)")
                else:
                    log.warning("  Root access: NO — layer injection may fail")
                return abi
            if "unauthorized" in line:
                raise RuntimeError(f"Device {DEVICE_ID} unauthorised — accept USB debugging prompt")
    raise RuntimeError(f"Device {DEVICE_ID} not found.\n{r.stdout}")


# ════════════════════════════════════════════════════════════════════════
#  Step 2: Install RenderDoc server APK
# ════════════════════════════════════════════════════════════════════════

def install_renderdoc_server(abi: str) -> str:
    """Install the correct APK, return the installed package name."""
    if "arm64" in abi:
        apk = RENDERDOC_APK_DIR / "org.renderdoc.renderdoccmd.arm64.apk"
        pkg = RENDERDOC_PKG_ARM64
    elif "arm" in abi:
        apk = RENDERDOC_APK_DIR / "org.renderdoc.renderdoccmd.arm32.apk"
        pkg = RENDERDOC_PKG_ARM32
    else:
        raise RuntimeError(f"Unsupported ABI: {abi}")

    if not apk.exists():
        raise FileNotFoundError(f"APK not found: {apk}")

    chk = sh("pm", "list", "packages", pkg, check=False)
    if pkg in chk.stdout:
        log.info("RenderDoc APK already installed: %s", pkg)
    else:
        log.info("Installing %s …", apk.name)
        adb("install", "-r", "-g", str(apk), timeout=120)
        log.info("Installed %s", pkg)

    return pkg


# ════════════════════════════════════════════════════════════════════════
#  Step 3: Configure Vulkan debug layers for injection
# ════════════════════════════════════════════════════════════════════════

def configure_vulkan_layers(renderdoc_pkg: str):
    """
    Set Android global settings so the Vulkan loader injects
    VK_LAYER_RENDERDOC_Capture from the renderdoc APK into the target app.
    """
    log.info("Configuring Vulkan debug layers …")

    settings = {
        "enable_gpu_debug_layers": "1",
        "gpu_debug_app":           PACKAGE_NAME,
        "gpu_debug_layers":        "VK_LAYER_RENDERDOC_Capture",
        "gpu_debug_layer_app":     renderdoc_pkg,
    }

    for key, val in settings.items():
        sh("settings", "put", "global", key, val)
        log.info("  %s = %s", key, val)


def clear_vulkan_layers():
    log.info("Clearing Vulkan debug layer settings …")
    for key in ["enable_gpu_debug_layers", "gpu_debug_app",
                "gpu_debug_layers", "gpu_debug_layer_app"]:
        sh("settings", "delete", "global", key, check=False)


# ════════════════════════════════════════════════════════════════════════
#  Step 4: Launch target UE5 app
# ════════════════════════════════════════════════════════════════════════

def launch_target_app():
    log.info("Force-stopping %s …", PACKAGE_NAME)
    sh("am", "force-stop", PACKAGE_NAME, check=False)
    time.sleep(2)

    # Kill any lingering renderdoc server that would steal the socket
    su("pkill -f renderdoccmd || true", check=False)
    time.sleep(1)

    # Clear logcat so we get a clean view of the launch
    sh("logcat", "-c", check=False)

    log.info("Launching %s …", COMPONENT)
    result = sh("am", "start", "-S", "-W", "-n", COMPONENT,
                check=False, timeout=60)
    log.info("  am start output: %s", result.stdout.strip().replace("\n", " | "))

    if "Error" in result.stdout or "Error" in result.stderr:
        log.warning("  am start reported an error, trying monkey …")
        sh("monkey", "-p", PACKAGE_NAME,
           "-c", "android.intent.category.LAUNCHER", "1", check=False)

    log.info("Waiting %ds for UE5 Vulkan initialisation …", CAPTURE_DELAY_SEC)
    time.sleep(CAPTURE_DELAY_SEC)

    # Check logcat for evidence of RenderDoc injection
    logcat = sh("logcat", "-d", "-t", "50", "-s", "RenderDoc:V", check=False).stdout
    if logcat.strip():
        log.info("  RenderDoc logcat output detected:")
        for line in logcat.strip().splitlines()[-5:]:
            log.info("    %s", line.strip())
    else:
        log.warning("  No RenderDoc messages in logcat — layer may not have injected.")


def wait_for_target_control_socket(timeout=60):
    """
    Wait for the RenderDoc abstract Unix socket @renderdoc_38920 to appear.
    The injected layer creates this socket within Android.MaxConnectTimeout (60s).
    """
    log.info("Waiting for target-control socket @renderdoc_%d …", RENDERDOC_TARGET_PORT)
    deadline = time.monotonic() + timeout
    sock_name = f"@renderdoc_{RENDERDOC_TARGET_PORT}"

    while time.monotonic() < deadline:
        r = sh("cat", "/proc/net/unix", check=False).stdout
        if sock_name in r:
            log.info("  Socket %s found!", sock_name)
            return True
        time.sleep(2)
        remaining = int(deadline - time.monotonic())
        if remaining % 10 == 0:
            log.info("  Still waiting… (%ds left)", remaining)

    log.error("  Socket %s did not appear within %ds", sock_name, timeout)
    return False


# ════════════════════════════════════════════════════════════════════════
#  Step 5: Deploy and run native trigger binary
# ════════════════════════════════════════════════════════════════════════

def deploy_native_trigger():
    """Push the native rdoc_trigger binary to the device if needed."""
    if not NATIVE_TRIGGER_LOCAL.exists():
        log.error("Native trigger binary not found: %s", NATIVE_TRIGGER_LOCAL)
        log.error("Build it with: aarch64-linux-android21-clang -o rdoc_trigger -static rdoc_trigger.c")
        return False

    # Check if already deployed and up-to-date
    local_size = NATIVE_TRIGGER_LOCAL.stat().st_size
    r = sh("ls", "-l", NATIVE_TRIGGER_DEVICE, check=False)
    if str(local_size) in r.stdout:
        log.info("Native trigger binary already deployed (%d bytes)", local_size)
    else:
        log.info("Pushing native trigger binary to device …")
        adb("push", str(NATIVE_TRIGGER_LOCAL), NATIVE_TRIGGER_DEVICE, timeout=30)
        sh("chmod", "755", NATIVE_TRIGGER_DEVICE)
        log.info("  Deployed %s (%d bytes)", NATIVE_TRIGGER_DEVICE, local_size)

    return True


def trigger_capture_native(num_frames=1, port=None):
    """
    Trigger a capture using the native rdoc_trigger binary on device.

    The binary runs directly on the device and communicates with the
    RenderDoc target-control abstract Unix domain socket using the
    correct 64-byte aligned streaming serialisation protocol.

    Protocol details (from RenderDoc source):
      - Chunks are: [4B chunkID][4B length=0][payload][pad to 64B]
      - Length field is 0 in streaming mode
      - After payload, zeros pad to next 64-byte boundary
      - Both sides call AlignTo<64>() after each chunk
    """
    if port is None:
        port = RENDERDOC_TARGET_PORT

    log.info("Triggering capture via native binary (port=%d, frames=%d) …", port, num_frames)

    # Run as root to ensure socket access
    result = su(
        f"{NATIVE_TRIGGER_DEVICE} {port} {num_frames}",
        check=False, timeout=120
    )

    stdout = result.stdout.strip()
    stderr = result.stderr.strip()

    if stdout:
        for line in stdout.splitlines():
            log.info("  [native] %s", line)

    if stderr:
        for line in stderr.splitlines():
            log.warning("  [native] %s", line)

    if result.returncode == 0:
        log.info("  Native trigger: SUCCESS")
        return True
    else:
        log.warning("  Native trigger: FAILED (exit code %d)", result.returncode)
        return False


# ════════════════════════════════════════════════════════════════════════
#  Step 5b: Python socket-based trigger (64-byte aligned protocol)
# ════════════════════════════════════════════════════════════════════════

CHUNK_ALIGNMENT = 64

def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _build_chunk(chunk_id, payload):
    """
    Build a RenderDoc streaming chunk with 64-byte alignment:
      [4B chunkID][4B length=0][payload][zero-pad to 64B boundary]
    """
    header = struct.pack("<II", chunk_id & 0xFFFF, 0)  # length=0 for streaming
    raw = header + payload
    padded_size = ((len(raw) + CHUNK_ALIGNMENT - 1) // CHUNK_ALIGNMENT) * CHUNK_ALIGNMENT
    return raw + b'\x00' * (padded_size - len(raw))


def _recv_chunk(sock):
    """
    Receive a RenderDoc streaming chunk.
    Returns (chunk_id, payload_bytes).
    In streaming mode (length=0), reads remaining bytes of the 64B block.
    """
    header = _recv_exact(sock, 8)
    if header is None:
        return None, None
    ctrl, length = struct.unpack("<II", header)
    chunk_id = ctrl & 0xFFFF

    if length > 0:
        # Sized chunk: read payload + alignment padding
        raw_size = 8 + length
        padded = ((raw_size + CHUNK_ALIGNMENT - 1) // CHUNK_ALIGNMENT) * CHUNK_ALIGNMENT
        remaining = padded - 8
        data = _recv_exact(sock, remaining)
        return chunk_id, data[:length] if data else b""
    else:
        # Streaming mode: read remaining 56 bytes of this 64B block
        remaining = CHUNK_ALIGNMENT - 8
        data = _recv_exact(sock, remaining)
        return chunk_id, data if data else b""


def trigger_capture_via_socket():
    """
    Connect via ADB port forward to the RenderDoc target-control socket and
    trigger a capture using the correct 64-byte aligned streaming protocol.

    NOTE: This requires ADB forward from TCP to the abstract Unix socket:
      adb forward tcp:38920 localabstract:renderdoc_38920
    """
    HANDSHAKE      = 2
    BUSY           = 3
    NEW_CAPTURE    = 4
    TRIGGER_CAP    = 6
    PROTOCOL_VER   = 6   # TargetControlProtocolVersion in RenderDoc 1.14

    # Set up port forward: TCP -> abstract Unix socket
    log.info("Setting up ADB port forward …")
    adb("forward", f"tcp:{RENDERDOC_TARGET_PORT}",
        f"localabstract:renderdoc_{RENDERDOC_TARGET_PORT}", check=False)

    log.info("Connecting to target-control via localhost:%d …", RENDERDOC_TARGET_PORT)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(("127.0.0.1", RENDERDOC_TARGET_PORT))
    except Exception as e:
        log.warning("  TCP connection failed: %s", e)
        log.warning("  (This can happen if ADB forward doesn't fully bridge)")
        return False

    captures = []
    try:
        # Build handshake payload
        client_name = b"CliRenderDoc"
        payload = b""
        payload += struct.pack("<I", PROTOCOL_VER)
        payload += struct.pack("<I", len(client_name))
        payload += client_name
        payload += struct.pack("<B", 1)  # forceConnection = true

        # Send handshake with 64-byte alignment
        chunk = _build_chunk(HANDSHAKE, payload)
        sock.sendall(chunk)
        log.info("  Sent Handshake (version=%d, %d bytes on wire)", PROTOCOL_VER, len(chunk))

        # Receive server handshake
        sock.settimeout(15)
        resp_id, resp_data = _recv_chunk(sock)
        if resp_id is None:
            log.warning("  No handshake response")
            return False

        log.info("  Response: chunk_id=%d, data=%d bytes", resp_id, len(resp_data) if resp_data else 0)

        if resp_id == BUSY:
            log.warning("  Server BUSY (another client connected)")
            return False

        if resp_id == HANDSHAKE and resp_data and len(resp_data) >= 8:
            srv_ver = struct.unpack("<I", resp_data[:4])[0]
            str_len = struct.unpack("<I", resp_data[4:8])[0]
            if len(resp_data) >= 8 + str_len:
                target = resp_data[8:8+str_len].decode("utf-8", errors="replace")
                log.info("  Server: ver=%d target='%s'", srv_ver, target)
                off = 8 + str_len
                if len(resp_data) >= off + 4:
                    pid = struct.unpack("<I", resp_data[off:off+4])[0]
                    log.info("  PID: %d", pid)

        # Send TriggerCapture
        cap_payload = struct.pack("<I", NUM_FRAMES)
        chunk = _build_chunk(TRIGGER_CAP, cap_payload)
        sock.sendall(chunk)
        log.info("  Sent TriggerCapture (frames=%d, %d bytes on wire)", NUM_FRAMES, len(chunk))

        # Wait for NewCapture messages
        sock.settimeout(POLL_TIMEOUT_SEC)
        deadline = time.monotonic() + POLL_TIMEOUT_SEC

        while len(captures) < NUM_FRAMES and time.monotonic() < deadline:
            try:
                msg_id, msg_data = _recv_chunk(sock)
                if msg_id is None:
                    break

                if msg_id == NEW_CAPTURE:
                    captures.append(msg_data)
                    log.info("  *** NewCapture #%d received!", len(captures))
                elif msg_id == 11:  # CaptureProgress
                    if msg_data and len(msg_data) >= 4:
                        progress = struct.unpack("<f", msg_data[:4])[0]
                        log.info("  Capture progress: %.0f%%", progress * 100)
                else:
                    log.debug("  Packet: id=%d len=%d", msg_id, len(msg_data) if msg_data else 0)

            except socket.timeout:
                break
            except Exception as e:
                log.debug("  Recv error: %s", e)
                break

        if captures:
            log.info("  %d capture(s) confirmed via target-control.", len(captures))
        else:
            log.info("  No capture messages received (will check filesystem).")

    finally:
        sock.close()

    return bool(captures)


# ════════════════════════════════════════════════════════════════════════
#  Step 6: Find and pull captures
# ════════════════════════════════════════════════════════════════════════

def find_and_pull_captures():
    CAPTURE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    log.info("Searching for .rdc files on device …")

    all_rdcs = []

    # Search in known RenderDoc capture directories
    for d in DEVICE_CAPTURE_DIRS:
        r = sh("find", d, "-maxdepth", "3", "-name", "*.rdc", "-type", "f",
               check=False, timeout=15)
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.endswith(".rdc") and line not in all_rdcs:
                all_rdcs.append(line)

    # Also search via root for completeness
    r = su("find /sdcard -name '*.rdc' -type f 2>/dev/null", check=False, timeout=20)
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        if line.endswith(".rdc") and line not in all_rdcs:
            all_rdcs.append(line)

    if not all_rdcs:
        log.warning("No .rdc files found on device.")
        return []

    # Sort by modification time (newest first) - extract timestamps
    # For simplicity, sort by filename (which includes date/time)
    all_rdcs.sort(reverse=True)

    log.info("Found %d .rdc file(s):", len(all_rdcs))
    for rdc in all_rdcs:
        log.info("  %s", rdc)

    pulled = []
    for remote_path in all_rdcs:
        name = Path(remote_path).name
        local = CAPTURE_OUTPUT_DIR / name
        log.info("  Pulling %s …", name)

        # Try normal pull first
        r = adb("pull", remote_path, str(local), check=False, timeout=COPY_TIMEOUT_SEC)
        if r.returncode != 0:
            # Copy to accessible location via root, then pull
            tmp = f"/data/local/tmp/{name}"
            su(f"cp '{remote_path}' '{tmp}' && chmod 644 '{tmp}'", check=False)
            r = adb("pull", tmp, str(local), check=False, timeout=COPY_TIMEOUT_SEC)
            su(f"rm -f '{tmp}'", check=False)

        if r.returncode == 0 and local.exists():
            size_mb = local.stat().st_size / (1024 * 1024)
            log.info("    -> %s  (%.1f MB)", local, size_mb)
            pulled.append(local)
        else:
            log.warning("    Failed: %s", (r.stderr or "").strip())

    return pulled


# ════════════════════════════════════════════════════════════════════════
#  Cleanup
# ════════════════════════════════════════════════════════════════════════

def cleanup():
    clear_vulkan_layers()
    adb("forward", "--remove-all", check=False)
    log.info("Cleanup done.")


# ════════════════════════════════════════════════════════════════════════
#  Main
# ════════════════════════════════════════════════════════════════════════

def main() -> int:
    global NUM_FRAMES, CAPTURE_DELAY_SEC, DEVICE_ID

    parser = argparse.ArgumentParser(
        description="Headless RenderDoc 1.14 Android Vulkan capture for UE5")
    parser.add_argument("--frames",     type=int, default=NUM_FRAMES)
    parser.add_argument("--delay",      type=int, default=CAPTURE_DELAY_SEC)
    parser.add_argument("--device",     type=str, default=DEVICE_ID)
    parser.add_argument("--port",       type=int, default=RENDERDOC_TARGET_PORT)
    parser.add_argument("--no-install", action="store_true")
    parser.add_argument("--no-launch",  action="store_true",
                        help="Skip app launch (use if app is already running)")
    parser.add_argument("--no-cleanup", action="store_true")
    parser.add_argument("--method",     choices=["native", "socket", "both"], default="native",
                        help="Capture trigger method (default: native)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    NUM_FRAMES        = args.frames
    CAPTURE_DELAY_SEC = args.delay
    DEVICE_ID         = args.device

    log.info("""
 ================================================================
   RenderDoc 1.14 - Headless Android Vulkan Capture (UE5)
 ================================================================
   Device:    %s
   Package:   %s
   Activity:  %s
   Frames:    %d  |  Init delay: %ds
   Method:    %s
   Output:    %s
 ================================================================""",
        DEVICE_ID, PACKAGE_NAME, ACTIVITY_CLASS,
        NUM_FRAMES, CAPTURE_DELAY_SEC, args.method, CAPTURE_OUTPUT_DIR)

    try:
        # 1. Device check
        abi = ensure_device_connected()

        # 2. Install RenderDoc APK
        if not args.no_install:
            rdoc_pkg = install_renderdoc_server(abi)
        else:
            rdoc_pkg = RENDERDOC_PKG_ARM64 if "arm64" in abi else RENDERDOC_PKG_ARM32

        # 3. Configure Vulkan debug layers
        configure_vulkan_layers(rdoc_pkg)

        # 4. Launch target app (or skip if already running)
        if not args.no_launch:
            launch_target_app()
        else:
            log.info("Skipping app launch (--no-launch)")

        # 5. Wait for target-control socket
        if not wait_for_target_control_socket(timeout=CAPTURE_DELAY_SEC + 30):
            log.error("Target-control socket never appeared. Checking anyway…")

        # 6. Trigger capture
        captured = False

        if args.method in ("native", "both"):
            if deploy_native_trigger():
                captured = trigger_capture_native(NUM_FRAMES, args.port)

        if args.method in ("socket", "both") and not captured:
            captured = trigger_capture_via_socket()

        if not captured:
            log.warning("Capture trigger did not confirm success. Checking filesystem…")

        # Wait for capture I/O to flush
        log.info("Waiting 5s for capture I/O …")
        time.sleep(5)

        # 7. Pull captures
        pulled = find_and_pull_captures()

        if pulled:
            log.info("")
            log.info("=" * 60)
            log.info("  SUCCESS - %d capture(s) saved:", len(pulled))
            for p in pulled:
                log.info("    %s  (%.1f MB)", p, p.stat().st_size / 1048576)
            log.info("")
            log.info("  Open in RenderDoc:")
            log.info('    "%s" "%s"', RENDERDOC_INSTALL / "qrenderdoc.exe", pulled[0])
            log.info("=" * 60)
            return 0

        log.error("")
        log.error("=" * 60)
        log.error("  CAPTURE FAILED - no .rdc files found")
        log.error("")
        log.error("  Troubleshooting:")
        log.error("    adb -s %s logcat -d -s RenderDoc:V", DEVICE_ID)
        log.error("    adb -s %s logcat -d | grep -i vulkan", DEVICE_ID)
        log.error("    adb -s %s shell cat /proc/net/unix | grep renderdoc", DEVICE_ID)
        log.error("=" * 60)
        return 1

    except KeyboardInterrupt:
        log.info("Interrupted.")
        return 130
    except Exception as e:
        log.exception("Fatal: %s", e)
        return 1
    finally:
        if not args.no_cleanup:
            cleanup()


if __name__ == "__main__":
    sys.exit(main())
