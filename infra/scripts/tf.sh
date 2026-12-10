#!/usr/bin/env bash
# Run pinned Terraform in Docker against the repo (no local install needed).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CACHE="${TF_PLUGIN_CACHE_HOST:-$ROOT/.cache/terraform-plugins}"
mkdir -p "$CACHE"
exec docker run --rm -v "$ROOT:/work" -v "$CACHE:/cache" -w /work \
  -e TF_PLUGIN_CACHE_DIR=/cache -e TF_IN_AUTOMATION=1 \
  "${TF_IMAGE:-hashicorp/terraform:1.17.3}" "$@"
