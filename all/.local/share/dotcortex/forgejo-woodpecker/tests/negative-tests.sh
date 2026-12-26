#!/usr/bin/env bash
# Negative test suite for Forgejo/Woodpecker CCPR v1 validation
#
# These tests verify FAIL CLOSED behavior for:
# - Missing/invalid receipts
# - Missing required fields
# - Invalid field values
# - Empty artifacts
# - Missing artifacts
#
# Exit codes:
#   0   All negative tests passed (correctly rejected bad inputs)
#   1   Some tests failed (bad inputs were accepted)
#   2   Test setup error

set -euo pipefail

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

# Resolve script path
VERIFY_SCRIPT=""
if [[ -x "${SCRIPT_DIR:-}/forgejo-woodpecker-verify" ]]; then
  VERIFY_SCRIPT="${SCRIPT_DIR:-}/forgejo-woodpecker-verify"
elif [[ -x "/usr/local/bin/forgejo-woodpecker-verify" ]]; then
  VERIFY_SCRIPT="/usr/local/bin/forgejo-woodpecker-verify"
elif command -v forgejo-woodpecker-verify >/dev/null 2>&1; then
  VERIFY_SCRIPT=$(command -v forgejo-woodpecker-verify)
else
  # Search in all/.local/bin
  if [[ -x "$HOME/all/.local/bin/forgejo-woodpecker-verify" ]]; then
    VERIFY_SCRIPT="$HOME/all/.local/bin/forgejo-woodpecker-verify"
  else
    echo "Error: Cannot find forgejo-woodpecker-verify" >&2
    exit 2
  fi
fi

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
  "digests": {},
  "signatures": {}
}
EOF
}

CHANNEL="stable"

echo "=== Negative Test Suite for Forgejo/Woodpecker CCPR v1 ==="
echo ""

# Test 1: No receipt
TOTAL=$((TOTAL + 1))
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/nonexistent.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 1: No receipt is rejected"
else
  fail_test "Test 1: No receipt was not rejected"
fi

# Test 2: Invalid JSON
TOTAL=$((TOTAL + 1))
echo "{ invalid json }" > "$TMP_DIR/receipt2.json"
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt2.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 2: Invalid JSON is rejected"
else
  fail_test "Test 2: Invalid JSON was not rejected"
fi

# Test 3: Missing required field
TOTAL=$((TOTAL + 1))
cat > "$TMP_DIR/receipt3.json" <<EOF
{"schema_version": "v1"}
EOF
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt3.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 3: Missing required field is rejected"
else
  fail_test "Test 3: Missing required field was not rejected"
fi

# Test 4: Invalid source_revision format
TOTAL=$((TOTAL + 1))
test_receipt "bad" "stable" "linux" "x86_64" "$TMP_DIR/receipt4.json"
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt4.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 4: Invalid source_revision is rejected"
else
  fail_test "Test 4: Invalid source_revision was not rejected"
fi

# Test 5: Invalid schema version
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
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt5.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 5: Invalid schema version is rejected"
else
  fail_test "Test 5: Invalid schema version was not rejected"
fi

# Test 6: Invalid platform
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "invalid-platform" "x86_64" "$TMP_DIR/receipt6.json"
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt6.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 6: Invalid platform is rejected"
else
  fail_test "Test 6: Invalid platform was not rejected"
fi

# Test 7: Invalid arch
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "invalid-arch" "$TMP_DIR/receipt7.json"
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt7.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 7: Invalid arch is rejected"
else
  fail_test "Test 7: Invalid arch was not rejected"
fi

# Test 8: Invalid channel
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "invalid-channel" "linux" "x86_64" "$TMP_DIR/receipt8.json"
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt8.json" 2>&1 | grep -q "FAIL CLOSED"; then
  pass_test "Test 8: Invalid channel is rejected"
else
  fail_test "Test 8: Invalid channel was not rejected"
fi

# Test 9: Valid receipt passes
TOTAL=$((TOTAL + 1))
test_receipt "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" "stable" "linux" "x86_64" "$TMP_DIR/receipt9.json"
if "$VERIFY_SCRIPT" --receipt "$TMP_DIR/receipt9.json" 2>&1; then
  pass_test "Test 9: Valid receipt passes"
else
  fail_test "Test 9: Valid receipt did not pass"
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
