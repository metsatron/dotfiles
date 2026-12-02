# T-018: Emulator Maestro and ADB test

**Project:** Caddy-Cross-Platform-Runtime  
**Owner:** Nano  
**Claimed:** 2026-12-02  
**Status:** In Progress  

## Objective

Implement CI-level Android emulator testing with Maestro and ADB for the Caddy Android Tauri dev shell (T-016).

## Definition of Done (from backlog.yaml)

> CI captures logs/screens and passes smoke

## Dependencies

- **T-016** (Android Tauri dev shell) — HelmAstra, nearly complete
  - Shared native shell landed: `da52453e3`
  - DotCortex setup/build/verify and Loom verbs landed: `893b232ac` (local)
  - Two real ARM64 APK builds passed package/signature and persistent debug signer checks
  - Transfer-sized development APK: 33,469,210 bytes

## Current state

### Toolchain availability

- **Maestro CLI:** v0.1.0 at `/home/metsatron/.local/bin/maestro` (sha256: `8346d68b5d8a892c455baf54ae0caee1373d4de1eb81413d6aaf859f995d69f9`)
  - Note: This is NOT the official [mobile-dev-inc/Maestro](https://github.com/mobile-dev-inc/Maestro) (latest: cli-2.13.0)
  - This appears to be a different tool (possibly a local/private version)
- **Maestro Server:** v0.1.0 at `/home/metsatron/.local/share/maestro/maestro-server`
- **ADB:** Not found on PATH or standard locations
- **Android SDK:** Not found on this host (kikin-kushi)
- **Caddy Android toolchain:** Defined in HelmAstra's worktree `caddy-android-toolchain-20261130`
  - Container image: pinned Eclipse Temurin JDK + Rust + Android SDK/NDK
  - Build scripts: `caddy-android-setup`, `caddy-android-build`, `caddy-android-verify`

### T-016 artifacts

HelmAstra's Android Tauri dev shell (T-016) produces:
- Development APK: `caddy-android-dev-arm64.apk` (33,469,210 bytes)
- Build receipt with source commit, image ID, file manifest
- Verification: apksigner verify, aapt dump badging, native symbol check

## Acceptance criteria (from AT-13, AT-14)

- [ ] **AT-13:** Signed APK installs on emulator and opens Caddy
- [ ] **AT-14:** Obtainium dev and stable feed updates detected independently

## Implementation plan

### Phase 1: Environment discovery
- [x] Identify Maestro version and capabilities
- [ ] Identify ADB availability and Android SDK location
- [ ] Locate T-016 build artifacts (APK, receipts)
- [ ] Verify container toolchain from `caddy-android-toolchain-20261130`

### Phase 2: Emulator setup
- [ ] Set up Android emulator (AVD) on capable host
- [ ] Configure headless mode (`-no-window`) for CI
- [ ] Verify ADB connectivity to emulator

### Phase 3: Maestro test development
- [ ] Create Maestro test flow for T-016 APK:
  - Install APK via ADB
  - Launch app
  - Verify Caddy opens
  - Switch machine desktops
  - Capture screenshots
  - Capture logcat
- [ ] Run smoke test against emulator

### Phase 4: CI integration
- [ ] Package test as reproducible script
- [ ] Generate logs/screenshots as artifacts
- [ ] Pass/fail based on smoke criteria

## Blockers

1. **Maestro version mismatch:** Local v0.1.0 vs official v2.13.0 — need to verify compatibility
2. **No ADB on kikin:** Android SDK not installed on this host
3. **T-016 not yet landed:** Waiting for HelmAstra to push `893b232ac` under R-0068
4. **Emulator host:** Need capable host with KVM/nested virtualization for AVD

## Next steps

1. Contact HelmAstra for T-016 artifact location and push status
2. Identify capable emulator host (t480s? x230?)
3. Install Android SDK/ADB on emulator host
4. Verify Maestro compatibility with local version

## References

- [07_ANDROID_AND_OBTAINIUM.md](resources/briefs/07_ANDROID_AND_OBTAINIUM.md)
- [08_TEST_AND_ACCEPTANCE.md](resources/briefs/08_TEST_AND_ACCEPTANCE.md)
- [workstreams.md](workstreams.md)
- [HelmAstra's caddy-android-toolchain-20261130 worktree](file:///home/metsatron/worktrees/DotCortex/caddy-android-toolchain-20261130)
