# T-018 Test Contract

## Definition of Done (from backlog.yaml)

> CI captures logs/screens and passes smoke

## Acceptance Criteria (from 08_TEST_AND_ACCEPTANCE.md)

### AT-13: Dev APK
**Pass condition:** Signed APK installs on emulator and opens Caddy

### AT-14: Obtainium  
**Pass condition:** Dev and stable feed updates detected independently on test device

## Test Layers (from 08_TEST_AND_ACCEPTANCE.md)

- **L5 Android:** headless emulator + Maestro/ADB; optional authorised physical handset

## Implementation Target

T-018 depends on T-016 (Android Tauri dev shell). Once T-016 produces a development APK:

1. **Set up Android emulator** (AVD) with headless mode
2. **Install APK via ADB:** `adb install -r caddy-android-dev-arm64.apk`
3. **Launch app via ADB:** `adb shell am start -n helm.caddy.android.dev/.MainActivity`
4. **Verify Caddy opens** and shows machine desktops
5. **Capture screenshots** via Maestro or ADB screencap
6. **Capture logcat:** `adb logcat -d > android-logcat.txt`
7. **Verify Obtainium detection** (if Obtainium feed is configured)

## Deliverables

- Reproducible test script
- Test artifacts: logs, screenshots
- Pass/fail evidence
- Documented limitations/blockers

## Dependencies

- T-016: Android Tauri dev shell (HelmAstra, nearly complete)
- Capable emulator host with KVM
- Android SDK/ADB installed
- Maestro or equivalent UI test tool
- T-016 APK artifact (33,469,210 bytes)

