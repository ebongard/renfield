#!/usr/bin/env bash
#
# Renfield backend/frontend production deploy — codifies the mechanical backbone
# of the deploy-production skill (.claude/skills/deploy-production/SKILL.md),
# which stays the source of truth for the "why" and for everything this script
# DELIBERATELY does NOT do (see below).
#
# What it does (idempotent, re-runnable):
#   1. rsync the build contexts to the .159 build box
#   2. build + push the backend and/or frontend image to Harbor
#   2a. LOCK PARITY (always, backend): the built image must run exactly the set
#      of src/backend/constraints.lock.txt -- fail-closed, before the push
#      (#1788). Opt-in --test-in-image runs the full suite IN the built image
#      before the push (bin/test-in-image.sh, ~7-8 min).
#   2b. PREFLIGHT GATE: alembic head IN THE BUILT IMAGE vs. the running DB —
#      abort when they diverge and --migrate is not set (issue #1392). The
#      same per migration chain of every plugin the instance loads (#1742).
#   3. (optional, --migrate) run the alembic-upgrade Job with the NEW image,
#      BEFORE the rollout, and verify it completed (core chain, then the
#      plugin chains)
#   4. `set image` + `rollout status` for the changed deployments
#   5. smoke test (/health, alembic current, live image tags)
#   6. clean the staging dir + prune old images on .159
#
# What it deliberately does NOT do (keep these manual — see the skill):
#   - SATELLITE deploys. Pi Zero SD cards brick on a bad restart (skill CRITICAL
#     SAFETY). Provision/restart satellites by hand with the satellite-deploy agent.
#   - voice-server / dlna-mcp / samsung-mcp images (separate repos + cadence).
#   - Harbor 504 retry judgment on the big deps layer (the skill documents it).
#   - Inventing version tags — you pass them in.
#
# Usage:
#   bin/deploy-production.sh --backend-tag 2026-06-25-satsec --frontend-tag v2.15.29 --migrate
#   bin/deploy-production.sh --backend-tag 2026-06-26-foo --skip-frontend          # backend only
#   bin/deploy-production.sh --frontend-tag v2.15.30 --skip-backend                # frontend only
#   bin/deploy-production.sh --backend-tag x --frontend-tag y --dry-run            # print, don't run
#   bin/deploy-production.sh --backend-tag x --skip-frontend --skip-migration-gate # bypass the gate (last resort)
#   bin/deploy-production.sh --backend-tag x --skip-frontend --test-in-image       # + full suite in the image
#
# Conventions (from the live cluster): backend tags are date-based
# (YYYY-MM-DD-label), frontend tags are semver (vX.Y.Z). Both also get :latest.
set -euo pipefail

# --- config -----------------------------------------------------------------
KCTX="${RENFIELD_KCTX:-renfield-private}"
NS="${RENFIELD_NS:-renfield}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib/backend-build-extras.sh
. "$REPO_ROOT/bin/lib/backend-build-extras.sh"
# shellcheck source=lib/plugin-migration-gate.sh
. "$REPO_ROOT/bin/lib/plugin-migration-gate.sh"

# --- args -------------------------------------------------------------------
BACKEND_TAG="" FRONTEND_TAG="" DO_MIGRATE=0 DRY_RUN=0 SKIP_BACKEND=0 SKIP_FRONTEND=0 SKIP_MIGRATION_GATE=0
TEST_IN_IMAGE=0
# An option's value must be present and must not be the next flag:
# `--backend-tag --help` used to take "--help" as the tag and start a deploy.
need_value() {
  [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { echo "ERROR: $1 needs a value" >&2; exit 2; }
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --backend-tag)   need_value "$@"; BACKEND_TAG="$2"; shift 2 ;;
    --frontend-tag)  need_value "$@"; FRONTEND_TAG="$2"; shift 2 ;;
    --migrate)       DO_MIGRATE=1; shift ;;
    --dry-run)       DRY_RUN=1; shift ;;
    --skip-backend)  SKIP_BACKEND=1; shift ;;
    --skip-frontend) SKIP_FRONTEND=1; shift ;;
    # Deliberate bypass of the 2b gate. It exists so a probe that CANNOT answer
    # (build box unreachable, old pod already gone) does not leave the operator
    # with no way forward — but it has to be typed, which is the whole point:
    # the failure mode of #1392 was a gate that nobody had to think about.
    --skip-migration-gate) SKIP_MIGRATION_GATE=1; shift ;;
    # Opt-in: the full backend suite inside the built image, before the push.
    --test-in-image) TEST_IN_IMAGE=1; shift ;;
    -h|--help)       sed -n '2,41p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

# Required, but only once the arguments are parsed: `--help` must be readable
# without first setting the variable the help is meant to explain (#1399).
REGISTRY="${RENFIELD_REGISTRY:?set RENFIELD_REGISTRY, e.g. export RENFIELD_REGISTRY=your-registry.example/renfield}"
# The build box (ssh target). Required like the registry: the real host stays out of the repo.
BUILD_HOST="${RENFIELD_BUILD_HOST:?set RENFIELD_BUILD_HOST, e.g. export RENFIELD_BUILD_HOST=user@build-box.example}"

