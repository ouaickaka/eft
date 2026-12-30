#!/bin/sh
# Bootstrap Worker secrets from local eft config; R2 API token must be created in the Cloudflare dashboard once.
set -eu
cd "$(dirname "$0")/.."
BUCKET="${EFT_R2_BUCKET:-eft-state}"
put() { [ -s "$2" ] && cat "$2" | npx --yes wrangler secret put "$1" >/dev/null; }

npx --yes wrangler r2 bucket create "$BUCKET" 2>/dev/null || true
if [ -f config.toml ]; then
  gzip -c config.toml | base64 | tr -d '\n' | npx --yes wrangler secret put EFT_CONFIG_TOML_GZ >/dev/null
fi
put EFT_SECRET_OPENCODE ~/.config/eft/opencode
put EFT_SECRET_OPENROUTER ~/.config/eft/openrouter
put EFT_SECRET_ICLOUD ~/.config/eft/icloud
put EFT_SECRET_REED ~/.config/eft/reed
put EFT_SECRET_JOOBLE ~/.config/eft/jooble
put EFT_SECRET_ADZUNA_JSON ~/.config/eft/adzuna.json
if [ -f ~/.config/eft/profile_key ]; then put EFT_PROFILE_KEY ~/.config/eft/profile_key; fi
echo "Secrets uploaded. Remaining: create an R2 API token for bucket '$BUCKET' in Cloudflare Dashboard → R2 → Manage R2 API Tokens, then set:"
echo "  npx wrangler secret put R2_ACCOUNT_ID"
echo "  npx wrangler secret put R2_ACCESS_KEY_ID"
echo "  npx wrangler secret put R2_SECRET_ACCESS_KEY"
echo "  printf '$BUCKET' | npx wrangler secret put R2_BUCKET"
echo "Also ensure ACCESS_AUD and ACCESS_TEAM_DOMAIN are set for the Cloudflare Access app."
