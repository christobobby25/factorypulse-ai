#!/usr/bin/env bash
# Static checks for infra/: terraform fmt + validate (every root), tflint, Checkov. Runs the pinned tool images,
# so CI and laptops use the same versions and nothing needs installing. Nothing here talks to Azure.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
TF="infra/scripts/tf.sh"
TFLINT_IMAGE="${TFLINT_IMAGE:-ghcr.io/terraform-linters/tflint:v0.66.0}"
CHECKOV_IMAGE="${CHECKOV_IMAGE:-bridgecrew/checkov:3.4.14}"
ROOTS=(infra/bootstrap infra/envs/dev infra/envs/staging infra/envs/prod infra/envs/free)

echo "==> terraform fmt"
$TF -chdir=infra fmt -recursive -check -diff

for r in "${ROOTS[@]}"; do
  echo "==> terraform validate ${r}"
  # -lockfile=readonly: the committed lock files must already cover every provider.
  $TF -chdir="$r" init -backend=false -input=false -lockfile=readonly >/dev/null
  $TF -chdir="$r" validate -no-color
done

echo "==> tflint"
TFLINT_CACHE="$ROOT/.cache/tflint"
mkdir -p "$TFLINT_CACHE"
TFLINT=(docker run --rm -v "$ROOT:/data" -v "$TFLINT_CACHE:/root/.tflint.d" -w /data/infra
  -e GITHUB_TOKEN="${GITHUB_TOKEN:-}" "$TFLINT_IMAGE")
"${TFLINT[@]}" --init >/dev/null
"${TFLINT[@]}" --recursive --format compact

echo "==> checkov"
docker run --rm -v "$ROOT:/repo" -w /repo/infra "$CHECKOV_IMAGE" -d . --config-file .checkov.yaml

echo "infra checks passed"