[[ $SKIP_BACKEND == 0 && -z "$BACKEND_TAG" ]] && { echo "ERROR: --backend-tag required (or --skip-backend)"; exit 2; }
[[ $SKIP_FRONTEND == 0 && -z "$FRONTEND_TAG" ]] && { echo "ERROR: --frontend-tag required (or --skip-frontend)"; exit 2; }

STAGING="/tmp/renfield-build-${BACKEND_TAG:-$FRONTEND_TAG}"
KUBECTL=(kubectl --context "$KCTX" -n "$NS")

# --- helpers ----------------------------------------------------------------
log() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
run() { if [[ $DRY_RUN == 1 ]]; then printf '  [dry-run] %s\n' "$*"; else eval "$@"; fi; }
# Run a command on the build host. The command is passed to ssh as ONE argument,
# so the REMOTE shell does all the quoting — a payload containing single quotes
# (e.g. the prune's `--format '{{.Repository}}:{{.Tag}}'`) no longer breaks the
# way the old `run "ssh $HOST '$*'"` nested-single-quoting did under `eval`
# + `set -e` (which exited the script non-zero AFTER a successful deploy).
on_build() {
  if [[ $DRY_RUN == 1 ]]; then printf '  [dry-run] ssh %s: %s\n' "$BUILD_HOST" "$*"
  else ssh "$BUILD_HOST" "$*"; fi
}

# The startup plugins the target instance names, as one comma-separated list
# of "module[:callable]" specs: PLUGIN_MODULE and PLUGIN_MODULES from the
# ConfigMap renfield-env and from the optional Secret renfield-env-private.
# Read-only. Fails when the ConfigMap cannot be read -- "no plugins" and "could
# not ask" must stay distinguishable for the migration gate. A Secret that
# does not exist is fine (--ignore-not-found); one that cannot be read is not.
instance_plugin_specs() {
  local secret key value all=""
  for key in PLUGIN_MODULE PLUGIN_MODULES; do
    value="$("${KUBECTL[@]}" get cm renfield-env -o "jsonpath={.data.$key}" 2>/dev/null)" || return 1
    all="$all,$value"
    secret="$("${KUBECTL[@]}" get secret renfield-env-private --ignore-not-found -o "jsonpath={.data.$key}" 2>/dev/null)" || return 1
    if [[ -n "$secret" ]]; then
      value="$(printf '%s' "$secret" | base64 -d 2>/dev/null)" || return 1
      all="$all,$value"
    fi
  done
  # One spec per line, trimmed, deduplicated in order, joined by commas.
  printf '%s' "$all" | tr ',' '\n' | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//' \
    | awk 'NF && !seen[$0]++' | paste -sd, -
}

# --- preflight --------------------------------------------------------------
log "preflight"
if ! git -C "$REPO_ROOT" diff --quiet || ! git -C "$REPO_ROOT" diff --cached --quiet; then
  echo "WARNING: working tree has uncommitted changes — the image will include them."
fi
echo "commit:   $(git -C "$REPO_ROOT" rev-parse --short HEAD) ($(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD))"
echo "backend:  $([[ $SKIP_BACKEND == 1 ]] && echo SKIP || echo "$BACKEND_TAG")"
echo "frontend: $([[ $SKIP_FRONTEND == 1 ]] && echo SKIP || echo "$FRONTEND_TAG")"
echo "migrate:  $DO_MIGRATE   dry-run: $DRY_RUN"
run "${KUBECTL[*]} version --output=json >/dev/null"  # cluster reachable?

# --- 1. rsync build contexts ------------------------------------------------
log "rsync build contexts → $BUILD_HOST:$STAGING"
on_build "rm -rf $STAGING; mkdir -p $STAGING/src/backend $STAGING/src/frontend"
RSYNC="rsync -az --delete"
if [[ $SKIP_BACKEND == 0 ]]; then
  run "$RSYNC --exclude='__pycache__' --exclude='.pytest_cache' --exclude='*.pyc' \
    --exclude='.coverage' --exclude='htmlcov' --exclude='.env' --exclude='.env.local' \
    --exclude='secrets/' --exclude='Users/' \
    $REPO_ROOT/src/backend/ $BUILD_HOST:$STAGING/src/backend/"
  # wakeword models + satellite source (bundled into the backend image). The
  # commands come from bin/lib/backend-build-extras.sh, shared with the compose
  # stager bin/stage-backend-build.sh (#1359). The list is read on FD 3, not
  # stdin, so a command that reads stdin cannot swallow the rest of the list.
  while IFS= read -r -u 3 _extras_cmd; do
    run "$_extras_cmd"
  done 3< <(backend_extras_rsync_cmds "$REPO_ROOT" "$BUILD_HOST:$STAGING/src/backend")
  # Extra top-level Python packages from OUTSIDE this repo (e.g. a private
  # plugin named in PLUGIN_MODULES). Colon-separated package DIRECTORIES; each
  # lands at src/backend/<basename> → /app/<basename>, importable. Staging from
  # the canonical source here replaces a hand-copied, gitignored package in the
  # working tree — which a worktree checkout does not have and which goes stale.
  if [[ -n "${RENFIELD_BACKEND_EXTRA_PACKAGES:-}" ]]; then
    IFS=':' read -r -a _extra_pkgs <<< "$RENFIELD_BACKEND_EXTRA_PACKAGES"
    for pkg in "${_extra_pkgs[@]}"; do
      [[ -d "$pkg" ]] || { echo "ERROR: RENFIELD_BACKEND_EXTRA_PACKAGES entry is not a directory: $pkg" >&2; exit 2; }
      run "$RSYNC --exclude='__pycache__' --exclude='*.pyc' --exclude='*.egg-info' \
        ${pkg%/}/ $BUILD_HOST:$STAGING/src/backend/$(basename "${pkg%/}")/"
    done
  fi
