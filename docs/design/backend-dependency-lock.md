# Backend dependency lock and the suite in the shipped image (#1788)

Status: implemented 2026-12-17 (branch `chore/test-image-parity-1788`). Invariants: `.claude/rules/deploy.md`
→ "Lockdatei". No data model, no migration, no API, no env var.

## Why

Two follow-ups of #1788 (the `route_is_mounted` fix itself is PR #1789):

1. **The test container drifted from the shipped image.** The build box's `renfield-backend` dev container was seven
   months old (FastAPI 0.136.1, Starlette 1.0) while production ran FastAPI 0.168.1 / Starlette 1.10.0. FastAPI's
   included routers vanished from `app.routes` between the two; the suite stayed green and production reported
   "not mounted". On 2026-12-17 the dev container was **142 packages** away from the shipped set.
2. **Every rebuild was a dependency update.** `requirements.txt` declares open lower bounds (`fastapi>=0.115.0`), so
   each build resolved ~30 packages to whatever was newest that day. Two outages were the price: 2026-10-04
   (sqlalchemy 2.1 dropped the implicit greenlet → every backend pod died at import) and 2026-12 (FastAPI
   `_IncludedRouter`).

## Decisions

- **Pin.** `src/backend/constraints.lock.txt` holds `name==version` for every distribution of a known-good image,
  except direct-URL installs (the `renfield-mcp-*` archives, pinned by SHA in `requirements.txt`; constraints cannot
  carry URLs) and pip/setuptools/wheel. It is the second `--constraint` of Dockerfile layers 1-4. No hashes
  (`--require-hashes` would need hashes for the torch CPU index and the archives — out of scope).
- **This reverses the posture of 2026-08-24** ("keep `>=` ranges for auto-patching", `docs/SECURITY.md`). Auto-patching
  is replaced by a deliberate refresh that runs the full suite in the new set and pip-audit before it writes the lock.
- **`constraints.txt` stays hand-written** (torch `+cpu`, `transformers<5` with their rationale); the lock is machine
  written by `bin/refresh-backend-lock.sh` only.
- **Initial lock = the live image** at implementation time (`backend:2026-12-17-redis`), frozen with `--from-image`.
- **Per-deploy cost stays seconds.** Step 2a of `bin/deploy-production.sh` (always, fail-closed, before the push)
  checks the built image against its own `/app/constraints.lock.txt`. The full suite in the image is opt-in
  (`--test-in-image`) and mandatory inside every refresh: the set only changes at a refresh, and 2a proves every
  deploy ships exactly that set. No bypass flag for 2a — its causes (a requirement added without refresh, a broken
  probe) are fixed by a commit.
- **The dev container is no longer the reference.** It is not touched; `bin/run-backend-tests.sh` warns loudly when
  it runs a moved set. Rebuilding it (`docker compose build backend` on the box) is an operator step.

## Components

| File | Role |
|---|---|
| `src/backend/utils/dependency_lock.py` | stdlib only, runs piped into any image (`python - check …`). `freeze`, `check` (exit 0 parity / 1 drift / 2 unusable; closing line `RENFIELD_LOCK_CHECK result=… moved=N unlocked=M`), `diff`, `validate`. Locked-but-absent is not drift. |
| `src/backend/constraints.lock.txt` | the generated lock; header names source image, python, platform (linux-x86_64 only) |
| `src/backend/Dockerfile` | `COPY constraints.txt constraints.lock.txt` before Layer 1; `--constraint constraints.lock.txt` on Layers 1-4 |
| `bin/test-in-image.sh` + `bin/lib/run-suite-in-image.sh` | the suite in a built image: throwaway container per run on the dev stack's network with exactly the env compose supplied (container env minus image env, file 0600, never printed) plus, read-only, the dev container's `/run/secrets/*` files (`SECRET_KEY` & co. are read from there, not from the env) and its Hugging Face / whisper / piper caches (the ECAPA tests load offline); no `--volumes-from`, own database `renfield_test_<suffix>`; refuses an image that drifts from the tree's lock (exit 3) unless `--allow-drift`; test tools installed under the image's own frozen set, then a moved-package check |
| `bin/refresh-backend-lock.sh` | `--keep` / `--upgrade` / `--from-image`: build (local tag `renfield-lockrefresh:<ts>`, never pushable) → full suite in the image → pip-audit → freeze → validate → print diff → replace the file; no commit |
| `bin/deploy-production.sh` | step 2a lock parity; `--test-in-image` |

Deviation from the first design: the test tools are constrained by the image's **own** freeze rather than the tree's
lock. Under `--allow-drift` (a refresh) the tree's lock is the old set, and constraining `pytest`'s dependencies by it
would let pip downgrade a runtime package. Without drift both are the same set.

## Measurements (build box, 2026-12-17)

- Live image `backend:2026-12-17-redis`: 247 distributions, 238 locked (7 direct-URL archives, pip, setuptools excluded).
- Build with the new Dockerfile + lock (all dependency layers rebuilt): **296 s**; lock check in the result: **parity**,
  **~1.5 s** over ssh.
- Negative control: the same build with the `fastapi==` line removed from the lock → `UNLOCKED fastapi==0.168.2`,
  `result=drift`, exit 1 — the open bound had already moved again.
- Dev container against the lock: `moved=142`.
- Targeted in-image run (3 files, 296 tests): 1:37 including the test-tool install.
- First full run in the live image (4 workers, 7:29 incl. install): 14127 passed, 7 failed, 15 errors. All 22 were
  environment, not the lock: no `/run/secrets` (→ `SECRET_KEY` placeholder refused, 6 tests), no HF cache (10 ECAPA
  tests), `dependency_lock.py` without the log sink (1, caught by `test_log_safety_structure`), and 5 kiosk teardown
  errors that only appear with the PINNED `pytest-asyncio==0.23.3` — the dev container runs 1.3, i.e. it drifts from
  `requirements-test.txt` as well. All fixed in this branch.
- Full run after the fixes (4 workers, same package set, lock `parity`, test tools moved nothing): **14136 passed,
  0 failed**, pytest 4:29.
- The refresh then stopped at pip-audit, as designed. The LIVE set carries two advisories that are not yet reviewed:
  `python-jose 3.5.0` (PYSEC-2026-4298) and `transformers 4.57.6` (PYSEC-2026-4174). So the refresh wrote no lock.
  The committed lock is the live set frozen by hand: `freeze` on the same image, `validate` ok, parity proven by the
  build above. It ships exactly what runs today and adds no new exposure. Both advisories were reviewed on
  2026-12-19 and accepted in `bin/pip-audit.sh`: neither has a patched release, and Renfield reaches neither code
  path (justification in the script header). Open: run the refresh once end to end. Follow-up: move from python-jose
  to PyJWT (already in the lock as a transitive dependency), which retires the jose and ecdsa ignores.

## Operating

- After adding a requirement: `bin/refresh-backend-lock.sh --keep` (only additions resolve), commit the lock.
- Monthly, and on any new pip-audit advisory: `bin/refresh-backend-lock.sh --upgrade`, review the printed diff,
  commit it with the diff in the message.
- The refresh's full suite needs no test-database lock directory: `bin/test-in-image.sh` runs it in its own
  `renfield_test_<suffix>` databases (dropped afterwards), never in the shared `renfield_test`.

## Out of scope

Hash checking, pip-tools/uv, locks for satellites / voice-server / MCP images, arm64 images (the lock is
linux-x86_64), automatic scheduled refreshes, rebuilding the dev container. `Dockerfile.gpu` (compose GPU
variant) stays unlocked: it installs CUDA torch, while the lock pins the `+cpu` wheels.
