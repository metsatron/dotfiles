# T-018: Emulator Host Analysis

## Candidate Hosts

### t480s
- **KVM:** YES (16 VMX/SVM flags)
- **Free space:** 275G on / (69% used)
- **Swap:** 31G total, 4.2G used, 27G free
- **Docker:** Not available
- **Podman:** Available at `/usr/bin/podman`
- **Android SDK:** Not installed
- **Emulator:** Not installed
- **ADB:** Not installed

**Assessment:** Capable host. Needs Android SDK/emulator/ADB installation. Podman can run containers but Docker preferred for the existing toolchain.

### x230
- **KVM:** YES (8 VMX/SVM flags)
- **Free space:** 217G on / (33% used), 217G on /var/lib/docker (6% used)
- **Swap:** 29G total, 10G used, 18G free
- **Docker:** Available (5 containers, 36 images)
- **Android SDK:** Not installed
- **Emulator:** Not installed
- **ADB:** Not installed

**Assessment:** Capable host. Docker available (matches toolchain). Needs Android SDK/emulator/ADB installation.

### kikin-kushi
- **KVM:** Unknown (not checked yet)
- **Free space:** ~6.7G on / (95% used)
- **Docker:** Available
- **Android SDK:** Not installed
- **Thermal policy:** May refuse local compilation (`~/.config/dotcortex/no-local-builds`)

**Assessment:** NOT recommended. Low disk space, thermal constraints.

## Recommendation

**x230** is the best candidate:
- Docker already installed (matches `caddy-android-setup` toolchain)
- 217G free on docker storage
- KVM capable
- HelmCortex hub (fleet coordination)

**t480s** is second choice:
- Podman available but toolchain uses Docker
- 275G free on /
- KVM capable

## Next Steps

1. **Install Android SDK on x230:**
   - Command-line tools
   - Platform android-36
   - Build tools 35.0.0
   - NDK 26.1.10909125
   - Emulator
   - ADB

2. **Create AVD on x230:**
   - ARM64 system image
   - Headless capable
   - No window mode for CI

3. **Verify Docker container toolchain:**
   - Tangle `tools-caddy-android.org` to generate Containerfile
   - Build container with `caddy-android-setup`
   - Or use existing container if already built

## Blockers

- Android SDK/emulator not installed on any fleet machine
- Need ~12 GiB for SDK + AVD images
- Official Maestro (mobile-dev-inc) not installed — only local v0.1.0