fi
if [[ $SKIP_FRONTEND == 0 ]]; then
  run "$RSYNC --exclude='node_modules' --exclude='dist' --exclude='.vite' \
    --exclude='.cache' --exclude='.env' --exclude='.env.local' \
    $REPO_ROOT/src/frontend/ $BUILD_HOST:$STAGING/src/frontend/"
fi

# --- 2. build + push --------------------------------------------------------
if [[ $SKIP_BACKEND == 0 ]]; then
  log "build backend:$BACKEND_TAG"
  on_build "set -e; cd $STAGING/src/backend && \
    docker build -q -t $REGISTRY/backend:latest -t $REGISTRY/backend:$BACKEND_TAG -f Dockerfile ."

  # 2a. Lock parity, BEFORE the push (#1788). The Dockerfile installs with
  # constraints.lock.txt as a second constraint, so the built set must equal the
  # lock the image carries (/app/constraints.lock.txt). It does not when a
  # requirement was added without a refresh (UNLOCKED) or a pin cannot hold
  # (MOVED) -- then this deploy would ship a set no suite has seen.
  # Judged by the probe's closing line, never by an exit code alone: no line
  # (ssh dropped, docker error, an image without the lock) is a refusal, not a
  # pass. No bypass flag: every cause is fixed by a commit.
  log "lock parity: backend:$BACKEND_TAG against its constraints.lock.txt"
  if [[ $DRY_RUN == 1 ]]; then
    printf '  [dry-run] ssh %s: docker run --rm -i --entrypoint python %s - check /app/constraints.lock.txt < src/backend/utils/dependency_lock.py\n' \
      "$BUILD_HOST" "$REGISTRY/backend:$BACKEND_TAG"
  else
    lock_rc=0
    lock_out="$(ssh "$BUILD_HOST" "docker run --rm -i --entrypoint python $REGISTRY/backend:$BACKEND_TAG - check /app/constraints.lock.txt --max-lines 40" \
      < "$REPO_ROOT/src/backend/utils/dependency_lock.py" 2>&1)" || lock_rc=$?
    printf '%s\n' "$lock_out"
    lock_result="$(sed -n 's/^RENFIELD_LOCK_CHECK result=\([a-z]*\) .*/\1/p' <<< "$lock_out" | tail -n 1)"
    if [[ "$lock_result" == "parity" && $lock_rc == 0 ]]; then
      echo "  OK: the image runs exactly the locked set."
    elif [[ "$lock_result" == "drift" ]]; then
      echo "ERROR: the build resolved packages outside constraints.lock.txt (see above) — NOT pushed." >&2
      echo "       Run bin/refresh-backend-lock.sh (--keep after adding a requirement, --upgrade to move pins) and commit the lock." >&2
      exit 1
    else
      echo "ERROR: the lock check gave no usable answer (rc=$lock_rc, no closing line) — NOT pushed. When in doubt, nothing ships." >&2
      exit 1
    fi
  fi

  # Plugin guard, BEFORE the push: every package the target instance loads via
  # PLUGIN_MODULES (ConfigMap renfield-env + Secret renfield-env-private) must
  # be importable in the image just built. A missing package does not stop the
  # backend — the loader logs and carries on — so without this check the
  # plugin is silently dead from the next rollout on. It happened four times.
  if [[ $DRY_RUN == 1 ]]; then
    printf '  [dry-run] verify PLUGIN_MODULES of %s importable in backend:%s\n' "$NS" "$BACKEND_TAG"
  else
    # The top-level package of every spec. Built with `awk`, not `grep -v`:
    # for an instance that names NO plugin `grep` finds nothing, exits 1, and
    # under `pipefail` + `set -e` that ended the deploy right here, silently,
    # between build and push (found while adding the plugin gate, #1742).
    guard_specs="$(instance_plugin_specs)" \
      || { echo "ERROR: PLUGIN_MODULES of $NS cannot be read (ConfigMap renfield-env / Secret renfield-env-private) — NOT pushed." >&2; exit 1; }
    plugin_pkgs="$(printf '%s' "$guard_specs" | tr ',' '\n' | sed -E 's/[:.].*$//' | awk 'NF && !seen[$0]++' | tr '\n' ' ')"
    if [[ -n "${plugin_pkgs// /}" ]]; then
      log "verify plugin packages importable: $plugin_pkgs"
      on_build "docker run --rm $REGISTRY/backend:$BACKEND_TAG python3 -c \
        'import importlib.util, sys; m = [p for p in sys.argv[1:] if importlib.util.find_spec(p) is None]; print(\"missing: \" + (\" \".join(m) or \"none\")); sys.exit(1 if m else 0)' \
        $plugin_pkgs" \
        || { echo "ERROR: $NS loads PLUGIN_MODULES packages the image lacks — NOT pushed. Stage them via RENFIELD_BACKEND_EXTRA_PACKAGES." >&2; exit 1; }
    fi
  fi

  # Opt-in: the full suite in the image that is about to ship. Off by default
  # because it costs ~7-8 min; the package set only changes at a lock refresh,
  # which always runs it, and 2a proves every deploy ships that tested set.
  if [[ $TEST_IN_IMAGE == 1 ]]; then
    log "full suite in backend:$BACKEND_TAG (--test-in-image)"
    test_args=(--image "$REGISTRY/backend:$BACKEND_TAG" --workers 4)
    if [[ $DRY_RUN == 1 ]]; then test_args+=(--dry-run); fi
    "$REPO_ROOT/bin/test-in-image.sh" "${test_args[@]}" \
      || { echo "ERROR: the suite is red in backend:$BACKEND_TAG — NOT pushed." >&2; exit 1; }
  else
    echo "  in-image suite: skipped (opt-in: --test-in-image)"
  fi

  log "push backend:$BACKEND_TAG"
  on_build "set -e; docker push -q $REGISTRY/backend:$BACKEND_TAG && docker push -q $REGISTRY/backend:latest"
