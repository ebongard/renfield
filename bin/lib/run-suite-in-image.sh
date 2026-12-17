#!/usr/bin/env bash
#
# The build-box half of bin/test-in-image.sh (#1788). Runs the backend suite
# INSIDE a built image -- the package set that ships -- with the code of the
# tree it was copied with. Started by bin/test-in-image.sh over ssh; not meant
# to be called by hand.
#
#   run-suite-in-image.sh <image> <suffix> <workers|""> <allow_drift 0|1> -- [pytest args]
#
# The tree is the directory two levels above this file
# (/tmp/renfield-imgtest-<suffix>/ on the box). It is mounted at /work.
#
# What it does:
#   1. a throwaway container per run (renfield-imgtest-<suffix>) on the dev
#      stack's network, with exactly the environment compose gave the dev
#      container (its env MINUS the env of its image: DATABASE_URL, REDIS_URL,
#      secrets -- never PATH/PYTHON_* of the old image). The dev container
#      itself is only inspected, never touched. Of its mounts it gets exactly
#      the secret files (/run/secrets/*: SECRET_KEY & co., read by the
#      settings) and the model caches (Hugging Face, whisper, piper), all
#      READ-ONLY -- never --volumes-from, which would also lay the box
#      checkout over /app and the dev /tests over the tree under test.
#   2. lock parity of the image against the TREE's constraints.lock.txt. Drift
#      -> exit 3 (unless allow_drift=1: the lock refresh tests a new set).
#   3. installs requirements-test.txt constrained by the image's OWN set, then
#      checks that no runtime package moved (exit 3 otherwise), then runs
#      bin/run-backend-tests.sh with RENFIELD_TEST_DB_SUFFIX=<suffix> -- a
#      database of its own, never the shared renfield_test.
#   Exit code: pytest's (via run-backend-tests.sh); 2 bad call; 3 drift.
#
# Cleanup on every exit (also HUP/INT/TERM/PIPE): the container, the env file
# (mode 0600, never printed) and the tree copy.
set -uo pipefail

IMAGE="${1:?image}"; SUFFIX="${2:?suffix}"; WORKERS="${3-}"; ALLOW_DRIFT="${4:-0}"
shift 4 || exit 2
[[ "${1:-}" == "--" ]] && shift

DEV_CONTAINER="${RENFIELD_IMGTEST_DEV_CONTAINER:-renfield-backend}"
WORK="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NAME="renfield-imgtest-$SUFFIX"
LOCK_IN_WORK="/work/src/backend/constraints.lock.txt"
ENV_FILE=""
CHILD=""

case "$SUFFIX" in
  *[!abcdefghijklmnopqrstuvwxyz0123456789_]*|_*|*prod*|*live*)
    echo "REFUSED: bad suffix '$SUFFIX'" >&2; exit 2 ;;
esac
case "$(basename "$WORK")" in
  renfield-imgtest-*) ;;
  *) echo "REFUSED: $WORK is not a renfield-imgtest-* copy -- not removing it afterwards, not running." >&2; exit 2 ;;
esac

cleanup() {
  local rc=$?
  trap - EXIT HUP INT TERM PIPE
  [[ -n "$CHILD" ]] && kill "$CHILD" 2>/dev/null
  docker rm -f "$NAME" >/dev/null 2>&1
  [[ -n "$ENV_FILE" ]] && rm -f "$ENV_FILE"
  # Files pytest wrote inside the container belong to root; hand them back
  # before removing the copy.
  if ! rm -rf "$WORK" 2>/dev/null; then
    docker run --rm -v "$WORK:/work" --entrypoint chown "$IMAGE" -R "$(id -u):$(id -g)" /work >/dev/null 2>&1
    rm -rf "$WORK"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
trap 'exit 141' PIPE

# --- 1. environment and network of the dev stack ------------------------------
if ! dev_image="$(docker inspect --format '{{.Image}}' "$DEV_CONTAINER" 2>/dev/null)"; then
  echo "ERROR: the dev container $DEV_CONTAINER is not there -- its environment (DATABASE_URL ...) and network are needed." >&2
  exit 2
fi
umask 077
ENV_FILE="$(mktemp /tmp/renfield-imgtest-env.XXXXXX)"
# Sorted lines of the container env MINUS the lines its image defines: exactly
# what compose supplied.
container_env="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$DEV_CONTAINER" | LC_ALL=C sort -u)"
image_env="$(docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$dev_image" | LC_ALL=C sort -u)"
LC_ALL=C comm -23 <(printf '%s\n' "$container_env") <(printf '%s\n' "$image_env") | grep -v '^$' > "$ENV_FILE" || true
if ! grep -q '^DATABASE_URL=' "$ENV_FILE"; then
  echo "ERROR: $DEV_CONTAINER supplies no DATABASE_URL -- the suite would have no database." >&2
  exit 2
