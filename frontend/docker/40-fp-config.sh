#!/bin/sh
# Writes /config.js from the container environment, so one image serves every environment (frontend/src/config.ts).
set -eu
for v in "${FP_AUTH_MODE:-}" "${FP_ENTRA_TENANT_ID:-}" "${FP_ENTRA_CLIENT_ID:-}" "${FP_ENTRA_API_SCOPE:-}"; do
  case "$v" in *[\"\\\<\>]*) echo "fp-config: refusing a value with quotes, backslashes or angle brackets" >&2; exit 1 ;; esac
done
cat > /usr/share/nginx/html/config.js <<JS
window.__FP_CONFIG__ = {
  authMode: "${FP_AUTH_MODE:-dev}",
  entra: { tenantId: "${FP_ENTRA_TENANT_ID:-}", clientId: "${FP_ENTRA_CLIENT_ID:-}", apiScope: "${FP_ENTRA_API_SCOPE:-}" }
};
JS
echo "fp-config: auth mode ${FP_AUTH_MODE:-dev}, API upstream ${FP_API_UPSTREAM}"