fi
if [[ $SKIP_FRONTEND == 0 ]]; then
  log "build + push frontend:$FRONTEND_TAG"
  on_build "set -e; cd $STAGING/src/frontend && \
    docker build -q --build-arg VITE_FEATURE_VOICE_STREAM=true --build-arg VITE_BUILD_STAMP=$FRONTEND_TAG -t $REGISTRY/frontend:latest -t $REGISTRY/frontend:$FRONTEND_TAG -f Dockerfile . && \
    docker push -q $REGISTRY/frontend:$FRONTEND_TAG && docker push -q $REGISTRY/frontend:latest"
fi

# --- 2b. preflight gate: the alembic head IN THE IMAGE vs. the running DB ----
# The image is pushed, but NOTHING is rolled out yet -- the last point at which
# aborting is free.
#
# Why it exists (#1392): `--migrate` is a switch the operator has to set, and
# whoever forgets it gets no hint but an outage. On 2026-10-11, about 35 minutes
# of production damage on the household: the PR contained no migration, but the
# image is built from `main`, and `pc20260929_kg_validity` lay there. The ORM
# selects every column unconditionally -> a raw SQLAlchemy error including the
# SQL on the page, KG extraction dead. `/health/ready` reported `healthy`
# throughout; the browser E2E alone found it.
#
# 🛑 The gate DOES NOT MIGRATE by itself. A migration is a decision -- a silent
# rollout past it is not.
#
# 🛑 And it does NOT let anything through when the situation is unclear: if
# either of the two queries fails, it aborts (except in --dry-run, which must
# not change anything). A gate that opens when in doubt is exactly the defect
# this issue was written against.

# Takes the output of `alembic heads`/`alembic current` on stdin and prints ONE
# revision per line. Both commands write INFO lines to the same stream, the
# image adds a Pydantic warning, and annotations stand in parentheses
# (`(head)`, `(branchlabel)`). Deliberately grep-INDEPENDENT of file names:
# file names do NOT carry the revision -- `pc20260929_kg_relation_validity.py`
# holds the revision `pc20260929_kg_validity`, and that very mix-up reassured
# the operator a second time on 2026-10-11.
# Deliberately without `mapfile`/arrays: macOS ships bash 3.2, and this script
# is started from the laptop -- a bash 4 builtin would be a gate that does not
# even run on the operator's machine.
alembic_revs() {
  # Two traps at once, and they pull in different directions:
  #
  # 1. NOISE. `alembic` writes INFO lines and the image a Pydantic warning.
  #    `tr -d '[:blank:]'` glues such a line into ONE token that fails on
  #    parentheses and dots -- that is the reason the gluing happens here.
  #    Split on newlines instead and you get `INFO` and `Context` delivered as
  #    revision candidates (walked into it myself, 2026-10-11).
  # 2. TWO HEADS ON ONE LINE. That very same gluing joined
  #    `aaa111 (head) bbb222 (head)` into a phantom revision, which skipped the
  #    multiple-head abort and was read as "the DB is behind" -- so with
  #    --migrate it was let through (review finding, latent).
  #
  # The solution that carries both: break after a closing parenthesis FIRST
  # (only annotations like `(head)` carry one), THEN glue. The noise lines have
  # no parenthesis pairs followed by a blank and stay one line; two heads get
  # separated.
  sed -E 's/\)[[:blank:]]+/)\n/g' | sed -E 's/\([^)]*\)//g' | tr -d '[:blank:]' \
    | grep -E '^[0-9A-Za-z][0-9A-Za-z_-]{2,}$' || true
}
count_lines() { printf '%s' "$1" | grep -c . || true; }

