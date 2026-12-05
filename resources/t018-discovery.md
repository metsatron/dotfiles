# T-018 Discovery: Environment and Toolchain

## Maestro

### Local installation
- **Path:** `/home/metsatron/.local/bin/maestro` (symlink to `/home/metsatron/.local/share/maestro/maestro`)
- **Version:** 0.1.0
- **SHA256:** `8346d68b5d8a892c455baf54ae0caee1373d4de1eb81413d6aaf859f995d69f9`
- **Type:** ELF 64-bit LSB executable, x86-64, dynamically linked

### Official Maestro
- **Project:** https://github.com/mobile-dev-inc/Maestro
- **Latest release:** cli-2.13.0
- **Note:** Local version is NOT the official Maestro

### Maestro Server
- **Path:** `/home/metsatron/.local/share/maestro/maestro-server`
- **Version:** 0.1.0
- **Port:** 3000
- **Status:** Not running

**Conclusion:** Local `maestro` is a different tool, not the official Android UI testing Maestro.

## ADB
- **Not found** on kikin — no Android SDK installed

## Caddy Android Toolchain
- **Location:** HelmAstra's worktree `/home/metsatron/worktrees/DotCortex/caddy-android-toolchain-20261130`
- **Status:** Container toolchain defined but not built yet
- **Requires:** 12 GiB free, Docker, Android SDK/NDK in container

## T-016 Artifacts
- **Commits:** `adfa15fac`, `da52453e3` (HelmAstra)
- **Status:** Not pushed yet — Hermes asked for push under R-0068
- **APK:** 33,469,210 bytes (transfer-sized development APK)

## Next Actions
1. Clarify Maestro tool with Hermes/Orca
2. Get T-016 artifacts from HelmAstra
3. Identify emulator host (t480s likely)
4. Install Android SDK/ADB on emulator host
