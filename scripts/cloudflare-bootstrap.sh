#!/bin/sh
# Bootstrap Worker secrets from local eft config; R2 API token must be created in the Cloudflare dashboard once.
#   (no argument)   create the bucket, upload the config and the secrets in ~/.config/eft
#   --config-only   upload config.toml and nothing else
#   --dry-run       show how many parts config.toml makes and how big they are; upload nothing
set -eu
cd "$(dirname "$0")/.."
BUCKET="${EFT_R2_BUCKET:-eft-state}"
WRANGLER=wrangler.jsonc
[ ! -f wrangler.local.jsonc ] || WRANGLER=wrangler.local.jsonc
wrangler() { npx --yes wrangler "$@" --config "$WRANGLER"; }
put() { if [ -s "$2" ]; then wrangler secret put "$1" < "$2" >/dev/null; fi; }

# A secret holds 5.1 kB at most, so config.toml (gzip+base64) goes up as EFT_CONFIG_TOML_GZ_1, _2, ...: each is
# "<count>:<digest of the whole>:<chunk>" (read back by src/eft/utilities/config.py). Sizes go to stderr. With "upload",
# stdin lists the Worker's secrets, and stdout is the JSON for `wrangler secret bulk`, which removes parts no longer used.
config_parts() {
  python3 -c '
import base64, gzip, hashlib, json, re, sys
packed = base64.b64encode(gzip.compress(open("config.toml", "rb").read(), mtime=0)).decode()
chunks = [packed[at : at + 4000] for at in range(0, len(packed), 4000)]
digest = hashlib.sha256(packed.encode()).hexdigest()[:16]
parts = {f"EFT_CONFIG_TOML_GZ_{n}": f"{len(chunks)}:{digest}:{chunk}" for n, chunk in enumerate(chunks, 1)}
sizes = ", ".join(str(len(value)) for value in parts.values())
print(f"config.toml: {len(parts)} part(s) of {sizes} characters", file=sys.stderr)
if sys.argv[1] == "upload":
    stale = set(re.findall(r"EFT_CONFIG_TOML_GZ_[1-9]\d*", sys.stdin.read())) - set(parts)
    json.dump(parts | dict.fromkeys(sorted(stale)), sys.stdout)
' "$1"
}

# One request, so the Worker never holds a mix of old and new parts. The values pass through pipes only.
upload_config() {
  if ! listed=$(wrangler secret list 2>&1); then
    case $listed in
      *'Worker "'*'" not found'*) listed= ;; # a first deploy: there is nothing to remove
      *) printf '%s\n' "$listed" >&2; exit 1 ;;
    esac
  fi
  body=$(printf '%s' "$listed" | config_parts upload)
  printf '%s' "$body" | wrangler secret bulk >/dev/null
}

case "${1:-}" in
  --dry-run) config_parts sizes; exit ;;
  --config-only) upload_config; echo "Config uploaded to the Worker in $WRANGLER."; exit ;;
  '') ;;
  *) echo "usage: $0 [--config-only | --dry-run]" >&2; exit 2 ;;
esac

wrangler r2 bucket create "$BUCKET" 2>/dev/null || true
if [ -f config.toml ]; then upload_config; fi
put EFT_SECRET_OPENCODE ~/.config/eft/opencode
put EFT_SECRET_OPENROUTER ~/.config/eft/openrouter
put EFT_SECRET_ICLOUD ~/.config/eft/icloud
put EFT_SECRET_REED ~/.config/eft/reed
put EFT_SECRET_JOOBLE ~/.config/eft/jooble
put EFT_SECRET_ADZUNA_JSON ~/.config/eft/adzuna.json
put EFT_PROFILE_KEY ~/.config/eft/profile_key
echo "Secrets uploaded. Remaining: create an R2 API token for bucket '$BUCKET' in Cloudflare Dashboard → R2 → Manage R2 API Tokens, then set:"
echo "  npx wrangler secret put R2_ACCOUNT_ID --config $WRANGLER"
echo "  npx wrangler secret put R2_ACCESS_KEY_ID --config $WRANGLER"
echo "  npx wrangler secret put R2_SECRET_ACCESS_KEY --config $WRANGLER"
echo "  printf '$BUCKET' | npx wrangler secret put R2_BUCKET --config $WRANGLER"
echo "Also ensure ACCESS_AUD and ACCESS_TEAM_DOMAIN are set for the Cloudflare Access app."
