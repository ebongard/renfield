#!/usr/bin/env bash
#
# Run the backend suite INSIDE a built backend image -- the package set that
# ships -- with this checkout's code (#1788). The dev container on the build
# box drifts from the shipped image (months-old packages); a green run there
# proves the wrong set. This is the run that counts for package-sensitive
# changes and the acceptance run of every lock refresh.
#
# Usage:
#   bin/test-in-image.sh --image <ref> [--suffix <name>] [--workers N] [--allow-drift] [--dry-run] [-- <pytest args>]
#
#   --image      an image that is ALREADY on the build box (never pulled), e.g.
#                $RENFIELD_REGISTRY/backend:<tag> right after the build
#   --suffix     the run's own database renfield_test_<suffix> (default
#                imgtest_<epoch>); lowercase letters, digits, underscore, <= 40,
#                no 'prod'/'live'. Never the shared renfield_test, no lock dir.
#   --workers N  pytest-xdist workers (each its own database); 4 for the full
#                suite (~6-7 min plus ~1 min pip install of the test tools)
#   --allow-drift  test even when the image does not match the tree's
#                constraints.lock.txt (only the lock refresh needs this)
#   --dry-run    print the rsync/ssh steps, run nothing
#   -- <args>    pytest arguments, paths under /work (default: /work/tests/backend -q)
#
# Needs RENFIELD_BUILD_HOST. The tree goes to <build-host>:/tmp/renfield-imgtest-<suffix>/
# (src/backend tests bin config deploy k8s docker-compose*.yml) and is removed after
# the run by bin/lib/run-suite-in-image.sh, which does the work on the box.
# Exit code: the suite's; 2 bad call / image missing; 3 the image drifts from the lock.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="" SUFFIX="" WORKERS="" ALLOW_DRIFT=0 DRY_RUN=0
PYTEST_ARGS=()

need_value() {
  [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { echo "ERROR: $1 needs a value" >&2; exit 2; }
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --image)       need_value "$@"; IMAGE="$2"; shift 2 ;;
    --suffix)      need_value "$@"; SUFFIX="$2"; shift 2 ;;
    --workers)     need_value "$@"; WORKERS="$2"; shift 2 ;;
    --allow-drift) ALLOW_DRIFT=1; shift ;;
    --dry-run)     DRY_RUN=1; shift ;;
    -h|--help)     sed -n '2,27p' "$0"; exit 0 ;;
    --)            shift; PYTEST_ARGS=("$@"); break ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

[[ -n "$IMAGE" ]] || { echo "ERROR: --image is required" >&2; exit 2; }
# The image ref reaches a remote shell: only what a docker reference holds.
[[ "$IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]] || { echo "ERROR: --image '$IMAGE' is not a plain image reference" >&2; exit 2; }
SUFFIX="${SUFFIX:-imgtest_$(date +%s)}"
# The same rule as bin/run-backend-tests.sh, every character spelled out (a
# range follows the locale's collation).
case "$SUFFIX" in
  *[!abcdefghijklmnopqrstuvwxyz0123456789_]*|_*|*prod*|*live*)
    echo "REFUSED: --suffix must be lowercase letters, digits and underscore, start with a letter or digit, and contain neither 'prod' nor 'live'." >&2
    exit 2 ;;
esac
if [[ ${#SUFFIX} -gt 40 ]]; then
  echo "REFUSED: --suffix is longer than 40 characters." >&2
  exit 2
fi
if [[ -n "$WORKERS" ]]; then
  case "$WORKERS" in
    *[!0123456789]*|0*) echo "REFUSED: --workers must be a number from 1 to 16." >&2; exit 2 ;;
  esac
  [[ "$WORKERS" -le 16 ]] || { echo "REFUSED: --workers must be a number from 1 to 16." >&2; exit 2; }
fi
[[ ${#PYTEST_ARGS[@]} -gt 0 ]] || PYTEST_ARGS=(/work/tests/backend -q)

# Required only once the arguments are parsed: --help must work without it.
BUILD_HOST="${RENFIELD_BUILD_HOST:?set RENFIELD_BUILD_HOST, e.g. export RENFIELD_BUILD_HOST=user@build-box.example}"

REMOTE="/tmp/renfield-imgtest-$SUFFIX"

# Each pytest argument stays one word on the remote side.
quoted_args=""
for arg in "${PYTEST_ARGS[@]}"; do
  quoted_args="$quoted_args $(printf '%q' "$arg")"
done
remote_cmd="bash $REMOTE/bin/lib/run-suite-in-image.sh $IMAGE $SUFFIX '$WORKERS' $ALLOW_DRIFT --$quoted_args"

rsync_cmd=(rsync -az --delete -R
  --exclude=/src/backend/satellite/ --exclude=/src/backend/wakeword-models/
  --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.pyc' --exclude=node_modules)

if [[ $DRY_RUN == 1 ]]; then
  echo "  [dry-run] ssh $BUILD_HOST: docker image inspect $IMAGE"
  echo "  [dry-run] rsync src/backend tests bin config deploy k8s docker-compose*.yml -> $BUILD_HOST:$REMOTE/"
  echo "  [dry-run] ssh $BUILD_HOST: $remote_cmd"
  exit 0
fi

echo "=== in-image suite: $IMAGE (database renfield_test_$SUFFIX) ==="
# Never pull: a tag that is not built yet, and ~4 GB.
if ! ssh "$BUILD_HOST" "docker image inspect $IMAGE >/dev/null 2>&1" < /dev/null; then
  echo "ERROR: $IMAGE is not on $BUILD_HOST -- build it first (nothing is pulled)." >&2
  exit 2
fi

ssh "$BUILD_HOST" "rm -rf $REMOTE && mkdir -p $REMOTE" < /dev/null
(
  cd "$REPO_ROOT"
  shopt -s nullglob
  compose_files=(docker-compose*.yml)
  "${rsync_cmd[@]}" src/backend tests bin config deploy k8s "${compose_files[@]}" "$BUILD_HOST:$REMOTE/"
) || { ssh "$BUILD_HOST" "rm -rf $REMOTE" < /dev/null || true; echo "ERROR: copying the tree to $BUILD_HOST failed." >&2; exit 2; }

set +e
ssh "$BUILD_HOST" "$remote_cmd" < /dev/null
rc=$?
set -e
echo "=== in-image suite: exit $rc ==="
exit "$rc"