# The gate's abort. In --dry-run it only SHOWS what it would do: a trial run
# changes nothing and therefore must not fail at the gate either -- it is the
# only way to rehearse the gate before a real deploy.
gate_abort() {
  if [[ $DRY_RUN == 1 ]]; then
    printf '  [dry-run] GATE WOULD ABORT: %s\n' "$1"
  else
    printf '\n\033[1;31mERROR: %s\033[0m\n' "$1" >&2
    echo "       Deliberate override (only once the situation is clear): --skip-migration-gate" >&2
    exit 1
  fi
}

if [[ $SKIP_BACKEND == 1 ]]; then
  : # no new backend image -- there is no head to compare against
elif [[ $SKIP_MIGRATION_GATE == 1 ]]; then
  log "Migration gate SKIPPED (--skip-migration-gate)"
  echo "  WARNING: the image's Alembic head was NOT checked against $NS." >&2
else
  log "Preflight gate: Alembic head in the image against $NS"
  IMAGE_REF="$REGISTRY/backend:$BACKEND_TAG"
  GATE_PROBED=1

  # Both queries run in --dry-run TOO: they only read, and a trial run that
  # does not execute the gate does not rehearse it either. Hence `ssh` directly
  # here instead of `on_build` (which only prints in --dry-run).
  # 🛑 First check WHETHER the image is there locally. Otherwise `docker run`
  # attempts a registry pull -- in a trial run against a tag that has not been
  # built yet that is the NORMAL CASE (build and push are only printed there),
  # and the gate reported an abort for it that would never occur in a real run.
  # On top of that a pull moves 4.08 GB. Measured in the review of 2026-10-11.
  #
  # In a real run the image MUST be there -- step 2 just built it. If it is
  # missing, something else went wrong, and then nothing gets rolled out.
  if ! ssh "$BUILD_HOST" "docker image inspect $IMAGE_REF >/dev/null 2>&1"; then
    if [[ $DRY_RUN == 1 ]]; then
      echo "  [dry-run] $IMAGE_REF is not on $BUILD_HOST — in a trial run the gate is therefore NOT testable."
      echo "  [dry-run] (in a real run step 2 has just built the image; a pull is deliberately avoided here)"
      GATE_PROBED=0
    else
      gate_abort "$IMAGE_REF is not on $BUILD_HOST after the build — build or push went wrong. Nothing is rolled out."
    fi
  fi

  IMG_HEADS=""
  if [[ $GATE_PROBED == 1 ]] && img_out="$(ssh "$BUILD_HOST" "docker run --rm $IMAGE_REF sh -c 'cd /app && python -m alembic heads' 2>&1")"; then
    IMG_HEADS="$(printf '%s\n' "$img_out" | alembic_revs)"
  elif [[ $GATE_PROBED == 1 ]]; then
    printf '%s\n' "$img_out" | tail -5 >&2
    gate_abort "Alembic head of $IMAGE_REF cannot be determined (docker error). When in doubt, NOTHING is rolled out."
    GATE_PROBED=0
  fi

  # The running database: the OLD pod, still running, reads `alembic_version`.
  # More robust than psql against the CNPG pod, whose name differs per
  # namespace.
  DB_REVS=""
  if [[ $GATE_PROBED == 1 ]] && db_out="$("${KUBECTL[@]}" exec deploy/backend -c backend -- sh -c 'cd /app && python -m alembic current' 2>&1)"; then
    DB_REVS="$(printf '%s\n' "$db_out" | alembic_revs)"
  elif [[ $GATE_PROBED == 1 ]]; then
    printf '%s\n' "$db_out" | tail -5 >&2
    gate_abort "Alembic revision of the database in $NS cannot be determined (no running backend pod?). When in doubt, NOTHING is rolled out."
    GATE_PROBED=0
  fi

  if [[ $GATE_PROBED == 1 ]]; then
    IMG_HEAD_COUNT="$(count_lines "$IMG_HEADS")"
    DB_REV_COUNT="$(count_lines "$DB_REVS")"
    IMG_HEAD="$(printf '%s' "$IMG_HEADS" | head -1)"
    DB_REV="$(printf '%s' "$DB_REVS" | head -1)"
    echo "  Image $IMAGE_REF"
    echo "        Head:     ${IMG_HEADS//$'\n'/ } (${IMG_HEAD_COUNT})"
    echo "  DB    $NS"
    echo "        Revision: ${DB_REVS//$'\n'/ } (${DB_REV_COUNT})"

    if [[ $IMG_HEAD_COUNT -eq 0 ]]; then
      gate_abort "No revision could be read from the output of \`alembic heads\` — format changed? Nothing is guessed."
    elif [[ $IMG_HEAD_COUNT -gt 1 ]]; then
      # A forked chain. Until now this was only checked when WRITING a
      # migration; here it stands on the rollout side.
      gate_abort "Several Alembic heads in the image (forked chain): ${IMG_HEADS//$'\n'/ }. Merge first (merge revision), then roll out."
    elif [[ $DB_REV_COUNT -ne 1 ]]; then
      # An empty or forked `alembic_version`. With --migrate the migration
      # step straightens it out; without it the situation is unclear.
      if [[ $DO_MIGRATE == 1 ]]; then
        echo "  WARNING: database revision in $NS unclear ($DB_REV_COUNT entries) — --migrate is set, the migration step runs before." >&2
      else
        gate_abort "Database revision in $NS unclear ($DB_REV_COUNT entries) — empty or forked \`alembic_version\`. Not rolling out."
      fi
    elif [[ "$IMG_HEAD" == "$DB_REV" ]]; then
      echo "  OK: image and database are at $IMG_HEAD — no migration pending."
    # The heads differ. The direction decides, and it is ASKED FOR, not
    # guessed from image tags or date-based names: if the image knows the DB
    # revision, then that revision lies in its chain and the DB is BEHIND (the
    # dangerous case). If it does not know it, the DB carries a revision this
    # image has never seen -- the usual case after a rollback.
    #
    # 🛑 THE PROBE IS CROSS-CHECKED AGAINST ITSELF. The first version asked
    # only `alembic show $DB_REV` and read EVERY non-zero return code as
    # "revision unknown" -> rollback branch -> WARNING -> rollout. That made an
    # `ssh` dropout (255), a docker error or an import error in the image
    # indistinguishable from "the DB is old" -- and the gate opened precisely
    # in the dangerous case. Measured in the review of 2026-10-11: a DB that
    # was behind plus a probe returning code 255 produced rc=0 and four
    # `set image` calls, so exactly the outage this gate was built against,
    # with one warning line in front of it.
    #
    # The image MUST know its own head. If it does not, the probe is broken,
    # not the database old. Both queries run in ONE `ssh`/`docker run` and
    # return their exit codes as text, so that "probe broken" stays
    # distinguishable from a finding.
    else
      probe_out="$(ssh "$BUILD_HOST" "docker run --rm $IMAGE_REF sh -c '
        cd /app
        python -m alembic show $IMG_HEAD >/dev/null 2>&1; echo \"head=\$?\"
        python -m alembic show $DB_REV  >/dev/null 2>&1; echo \"db=\$?\"
      '" 2>&1)" || probe_out="$probe_out"
      probe_head="$(printf '%s\n' "$probe_out" | sed -n 's/^head=\([0-9]\{1,\}\)$/\1/p' | head -1)"
      probe_db="$(printf '%s\n' "$probe_out" | sed -n 's/^db=\([0-9]\{1,\}\)$/\1/p' | head -1)"

      if [[ -z "$probe_head" || -z "$probe_db" ]]; then
        printf '%s\n' "$probe_out" | tail -5 >&2
        gate_abort "$(printf 'The direction probe did not answer (ssh/docker error?) — whether the database in %s is behind or ahead is therefore UNKNOWN.\n       When in doubt, NOTHING is rolled out. Alembic head in the image: %s, in the DB: %s.' "$NS" "$IMG_HEAD" "$DB_REV")"
      elif [[ "$probe_head" != "0" ]]; then
        gate_abort "$(printf 'The direction probe is BROKEN: the image does not know its OWN head %s (alembic show → %s).\n       So no conclusion can be drawn from a failure for %s. When in doubt, NOTHING is rolled out.' "$IMG_HEAD" "$probe_head" "$DB_REV")"
      elif [[ "$probe_db" == "0" ]]; then
        if [[ $DO_MIGRATE == 1 ]]; then
          echo "  Database is BEHIND ($DB_REV → $IMG_HEAD) — --migrate is set, the migration step runs before the rollout."
        else
          gate_abort "$(printf 'The database in %s is BEHIND the image — without --migrate this becomes an outage.\n       Alembic head in the image: %s\n       Alembic in the DB:         %s\n       The ORM selects every column unconditionally: a pod on this image fails on EVERY\n       query on the changed tables, and /health/ready keeps reporting healthy meanwhile.\n       → add --migrate (the migration then runs BEFORE the rollout).' "$NS" "$IMG_HEAD" "$DB_REV")"
        fi
      else
        # Permitted (the extra columns are nullable), but do not keep quiet about it.
        echo "  WARNING: the database in $NS carries $DB_REV — a revision this image does not know (head: $IMG_HEAD)." >&2
        echo "           This is a ROLLBACK to an older image. Permitted as long as the extra columns are nullable — check." >&2
      fi
    fi
  fi

  # --- the same question per PLUGIN chain (#1742) ----------------------------
  # A plugin with tables has its own Alembic chain and its own version table;
  # the core head says nothing about it. Which plugins: the ones the INSTANCE
  # names (ConfigMap + private Secret), loaded in the new image without a
  # database. Their revisions in the live database are read through the old
  # pod -- with a probe piped in from this checkout, because that pod may
  # predate plugin chains or not carry the plugin at all. The judgement itself
  # is bin/lib/plugin-migration-gate.sh, shared with the compose updater.
  # An instance that loads no plugin is done after the first query.
  if [[ $GATE_PROBED == 1 ]]; then
    plugin_specs=""
    if ! plugin_specs="$(instance_plugin_specs)"; then
      gate_abort "PLUGIN_MODULES of $NS cannot be read (ConfigMap renfield-env / Secret renfield-env-private) — which plugin chains to check is therefore UNKNOWN. Nothing is rolled out."
    elif [[ -z "$plugin_specs" ]]; then
      echo "  Plugins: $NS loads none — no plugin chain to check."
    elif ! [[ "$plugin_specs" =~ ^[A-Za-z0-9_.:,]+$ ]]; then
      gate_abort "PLUGIN_MODULES of $NS holds characters no module path has — not passing it to a shell."
    else
      echo "  Plugins of $NS: $plugin_specs"
      plugin_img_out="$(ssh "$BUILD_HOST" "docker run --rm -e PLUGIN_MODULES=$plugin_specs $IMAGE_REF sh -c 'cd /app && python -m utils.plugin_migrations describe' 2>&1")" || true
      if ! plugin_gate_read_image "$plugin_img_out"; then
        gate_abort "$PLUGIN_GATE_REASON"
      elif [[ -n "$PLUGIN_GATE_TABLES" ]]; then
        # $PLUGIN_GATE_TABLES is a checked, space-separated list of plain
        # identifiers; unquoted on purpose (one argument per table).
        # shellcheck disable=SC2086
        plugin_db_out="$("${KUBECTL[@]}" exec -i deploy/backend -c backend -- sh -c 'cd /app && python - "$@"' sh $PLUGIN_GATE_TABLES \
          < "$REPO_ROOT/src/backend/utils/plugin_db_revisions.py" 2>&1)" || true
        if ! plugin_gate_compare "$plugin_db_out" "$DO_MIGRATE"; then
          gate_abort "$PLUGIN_GATE_REASON"
        fi
      fi
    fi
  fi
