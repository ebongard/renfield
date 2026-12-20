#!/usr/bin/env bash
#
# The deliberate dependency update of the backend (#1788): write
# src/backend/constraints.lock.txt from an image that passed the full suite
# AND pip-audit. The lock is the second --constraint of the Dockerfile, so
# between two refreshes every build reproduces the same package set.
#
# Usage:
#   bin/refresh-backend-lock.sh [--keep]              # after adding/removing a requirement
#   bin/refresh-backend-lock.sh --upgrade             # everything to today's latest (monthly, or on an advisory)
#   bin/refresh-backend-lock.sh --from-image <ref>    # adopt an image already on the build box
#   ... [--keep-image] [--dry-run]
#
#   --keep        build with the CURRENT lock as constraint: only additions and
#                 removals resolve. A conflict with an existing pin fails the
#                 build -> use --upgrade.
#   --upgrade     build with an EMPTY lock: every package floats to its newest
#                 release allowed by requirements.txt / constraints.txt.
#   --from-image  no build; test + audit + freeze an image that is on the box.
#   --keep-image  do not remove the refresh image afterwards.
#
# Steps: (build) -> bin/test-in-image.sh --workers 4 --allow-drift (full suite)
# -> bin/pip-audit.sh -> freeze -> print the diff -> replace the lock file.
# Red suite, new advisory or an unusable freeze -> the lock is NOT written.
# Nothing is committed and nothing is pushed: the build image has a LOCAL name
# (renfield-lockrefresh:<ts>) without the registry prefix.
# A build rebuilds all layers (10-20 min). Needs RENFIELD_BUILD_HOST and
# RENFIELD_REGISTRY (pip-audit). The suite runs in its own renfield_test_<suffix>
# databases (bin/test-in-image.sh): no test-database lock dir needed.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib/backend-build-extras.sh
. "$REPO_ROOT/bin/lib/backend-build-extras.sh"
LOCK="$REPO_ROOT/src/backend/constraints.lock.txt"
MODULE="$REPO_ROOT/src/backend/utils/dependency_lock.py"

MODE="keep" FROM_IMAGE="" KEEP_IMAGE=0 DRY_RUN=0 MODE_SET=""
set_mode() {
  if [[ -n "$MODE_SET" && "$MODE_SET" != "$1" ]]; then
    echo "ERROR: --keep, --upgrade and --from-image exclude each other" >&2; exit 2
  fi
  MODE_SET="$1"; MODE="$1"
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep)       set_mode keep; shift ;;
    --upgrade)    set_mode upgrade; shift ;;
    --from-image)
      [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { echo "ERROR: --from-image needs a value" >&2; exit 2; }
      set_mode from-image; FROM_IMAGE="$2"; shift 2 ;;
    --keep-image) KEEP_IMAGE=1; shift ;;
    --dry-run)    DRY_RUN=1; shift ;;
    -h|--help)    sed -n '2,29p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -n "$FROM_IMAGE" && ! "$FROM_IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]]; then
  echo "ERROR: --from-image '$FROM_IMAGE' is not a plain image reference" >&2; exit 2
fi

BUILD_HOST="${RENFIELD_BUILD_HOST:?set RENFIELD_BUILD_HOST, e.g. export RENFIELD_BUILD_HOST=user@build-box.example}"
REGISTRY="${RENFIELD_REGISTRY:?set RENFIELD_REGISTRY, e.g. export RENFIELD_REGISTRY=your-registry.example/renfield}"
export RENFIELD_BUILD_HOST="$BUILD_HOST" RENFIELD_REGISTRY="$REGISTRY"

PYTHON="${PYTHON:-python3}"
TS="$(date +%Y%m%d%H%M%S)"
COMMIT="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo nocommit)"
STAGING="/tmp/renfield-lockrefresh-$TS"
if [[ "$MODE" == from-image ]]; then
  IMAGE="$FROM_IMAGE"
  # The source names the image without its registry path: no hostname in git.
  SOURCE="${FROM_IMAGE##*/} @ $COMMIT"
else
  IMAGE="renfield-lockrefresh:$TS"
  SOURCE="$IMAGE --$MODE @ $COMMIT"
fi
NEW_LOCK="$(mktemp "${TMPDIR:-/tmp}/renfield-lock.XXXXXX")"
BUILT=0

log() { printf '\n=== %s ===\n' "$*"; }
run() { if [[ $DRY_RUN == 1 ]]; then printf '  [dry-run] %s\n' "$*"; else "$@"; fi; }

