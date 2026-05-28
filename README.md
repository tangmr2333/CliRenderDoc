# CliRenderDoc

Headless RenderDoc frame capture automation for Android Vulkan applications.

Captures GPU frames from UE5 (or any Vulkan app) running on a rooted Android device — no GUI interaction required. Designed for CI/CD pipelines, automated regression testing, and batch capture workflows.

## How It Works

```
Host (Windows/Linux)                    Android Device (Rooted)
┌──────────────────────┐                ┌──────────────────────────────┐
│  run.py              │   ADB/USB      │  Target App (UE5 Vulkan)     │
│  ├─ Configure layers ├───────────────►│  ├─ VkLayer_RENDERDOC_Capture│
│  ├─ Launch app       │                │  │  (injected via GPU debug) │
│  ├─ Execute trigger  ├───────────────►│  ├─ @renderdoc_38920 socket  │
│  ├─ Pull .rdc file   │◄───────────────┤  └─ rdoc_trigger (native)   │
│  └─ Open in RenderDoc│                └──────────────────────────────┘
└──────────────────────┘
```

The system uses Android's GPU debug layer mechanism to inject RenderDoc's Vulkan capture layer into the target app at launch. A statically-linked ARM64 binary (`rdoc_trigger`) communicates directly with RenderDoc's target-control socket using a 64-byte aligned streaming protocol to trigger frame capture without any GUI.

## Quick Start

```bash
# 1. Clone and bootstrap
git clone <repo-url> && cd CliRenderDoc
python setup.py            # Downloads RenderDoc 1.14, extracts, patches, builds

# 2. Connect rooted Android device via USB
adb devices                # Verify device visible

# 3. Capture a frame
python run.py              # Full pipeline: configure → launch → capture → pull
```

The captured `.rdc` file lands in `captures/` and can be opened with RenderDoc for analysis.

## Requirements

| Component | Version | Purpose |
|-----------|---------|---------|
| Python | 3.6+ | Orchestration |
| ADB | System (not RenderDoc-bundled) | Device communication |
| Android NDK | r21+ | Build `rdoc_trigger` (optional if using pre-built) |
| RenderDoc | 1.14 | Host analysis tool |

**Device requirements:**
- Rooted (Magisk or equivalent) — required for socket access and layer injection
- USB debugging enabled and authorized
- Vulkan-capable GPU
- Target app must be debuggable (`android:debuggable="true"`)

## Project Structure

```
CliRenderDoc/
├── setup.py                    # Bootstrap: download, extract, patch, build
├── run.py                      # Entry point: python run.py [options]
├── Makefile                    # NDK cross-compilation target
├── src/
│   ├── CliRenderDoc.py         # Python orchestrator (712 lines)
│   └── rdoc_trigger.c          # Native ARM64 trigger binary (370 lines)
├── bin/
│   └── android/
│       └── rdoc_trigger        # Compiled static ARM64 ELF (built by setup.py)
├── vendor/
│   └── renderdoc/
│       ├── README.md           # Vendor dependency docs
│       ├── rdoc114/            # Extracted RenderDoc 1.14 installation
│       ├── libVkLayer_*.so     # Stock + patched Vulkan layers
│       └── renderdoc_patched.dll
└── captures/                   # Output .rdc files (gitignored)
```

## Usage

```bash
python run.py                       # Capture 1 frame with defaults
python run.py --frames 3            # Capture 3 consecutive frames
python run.py --delay 20            # Wait 20s for app initialization
python run.py --no-launch           # Skip app launch (already running)
python run.py --no-cleanup          # Leave debug layers enabled after capture
python run.py --method socket       # Use Python socket fallback instead of native
python run.py --device SERIAL       # Target a specific device
python run.py -v                    # Verbose (DEBUG) logging
```

## Setup Details

`setup.py` performs four steps to produce all required binaries from scratch:

| Step | Action | Output |
|------|--------|--------|
| 1 | Download RenderDoc 1.14 from official URL | `vendor/renderdoc/RenderDoc_1.14_64.zip` |
| 2 | Extract APK, pull stock Vulkan layer | `vendor/renderdoc/libVkLayer_GLES_RenderDoc.so` |
| 3 | Binary-patch for Adreno opaque address fix | `*_patched.so`, `*_patched.dll` |
| 4 | NDK cross-compile trigger binary | `bin/android/rdoc_trigger` |

```bash
python setup.py              # Full setup
python setup.py --skip-ndk   # Skip step 4 (no NDK installed)
python setup.py --force      # Re-download even if files exist
```

## Architecture

### Capture Pipeline (7 steps)

1. **Verify device** — ADB connectivity, root access, ABI detection
2. **Install RenderDoc server** — Push APK if not present
3. **Configure Vulkan layers** — Set Android global settings for layer injection
4. **Launch target app** — Force-stop, then start with layer active
5. **Wait for control socket** — Poll `/proc/net/unix` for `@renderdoc_38920`
6. **Trigger capture** — Native binary sends TriggerCapture via 64-byte aligned protocol
7. **Pull artifacts** — Download `.rdc` from device to `captures/`

### Protocol: 64-Byte Aligned Streaming

RenderDoc's target-control uses a custom IPC protocol with cache-line-aligned chunks:

```
┌─────────────────────────────────────────────────────────────────────┐
│ Bytes 0-3:  ChunkID (16-bit) | Flags (16-bit)                      │
│ Bytes 4-7:  Length = 0 (streaming mode)                             │
│ Bytes 8-N:  Payload                                                 │
│ Bytes N-63: Zero-padding to 64-byte boundary                        │
└─────────────────────────────────────────────────────────────────────┘
```

Message flow: `Handshake(2)` → `TriggerCapture(6)` → `CaptureProgress(11)` → `NewCapture(4)`

### Why a Native Binary?

Android abstract Unix sockets (`@renderdoc_38920`) cannot be reliably port-forwarded via ADB. The `rdoc_trigger` binary runs directly on-device as a fully static ARM64 executable with zero dependencies, communicating with the socket without any transport layer issues.

## Binary Patches

The patched `.so` and `.dll` fix a RenderDoc replay bug on Adreno GPUs where `vkAllocateMemory` returns different opaque addresses between capture and replay, causing a fatal error. The patches:

- **ARM64 (.so):** NOP the `B.NE` instruction that branches to the error path
- **x86_64 (.dll):** Convert `JE` (skip if match) to `JMP` (always skip error)

These patches are applied deterministically by `setup.py` and produce byte-identical output given the same input binary.

## Configuration

Default target is configured in `src/CliRenderDoc.py`:

```python
DEVICE_ID        = "RFCW41NY9KE"          # adb device serial
PACKAGE_NAME     = "com.tx.dream"          # target app package
ACTIVITY_CLASS   = "com.epicgames.unreal.GameActivity"
RENDERDOC_TARGET_PORT = 38920              # abstract socket port
```

Override at runtime with CLI flags or edit the source for permanent changes.

## Troubleshooting

```bash
# Check RenderDoc layer injection
adb shell logcat -d -s RenderDoc:V

# Verify target-control socket exists
adb shell cat /proc/net/unix | grep renderdoc

# Manual capture trigger (debugging)
adb shell su -c "/data/local/tmp/rdoc_trigger 38920 1"

# Find capture files on device
adb shell find /sdcard -name '*.rdc' -type f

# Check root access
adb shell su -c "id"
```

## License

Internal tooling. Not for redistribution. RenderDoc is licensed under the MIT License.