fi

# --- 3. migrate (BEFORE rollout, with the new image) ------------------------
if [[ $DO_MIGRATE == 1 ]]; then
  # The Job runs the core chain and then the chain of every plugin the instance
  # loads (`python -m utils.plugin_migrations upgrade`); it fails when either does.
  log "alembic migration (new image, before rollout)"
  run "${KUBECTL[*]} delete job alembic-upgrade --ignore-not-found"
  # The public manifest carries the registry placeholder — substitute the real
  # registry + the freshly pushed tag at apply time (a raw apply fails the
  # image pull; bit the 2026-08-18 pdfsplit deploy).
  run "sed 's#your-registry.example/renfield/backend:latest#$REGISTRY/backend:${BACKEND_TAG:-latest}#' $REPO_ROOT/k8s/alembic-upgrade-job.yaml | ${KUBECTL[*]} apply -f -"
  if [[ $DRY_RUN == 0 ]]; then
    if ! "${KUBECTL[@]}" wait --for=condition=Complete job/alembic-upgrade --timeout=300s; then
      echo "ERROR: migration job did not complete — logs follow:" >&2
      "${KUBECTL[@]}" logs job/alembic-upgrade >&2 || true
      echo "(left the job in place; 'Multiple head revisions' = forked chain, fix-forward needed)" >&2
      exit 1
    fi
    "${KUBECTL[@]}" logs job/alembic-upgrade | grep -iE "running upgrade|no upgrade|error|RENFIELD_PLUGIN_" || true
    "${KUBECTL[@]}" delete job alembic-upgrade
  fi
