# Shared by the deploy scripts. Paths are overridable ONLY for the /tmp rehearsal.
: "${HH:=/home/gille/.hermes}"            # hermes home
: "${WS:=/home/gille/src}"                # webui parent
: "${BK:=/var/lib/hermes-upgrade/backups}"
: "${LB:=/home/gille/.local/bin}"         # launcher directory
: "${INITD:=/etc/init.d}"
: "${OWNER:=gille}"
: "${RC:=rc-service}"
: "${SKIP_PROC_CHECK:=0}"
die(){ echo "ABORT: $*" >&2; exit 1; }
spec_digest() (
  cd "$D"
  {
    cat build-spec.env carried-pins.txt || exit 1
    for patch in $PATCHES_AGENT $PATCHES_WEBUI; do
      cat "patches/$patch" || exit 1
    done
  } | sha256sum | cut -c1-64
)
stage_matches() {
  [ -f "$1/.stage-spec" ] && [ "$(cat "$1/.stage-spec")" = "$2" ]
}
apply_carry() {
  local tree=$1 patch
  shift
  for patch in "$@"; do
    git -C "$tree" apply --check "$D/patches/$patch" || die "$tree: preflight failed for $patch"
    git -C "$tree" apply "$D/patches/$patch" || die "$tree: apply failed for $patch"
  done
}
check_carry() {
  local tree patch
  tree=$(cd "$1" && pwd -P) || return 1
  shift
  for patch in "$@"; do
    if ! git -c safe.directory="$tree" -C "$tree" apply --reverse --check "$D/patches/$patch"; then
      printf 'Patch readback failed in %s for %s\n' "$tree" "$patch" >&2
      return 1
    fi
  done
}
svc_stopped(){ for s in hermes-gateway hermes-webui; do out=$($RC $s status 2>&1 || true); echo "$out" | grep -q "stopped" || die "$s not stopped: $out"; done
  if [ "$SKIP_PROC_CHECK" != 1 ]; then ps -eo cmd | grep -E "hermes gateway run|hermes-webui/server.py" | grep -v grep && die "hermes process still alive" || true; fi; }