cleanup() {
  local rc=$?
  rm -f "$NEW_LOCK"
  if [[ $DRY_RUN == 0 && "$MODE" != from-image ]]; then
    ssh "$BUILD_HOST" "rm -rf $STAGING" < /dev/null >/dev/null 2>&1 || true
    if [[ $BUILT == 1 && $KEEP_IMAGE == 0 ]]; then
      ssh "$BUILD_HOST" "docker rmi $IMAGE" < /dev/null >/dev/null 2>&1 || true
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT

echo "mode:   $MODE"
echo "image:  $IMAGE"
echo "source: $SOURCE"

# --- 1. build (not for --from-image) -------------------------------------------
if [[ "$MODE" != from-image ]]; then
  log "stage the build context -> $BUILD_HOST:$STAGING"
  run ssh "$BUILD_HOST" "rm -rf $STAGING && mkdir -p $STAGING/src/backend" < /dev/null
  run rsync -az --delete --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.pyc' \
    --exclude=.coverage --exclude=htmlcov --exclude=.env --exclude=.env.local \
    --exclude=secrets/ --exclude=Users/ \
    "$REPO_ROOT/src/backend/" "$BUILD_HOST:$STAGING/src/backend/"
  while IFS= read -r -u 3 extras_cmd; do
    if [[ $DRY_RUN == 1 ]]; then printf '  [dry-run] %s\n' "$extras_cmd"; else eval "$extras_cmd" < /dev/null; fi
  done 3< <(backend_extras_rsync_cmds "$REPO_ROOT" "$BUILD_HOST:$STAGING/src/backend")
  if [[ "$MODE" == upgrade ]]; then
    # A header-only lock: the Dockerfile's COPY still finds the file, and no
    # package is held back.
    log "--upgrade: the staged lock is emptied (header only)"
    run ssh "$BUILD_HOST" "printf '# empty lock: bin/refresh-backend-lock.sh --upgrade\n' > $STAGING/src/backend/constraints.lock.txt" < /dev/null
  fi
  log "build $IMAGE (all layers; 10-20 min)"
  run ssh "$BUILD_HOST" "cd $STAGING/src/backend && docker build -q -t $IMAGE -f Dockerfile ." < /dev/null
  BUILT=1
fi

# --- 2. full suite in the image ---------------------------------------------------
log "full suite in $IMAGE"
if ! run "$REPO_ROOT/bin/test-in-image.sh" --image "$IMAGE" --workers 4 --allow-drift; then
  echo "ERROR: the suite is red in $IMAGE -- the lock is NOT written. Fix the code (or the requirement) first." >&2
  exit 1
fi

# --- 3. supply-chain audit ----------------------------------------------------------
log "pip-audit $IMAGE"
if ! run "$REPO_ROOT/bin/pip-audit.sh" "$IMAGE"; then
  echo "ERROR: pip-audit reports an advisory in $IMAGE -- the lock is NOT written." >&2
  exit 1
fi

# --- 4. freeze ------------------------------------------------------------------------
log "freeze $IMAGE"
if [[ $DRY_RUN == 1 ]]; then
  printf '  [dry-run] ssh %s: docker run --rm -i --entrypoint python %s - freeze --source %q < %s\n' \
    "$BUILD_HOST" "$IMAGE" "$SOURCE" "src/backend/utils/dependency_lock.py"
  echo "  [dry-run] diff + replace $LOCK (no commit)"
  exit 0
fi
if ! ssh "$BUILD_HOST" "docker run --rm -i --entrypoint python $IMAGE - freeze --source $(printf '%q' "$SOURCE")" \
    < "$MODULE" > "$NEW_LOCK"; then
  echo "ERROR: freezing $IMAGE failed -- the lock is NOT written." >&2
  exit 2
fi
if ! "$PYTHON" "$MODULE" validate "$NEW_LOCK"; then
  echo "ERROR: the frozen set of $IMAGE is not a usable lock -- the lock is NOT written." >&2
  exit 2
fi

# --- 5. diff + replace ----------------------------------------------------------------
log "changes against the committed lock"
old="$LOCK"; [[ -f "$old" ]] || old=/dev/null
"$PYTHON" "$MODULE" diff "$old" "$NEW_LOCK"
cp "$NEW_LOCK" "$LOCK"
echo
echo "Written: src/backend/constraints.lock.txt (NOT committed). Put the summary above into the commit message."