fi

# --- 4. rollout (pinned tags → set image, not rollout restart) --------------
log "rollout"
if [[ $SKIP_BACKEND == 0 ]]; then
  run "${KUBECTL[*]} set image deploy/backend backend=$REGISTRY/backend:$BACKEND_TAG"
  run "${KUBECTL[*]} set image deploy/document-worker worker=$REGISTRY/backend:$BACKEND_TAG"  # container is 'worker'
  # EVERY deployment running the backend image, not just the two obvious ones.
  # meeting-worker and pdf-split-worker were skipped here for months and drifted
  # several tags behind on BOTH instances — harmless while migrations stayed
  # additive, but it is silent version skew that grows with every rollout, and
  # nothing reports it. Optional by design: an instance need not run them.
  for w in meeting-worker pdf-split-worker; do
    # The existence probe is a live call, so it must not run in a dry run — the
    # rest of a dry run touches nothing, and without a cluster it would report
    # both workers as absent, which is the opposite of informative.
    if [[ $DRY_RUN == 1 ]] || ${KUBECTL[*]} get deploy "$w" >/dev/null 2>&1; then
      run "${KUBECTL[*]} set image deploy/$w worker=$REGISTRY/backend:$BACKEND_TAG"
    else
      echo "  (no $w in $NS — skipped)"
    fi
  done
fi
[[ $SKIP_FRONTEND == 0 ]] && run "${KUBECTL[*]} set image deploy/frontend frontend=$REGISTRY/frontend:$FRONTEND_TAG"
if [[ $DRY_RUN == 0 ]]; then
  [[ $SKIP_BACKEND == 0 ]] && "${KUBECTL[@]}" rollout status deploy/backend --timeout=600s
  [[ $SKIP_BACKEND == 0 ]] && "${KUBECTL[@]}" rollout status deploy/document-worker --timeout=600s
  [[ $SKIP_FRONTEND == 0 ]] && "${KUBECTL[@]}" rollout status deploy/frontend --timeout=600s
