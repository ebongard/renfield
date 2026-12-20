#!/usr/bin/env bash
#
# Supply-chain audit (#684) — run pip-audit against a BUILT backend image (what
# actually ships), on the .159 build box.
#
# Posture (since #1788, 2026-12): every build installs under the generated
# src/backend/constraints.lock.txt, so a rebuild reproduces the tested set
# instead of floating the >= ranges (the 2026-08-24 "auto-patching ranges"
# posture cost two outages). Patches arrive through a deliberate refresh:
# bin/refresh-backend-lock.sh runs THIS SCRIPT on the candidate image and
# writes no lock while it reports an advisory. A NEW finding against the
# locked set is answered by `bin/refresh-backend-lock.sh --upgrade` (or a
# raised floor + --keep), not by waiting for the next rebuild. The
# renfield-mcp-* packages stay pinned to immutable archive/<sha> tarballs
# (#684). Run it as part of every release. See docs/SECURITY.md.
#
# Usage:
#   bin/pip-audit.sh                 # audit the current :latest backend image
#   bin/pip-audit.sh <image-ref>     # audit a specific built image tag
#
# Exits non-zero if any NON-accepted advisory is found.
set -euo pipefail

# Both required: the real hosts stay out of the repo.
REGISTRY="${RENFIELD_REGISTRY:?set RENFIELD_REGISTRY, e.g. export RENFIELD_REGISTRY=your-registry.example/renfield}"
BUILD_HOST="${RENFIELD_BUILD_HOST:?set RENFIELD_BUILD_HOST, e.g. export RENFIELD_BUILD_HOST=user@build-box.example}"
IMAGE="${1:-$REGISTRY/backend:latest}"

# --- Accepted advisories (reviewed, no real exposure) -----------------------
# The gate ignores these so it only alarms on something NEW. Re-review each on
# every dependency bump / whenever the constraint that blocks the fix changes.
#
#   transformers 4.57.x (PYSEC-2025-217, PYSEC-2026-2288/2289/2290): the fixes
#     ship only in transformers 5.x, but `transformers<5` is pinned in
#     requirements.txt (5.x needs torch>=2.7; prod CPU torch is 2.6). Renfield
#     loads its OWN models (docling / rt_detr_v2), never a user-supplied model
#     file, so the model-deserialization attack surface is not reachable. Drop
#     these ignores once the torch/transformers floor can move.
#   transformers 4.57.x (PYSEC-2026-3929 / CVE-2026-9856, reviewed 2026-09-14):
#     path traversal in PreTrainedTokenizerBase/ProcessorMixin.save_pretrained()
#     — chat_template dict keys become filenames. Fixed only in 5.10.0 (commit
#     eaaaf849, no 4.x backport; 4.57.6 is the last 4.x) → blocked by the same
#     `transformers<5` pin. Not reachable: the sink is SAVING a tokenizer or
#     processor, and nothing in the image calls save_pretrained() on one —
#     renfield/docling/docling-ibm-models/easyocr/speechbrain have zero
#     save_pretrained/save_chat_templates callers (only onnxruntime's unimported
#     offline tooling scripts do). Lift together with the ignores above.
#   accelerate 1.14.0 (PYSEC-2026-3804 / CVE-2026-69112, reviewed 2026-09-14):
#     path traversal / DoS via sharded-checkpoint weight_map entries in
#     load_checkpoint_in_model / load_checkpoint_and_dispatch. NO patched
#     release exists: OSV/GHSA list "<=1.14.0" with no fixed version, the fix
#     PRs (huggingface/accelerate#4070, #4138) are unmerged, and 1.15.0's
#     utils/modeling.py still joins weight_map entries unchecked — so bumping
#     to 1.15.0 would only silence the scanner, not fix anything. Not reachable:
#     accelerate is only pulled in via docling's extras; renfield never imports
#     it, no package outside accelerate/transformers imports it, and transformers
#     4.57.6 never calls either sink. Local-vector (AV:L) and needs an attacker
#     crafted checkpoint dir; renfield only loads docling's own model artifacts.
#     Lift once a release containing the fix ships (bring it in with
#     bin/refresh-backend-lock.sh --upgrade).
#   transformers 4.57.x (PYSEC-2026-4174 / CVE-2026-80047, reviewed 2026-12-19):
#     load_custom_generate() writes a hub repo's custom_generate/generate.py into
#     the HF modules cache BEFORE the trust_remote_code consent check (execution
#     stays gated; the file persists). Affected 4.49.0-5.8.1, no patched release
#     (fix huggingface/transformers#48620 unreleased, no 4.x backport); any fix
#     would be 5.x -> blocked by the same `transformers<5` pin. Not reachable:
#     renfield never imports transformers; it arrives only via docling, which
#     loads fixed artifacts and never calls generate(custom_generate=...); no
#     user-supplied model or repo id reaches a loader. Lift with the ones above.
#   python-jose 3.5.0 (PYSEC-2026-4298 / CVE-2026-85394, reviewed 2026-12-19):
#     algorithm confusion - HMAC key prep accepts a bare DER public key, so a
#     verifier that passes a PUBLIC key with unrestricted algorithms accepts a
#     forged HS256 token (incomplete fix of CVE-2024-33663). No patched release
#     (3.5.0 is last_affected and the latest). Not reachable: the only verify
#     path is auth_service.decode_token -> jwt.decode(token, SECRET_KEY,
#     algorithms=["HS256"]); the key is the server's own HMAC secret and the
#     algorithm list is fixed server-side. apple.py only signs (ES256 client
#     secret); base.py reads back-channel ID-token claims unverified by design
#     (OIDC Core 3.1.3.7), no key path. Lift by moving to PyJWT (already in the
#     lock as a transitive dep) or when a fixed python-jose ships.
#   ecdsa 0.19.x (PYSEC-2026-1325): renfield signs+verifies JWTs with HS256
#     (HMAC) only — auth_service.ALGORITHM = "HS256" — so the ECDSA side-channel
#     is never exercised. ecdsa is a transitive dep of python-jose.
IGNORE="--ignore-vuln PYSEC-2025-217 --ignore-vuln PYSEC-2026-2288 --ignore-vuln PYSEC-2026-2289 --ignore-vuln PYSEC-2026-2290 --ignore-vuln PYSEC-2026-3929 --ignore-vuln PYSEC-2026-3804 --ignore-vuln PYSEC-2026-1325 --ignore-vuln PYSEC-2026-4174 --ignore-vuln PYSEC-2026-4298"

echo "pip-audit → $IMAGE (ignoring reviewed-accepted advisories; see script header)"
# The local github-archive MCP packages and the +cpu torch wheels are not on
# PyPI; pip-audit reports them as "skipped", which is not a failure.
#
# pip-audit runs from its OWN venv and audits the image's environment by path.
# `pip install pip-audit` into the image's /opt/venv would let pip-audit's own
# dependency floors upgrade packages (e.g. requests) before the audit, which
# then reports a patched set that bin/refresh-backend-lock.sh never freezes
# (it freezes a clean container). The site-packages path is asked from the
# image's own python, not hard-coded.
read -r -d '' AUDIT_SCRIPT <<EOF || true
set -e
site=\$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
tool=\$(mktemp -d)/pip-audit
python -m venv "\$tool"
"\$tool/bin/pip" install -q --disable-pip-version-check pip-audit
"\$tool/bin/pip-audit" --progress-spinner off --path "\$site" $IGNORE
EOF
ssh "$BUILD_HOST" "docker run --rm -i --entrypoint sh '$IMAGE' -s" <<<"$AUDIT_SCRIPT"
