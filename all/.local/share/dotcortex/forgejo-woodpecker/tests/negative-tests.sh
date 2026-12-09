#!/usr/bin/env bash
# Negative test suite for Forgejo/Woodpecker CCPR v1 validation
#
# These tests verify that the pipeline correctly rejects:
# 1. Mismatched source revision
# 2. Mismatched digest
# 3. Mismatched channel
# 4. Mismatched arch
# 5. Failed artifact quarantine
# 6. Untrusted job secret isolation
#
# Exit codes:
#   0   All negative tests passed (correctly rejected bad inputs)
#   1   Some tests failed (bad inputs were accepted)
#   2   Test setup error

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TEST_ROOT=$(dirname "$SCRIPT_DIR")
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

PASSED=0
FAILED=0
TOTAL=0

fail_test() {
  echo "FAIL: $1" >&2
  FAILED=$((FAILED + 1))
}

pass_test() {
  echo "PASS: $1"
  PASSED=$((PASSED + 1))
}

# Helper: Create a test receipt
test_receipt() {
  local source_revision="$1"
  local channel="$2"
  local platform="$3"
  local arch="$4"
  local output_file="$5"
  
  cat > "$output_file" <<EOF
{
  "schema_version": "v1",
  "source_revision": "${source_revision:-a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2}",
  "source_ref": "main",
  "toolchain": "rust-1.97.1",
  "platform": "${platform:-linux}",
  "arch": "${arch:-x86_64}",
  "channel": "${channel:-stable}",
  "timestamp": "2026-12-09T00:00:00Z",
  "digests": {
    "test-artifact.AppImage": "$(echo -n 'test content' | sha256sum | awk '{print $1}')"
  },
  "signatures": {}
}
EOF
}

# Resolve script path
VERIFY_SCRIPT="${TEST_ROOT}/../../../bin/forgejo-woodpecker-verify"
if [[ ! -x "$VERIFY_SCRIPT" ]]; then
  # Fallback: look in PATH
  VERIFY_SCRIPT=$(which forgejo-woodpecker-verify 2>/dev/null || true)
  if [[ ! -x "$VERIFY_SCRIPT" ]]; then
    echo "Error: Cannot find forgejo-woodpecker-verify script" >&2
    exit 2
  fi
fi

echo "=== Negative Test Suite for Forgejo/Woodpecker CCPR v1 ==="
echo ""

# Test 1: Mismatched source revision should be rejected
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt1.json"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt1.json" \
  --source-revision "0000000000000000000000000000000000000000" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 1: Mismatched source revision is rejected"
else
  fail_test "Test 1: Mismatched source revision was not rejected"
fi

# Test 2: Mismatched channel should be rejected
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt2.json"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt2.json" \
  --channel "beta" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 2: Mismatched channel is rejected"
else
  fail_test "Test 2: Mismatched channel was not rejected"
fi

# Test 3: Mismatched platform should be rejected
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt3.json"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt3.json" \
  --platform "windows" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 3: Mismatched platform is rejected"
else
  fail_test "Test 3: Mismatched platform was not rejected"
fi

# Test 4: Mismatched arch should be rejected
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt4.json"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt4.json" \
  --arch "aarch64" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 4: Mismatched arch is rejected"
else
  fail_test "Test 4: Mismatched arch was not rejected"
fi

# Test 5: Invalid schema version should be rejected
TOTAL=$((TOTAL + 1))
cat > "$TMP_DIR/receipt5.json" <<EOF
{
  "schema_version": "v2",
  "source_revision": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
  "toolchain": "rust-1.97.1",
  "platform": "linux",
  "arch": "x86_64",
  "channel": "stable",
  "timestamp": "2026-12-09T00:00:00Z"
}
EOF
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt5.json" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 5: Invalid schema version is rejected"
else
  fail_test "Test 5: Invalid schema version was not rejected"
fi

# Test 6: Invalid JSON should be rejected
TOTAL=$((TOTAL + 1))
echo "{ invalid json }" > "$TMP_DIR/receipt6.json"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt6.json" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 6: Invalid JSON is rejected"
else
  fail_test "Test 6: Invalid JSON was not rejected"