fi

# --- 5. smoke test ----------------------------------------------------------
log "smoke test"
if [[ $DRY_RUN == 0 ]]; then
  "${KUBECTL[@]}" exec deploy/backend -c backend -- curl -sS http://localhost:8000/health | head -c 120; echo
  "${KUBECTL[@]}" exec deploy/backend -c backend -- alembic current 2>&1 | grep -vi INFO | tail -1
  "${KUBECTL[@]}" get deploy backend document-worker frontend \
    -o 'custom-columns=D:.metadata.name,IMG:.spec.template.spec.containers[0].image'
fi

# --- 5b. manifest drift (read-only, warn-only) --------------------------------
# After `set image` the live objects must still match the repo manifests (images
# excepted for the placeholder manifests). If they don't, the next routine
# `kubectl apply -f` regresses the instance — flag it now, never block the deploy.
log "manifest drift check (read-only)"
MANIFESTS_DIR="${RENFIELD_MANIFESTS_DIR:-}"
[[ -z "$MANIFESTS_DIR" && "$NS" == "renfield" ]] && MANIFESTS_DIR="$REPO_ROOT/k8s"
# A private instance keeps its manifests in a sibling repo. Look there by
# convention instead of skipping: the check only ran when someone remembered to
# export RENFIELD_MANIFESTS_DIR, so on xidra it effectively never ran — and the
# image tag in x-ren silently fell ELEVEN DAYS behind the live deployment
# (found 2026-09-23). A `kubectl apply -k` would have rolled four deployments
# back onto an image whose ORM predates the live schema. A check that depends on
# being remembered is not a check.
if [[ -z "$MANIFESTS_DIR" ]]; then
  for candidate in "$REPO_ROOT/../x-ren/k8s"; do
    [[ -d "$candidate" ]] && { MANIFESTS_DIR="$candidate"; break; }
  done
  [[ -n "$MANIFESTS_DIR" ]] && echo "  (manifests: $MANIFESTS_DIR — sibling repo, by convention)"
fi
# Bring the image tags along FIRST, then check: `kubectl set image` changes the
# LIVE objects, not the files, so they drift again after EVERY deploy. The check
# below has so far only reported that; it was fixed by hand, and three times in
# a row the next commit in x-ren was called "image tags to the live state".
# NOTHING is committed here -- the script only says what is pending.
if [[ -n "$MANIFESTS_DIR" ]]; then
  log "Write image tags into the manifests (no commit)"
  # Explicit `if` blocks instead of `[[ ... ]] && cmd`: under `set -e` such a
  # chain's return code is that of the failing test, and whether that aborts
  # depends on the context. In a deploy script one does not want to guess.
  tag_args=(--dir "$MANIFESTS_DIR")
  if [[ -n "$BACKEND_TAG"  ]]; then tag_args+=(--backend-tag "$BACKEND_TAG"); fi
  if [[ -n "$FRONTEND_TAG" ]]; then tag_args+=(--frontend-tag "$FRONTEND_TAG"); fi
  if [[ $DRY_RUN == 1      ]]; then tag_args+=(--dry-run); fi
  "$REPO_ROOT/bin/k8s-write-image-tags.sh" "${tag_args[@]}" \
    || echo "WARNING: image tags could not be written — update them by hand" >&2
fi

if [[ -z "$MANIFESTS_DIR" ]]; then
  echo "  (skipped: set RENFIELD_MANIFESTS_DIR to the manifests of $NS, e.g. ../x-ren/k8s)"
elif [[ $DRY_RUN == 1 ]]; then
  printf '  [dry-run] %s --context %s -n %s --dir %s\n' "$REPO_ROOT/bin/k8s-drift-check.sh" "$KCTX" "$NS" "$MANIFESTS_DIR"
else
  RENFIELD_REGISTRY="$REGISTRY" "$REPO_ROOT/bin/k8s-drift-check.sh" --context "$KCTX" -n "$NS" --dir "$MANIFESTS_DIR" \
    || echo "WARNING: manifests drift from live $NS (see above) — reconcile them (x-ren: commit the image-tag bump) before any kubectl apply" >&2
fi

# --- 6. cleanup + prune on the build box ------------------------------------
log "cleanup + image prune on $BUILD_HOST"
on_build "rm -rf $STAGING; \
  for repo in backend frontend; do \
    docker images \"$REGISTRY/\$repo\" --format '{{.Repository}}:{{.Tag}}' | tail -n +4 | xargs -r -n1 docker rmi 2>/dev/null || true; \
  done; \
  docker image prune -f >/dev/null 2>&1; docker builder prune -f --keep-storage 10GB >/dev/null 2>&1; \
  df -h / | tail -1" \
  || echo "WARNING: build-box cleanup failed (non-fatal — deploy already succeeded); check disk on $BUILD_HOST" >&2

log "DONE"