fi
network="$(docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{println $k}}{{end}}' "$DEV_CONTAINER" | grep -m1 . || true)"
if [[ -z "$network" ]]; then
  echo "ERROR: $DEV_CONTAINER is on no network." >&2
  exit 2
fi
# The secret files and model caches of the dev container, read-only. One
# "type|name|source|destination" line per mount; anything else is ignored.
MODEL_CACHES=" /root/.cache/huggingface /root/.cache/whisper /root/.local/share/piper "
mount_args=()
while IFS='|' read -r m_type m_name m_source m_dest; do
  [[ -n "$m_dest" ]] || continue
  case "$m_dest" in
    /run/secrets/*) ;;
    *) [[ "$MODEL_CACHES" == *" $m_dest "* ]] || continue ;;
  esac
  if [[ "$m_type" == volume ]]; then m_from="$m_name"; else m_from="$m_source"; fi
  [[ -n "$m_from" ]] && mount_args+=(-v "$m_from:$m_dest:ro")
done < <(docker inspect --format '{{range .Mounts}}{{.Type}}|{{.Name}}|{{.Source}}|{{.Destination}}{{println}}{{end}}' "$DEV_CONTAINER")

echo "image:    $IMAGE"
echo "network:  $network   env: $(wc -l < "$ENV_FILE" | tr -d ' ') variables from $DEV_CONTAINER (not shown)"
echo "mounts:   $(( ${#mount_args[@]} / 2 )) read-only (secret files + model caches of $DEV_CONTAINER)"
echo "database: renfield_test_$SUFFIX${WORKERS:+ (x$WORKERS workers)}"

# --- 2. lock parity: is this the set the tree's lock describes? ---------------
lock_out="$(docker run --rm -v "$WORK:/work:ro" --entrypoint python "$IMAGE" \
  /work/src/backend/utils/dependency_lock.py check "$LOCK_IN_WORK" --max-lines 20 2>&1)"
lock_rc=$?
printf '%s\n' "$lock_out"
lock_result="$(sed -n 's/^RENFIELD_LOCK_CHECK result=\([a-z]*\) .*/\1/p' <<< "$lock_out" | tail -n 1)"
if [[ "$lock_result" == "parity" && $lock_rc == 0 ]]; then
  echo "lock:     parity -- the image runs the locked set"
elif [[ "$lock_result" == "drift" && "$ALLOW_DRIFT" == 1 ]]; then
  echo "lock:     drift ALLOWED (--allow-drift) -- testing the image's own set"
elif [[ "$lock_result" == "drift" ]]; then
  echo "ERROR: $IMAGE does not run the set of constraints.lock.txt (see above) -- a green run would prove the wrong set. Not testing." >&2
  echo "       (bin/refresh-backend-lock.sh tests a new set; it passes --allow-drift)" >&2
  exit 3
else
  echo "ERROR: the lock check in $IMAGE gave no usable answer (rc=$lock_rc) -- not testing." >&2
  exit 3
fi

# --- 3. the suite, in a throwaway container -------------------------------------
# Test tools are constrained by the image's OWN frozen set, not by the tree's
# lock: under --allow-drift the two differ, and a constraint from the old lock
# would let pip downgrade a runtime package. After the install the set must
# be unchanged except for additions (--allow-unlocked); a moved runtime
# package means the run would test a mutated set -> exit 3.
# shellcheck disable=SC2016  # expanded by the container's sh, not here
inner='set -e
python /work/src/backend/utils/dependency_lock.py freeze --source imgtest > /tmp/image.lock
grep -v "^[[:space:]]*-r" /work/src/backend/requirements-test.txt > /tmp/requirements-test.txt
pip install -q --no-cache-dir --disable-pip-version-check -r /tmp/requirements-test.txt --constraint /tmp/image.lock
python /work/src/backend/utils/dependency_lock.py check /tmp/image.lock --allow-unlocked --max-lines 20 || {
  echo "ERROR: installing the test tools moved a runtime package -- not testing a mutated set." >&2
  exit 3
}
exec sh /work/bin/run-backend-tests.sh /work "$@"'

run_args=(--rm --name "$NAME" --network "$network" --env-file "$ENV_FILE"
  -e PYTHONDONTWRITEBYTECODE=1 -e "RENFIELD_TEST_DB_SUFFIX=$SUFFIX")
[[ -n "$WORKERS" ]] && run_args+=(-e "RENFIELD_TEST_WORKERS=$WORKERS")
[[ ${#mount_args[@]} -gt 0 ]] && run_args+=("${mount_args[@]}")
run_args+=(-v "$WORK:/work" --entrypoint sh "$IMAGE" -c "$inner" sh "$@")

# In the background + wait: a signal then reaches the trap at once, and the
# trap removes the container instead of waiting for the suite to finish.
docker run "${run_args[@]}" < /dev/null &
CHILD=$!
wait "$CHILD"
rc=$?
CHILD=""
echo "in-image suite: exit $rc"
exit "$rc"