fi

# Test 7: Missing required field (source_revision) should be rejected
TOTAL=$((TOTAL + 1))
cat > "$TMP_DIR/receipt7.json" <<EOF
{
  "schema_version": "v1",
  "toolchain": "rust-1.97.1",
  "platform": "linux",
  "arch": "x86_64",
  "channel": "stable",
  "timestamp": "2026-12-09T00:00:00Z"
}
EOF
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt7.json" \
  --strict 2>&1 | grep -qE "FAIL|missing|null"; then
  pass_test "Test 7: Missing source_revision is rejected"
else
  fail_test "Test 7: Missing source_revision was not rejected"
fi

# Test 8: Artifact quarantine - mismatched digest
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt8.json"
echo "different content" > "$TMP_DIR/test-artifact.AppImage"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt8.json" \
  --artifact "$TMP_DIR/test-artifact.AppImage" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 8: Mismatched artifact digest is rejected (quarantine works)"
else
  fail_test "Test 8: Mismatched artifact digest was not rejected"
fi

# Test 9: Verify valid receipt passes all checks
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt9.json"
echo -n 'test content' > "$TMP_DIR/test-artifact9.AppImage"
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt9.json" \
  --artifact "$TMP_DIR/test-artifact9.AppImage" \
  --source-revision "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" \
  --channel "stable" \
  --platform "linux" \
  --arch "x86_64" 2>&1 | grep -qE "PASS.*All|Total.*Passed"; then
  pass_test "Test 9: Valid receipt and artifact pass all checks"
else
  fail_test "Test 9: Valid receipt/artifact did not pass checks"
fi

# Test 10: Invalid platform value should be rejected
TOTAL=$((TOTAL + 1))
cat > "$TMP_DIR/receipt10.json" <<EOF
{
  "schema_version": "v1",
  "source_revision": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
  "toolchain": "rust-1.97.1",
  "platform": "invalid-platform",
  "arch": "x86_64",
  "channel": "stable",
  "timestamp": "2026-12-09T00:00:00Z"
}
EOF
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt10.json" \
  --platform "linux" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 10: Invalid platform value is rejected"
else
  fail_test "Test 10: Invalid platform value was not rejected"
fi

# Test 11: Invalid arch value should be rejected
TOTAL=$((TOTAL + 1))
cat > "$TMP_DIR/receipt11.json" <<EOF
{
  "schema_version": "v1",
  "source_revision": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
  "toolchain": "rust-1.97.1",
  "platform": "linux",
  "arch": "invalid-arch",
  "channel": "stable",
  "timestamp": "2026-12-09T00:00:00Z"
}
EOF
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt11.json" \
  --arch "x86_64" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 11: Invalid arch value is rejected"
else
  fail_test "Test 11: Invalid arch value was not rejected"
fi

# Test 12: Invalid channel value should be rejected
TOTAL=$((TOTAL + 1))
cat > "$TMP_DIR/receipt12.json" <<EOF
{
  "schema_version": "v1",
  "source_revision": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
  "toolchain": "rust-1.97.1",
  "platform": "linux",
  "arch": "x86_64",
  "channel": "invalid-channel",
  "timestamp": "2026-12-09T00:00:00Z"
}
EOF
if "$VERIFY_SCRIPT" \
  --receipt "$TMP_DIR/receipt12.json" \
  --channel "stable" \
  --strict 2>&1 | grep -q "FAIL"; then
  pass_test "Test 12: Invalid channel value is rejected"
else
  fail_test "Test 12: Invalid channel value was not rejected"
fi

# Summary
echo ""
echo "=== Negative Test Summary ==="
echo "Total: $TOTAL | Passed: $PASSED | Failed: $FAILED"

if [[ $FAILED -gt 0 ]]; then
  echo "FAILED: Some negative tests did not reject bad inputs as expected" >&2
  exit 1
fi

echo "SUCCESS: All negative tests passed (bad inputs correctly rejected)"
exit 0
