#!/bin/bash
set -euo pipefail
R=$(mktemp -d "${TMPDIR:-/tmp}/hermes-rehearsal.XXXXXX")
mkdir -p "$R"/home/.hermes/{hermes-agent,hermes-agent.staged,logs,skills} "$R"/src/{hermes-webui,hermes-webui.staged} "$R"/backups/20261106-phaseA "$R"/{bin,lb,initd,deploy/patches}
export REHEARSE_INSTALL=$(command -v install)
cat > "$R/bin/install" <<'EOF'
#!/bin/bash
# Rehearsal fixtures belong to the caller, even for the root-only backup step.
args=()
while (($#)); do
  case "$1" in
    -o|-g) shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
exec "$REHEARSE_INSTALL" "${args[@]}"
EOF
chmod +x "$R/bin/install"
export PATH="$R/bin:$PATH"
echo OLD > $R/home/.hermes/hermes-agent/VERSION; echo NEW > $R/home/.hermes/hermes-agent.staged/VERSION
echo OLDW > $R/src/hermes-webui/V; echo NEWW > $R/src/hermes-webui.staged/V
echo state-v1 > $R/home/.hermes/state.db; echo cfg-v1 > $R/home/.hermes/config.yaml; echo logx > $R/home/.hermes/logs/x
echo ok > $R/backups/20261106-phaseA/f; (cd $R/backups/20261106-phaseA && sha256sum f > SHA256SUMS && touch .done)
printf '#!/bin/bash\necho " * status: ${MOCK_STATE:-stopped}"\n' > $R/bin/rcmock; chmod +x $R/bin/rcmock
echo ORIGWRAP > $R/lb/hermes; cp $R/lb/hermes $R/backups/20261106-phaseA/hermes-wrapper.orig
for s in hermes-gateway hermes-webui; do printf '#!/sbin/openrc-run\nexport HOME=/h\n' > $R/initd/$s; cp $R/initd/$s $R/backups/20261106-phaseA/$s; done
export HH=$R/home/.hermes WS=$R/src BK=$R/backups RC=$R/bin/rcmock SKIP_PROC_CHECK=1 LB=$R/lb INITD=$R/initd OWNER=$(id -un)
D=$(cd "$(dirname "$0")" && pwd)
cp "$D"/{lib.sh,phaseB-backup.sh,go-live.sh,hermes-launchers,rollback.sh,carried-pins.txt} "$R/deploy/"
D="$R/deploy"
printf '%s\n' 'PATCHES_AGENT="first.patch second.patch"' 'PATCHES_WEBUI="first.patch"' > "$D/build-spec.env"
for entry in 'first.patch carry' 'second.patch extra'; do
  read -r patch file <<< "$entry"
  cat > "$D/patches/$patch" <<EOF
diff --git a/$file b/$file
--- a/$file
+++ b/$file
@@ -1 +1 @@
-baseline
+patched
EOF
done
. "$D/build-spec.env"; . "$D/lib.sh"
agent_stage="$HH/hermes-agent.staged"
webui_stage="$WS/hermes-webui.staged"
for tree in "$agent_stage" "$webui_stage"; do
  git init -q --initial-branch=master "$tree"
  printf 'baseline\n' > "$tree/carry"
  printf 'baseline\n' > "$tree/extra"
done
if (apply_carry "$agent_stage" missing.patch second.patch) > "$R/missing-patch.log" 2>&1; then
  die "missing first patch was accepted"
fi
grep -q 'preflight failed for missing.patch' "$R/missing-patch.log"
grep -qx baseline "$agent_stage/extra"
apply_carry "$agent_stage" $PATCHES_AGENT
apply_carry "$webui_stage" $PATCHES_WEBUI
want=$(spec_digest)
printf '%s\n' "$want" > "$agent_stage/.stage-spec"
printf '%s\n' "$want" > "$webui_stage/.stage-spec"
echo "--- 1 refuses when started"
if MOCK_STATE=started "$D/phaseB-backup.sh" > "$R/busy.log" 2>&1; then die "busy service accepted"; fi
tail -1 "$R/busy.log"
echo "--- 2 phase B"; $D/phaseB-backup.sh 2>&1 | tail -2
echo "--- 3 refuses a dropped patch despite matching receipts"
printf 'baseline\n' > "$agent_stage/carry"
if "$D/go-live.sh" > "$R/unpatched.log" 2>&1; then die "unpatched stage accepted"; fi
grep -q 'staged Hermes patch readback failed' "$R/unpatched.log"
grep -qx OLD "$HH/hermes-agent/VERSION"
grep -qx OLDW "$WS/hermes-webui/V"
apply_carry "$agent_stage" first.patch
printf 'stale\n' > "$webui_stage/.stage-spec"
if "$D/go-live.sh" > "$R/stale-spec.log" 2>&1; then die "stale WebUI receipt accepted"; fi
grep -q 'staged WebUI spec receipt is missing or stale' "$R/stale-spec.log"
printf '%s\n' "$want" > "$webui_stage/.stage-spec"
echo "--- 3 go-live"; $D/go-live.sh 2>&1 | tail -1; echo "  agent=$(cat $R/home/.hermes/hermes-agent/VERSION) webui=$(cat $R/src/hermes-webui/V) dirs=$(ls $R/home/.hermes | tr '\n' ' ')"
echo "--- 3a launchers (twice = idempotent)"; $D/hermes-launchers | tail -1; $D/hermes-launchers | tail -1; echo "  wrapper-has-env=$(grep -c HERMES_DISABLE_LAZY_INSTALLS $R/lb/hermes) init-exports=$(grep -c "^export HERMES_DISABLE_LAZY_INSTALLS" $R/initd/hermes-gateway $R/initd/hermes-webui | tr '\n' ' ')"
echo "--- 3b go-live refuses second run"
if "$D/go-live.sh" > "$R/second-swap.log" 2>&1; then die "second swap accepted"; fi
tail -1 "$R/second-swap.log"
echo "--- 4 migrate state then rollback --restore-state"; echo state-v2-MIGRATED > $R/home/.hermes/state.db; echo cfg-v2 > $R/home/.hermes/config.yaml
$D/rollback.sh --restore-state 2>&1 | tail -2
echo "  agent=$(cat $R/home/.hermes/hermes-agent/VERSION) webui=$(cat $R/src/hermes-webui/V) state=$(cat $R/home/.hermes/state.db) cfg=$(cat $R/home/.hermes/config.yaml) dirs=$(ls $R/home/.hermes | tr '\n' ' ')"
echo "  wrapper-after-rollback=$(cat $R/lb/hermes) init-has-env=$(grep -c HERMES_DISABLE $R/initd/hermes-gateway)"
echo "--- 5 rollback refuses when started"
if MOCK_STATE=started "$D/rollback.sh" > "$R/busy-rollback.log" 2>&1; then die "busy rollback accepted"; fi
tail -1 "$R/busy-rollback.log"
