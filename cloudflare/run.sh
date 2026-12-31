#!/bin/sh
# Cloudflare Container entry point: R2 state restore -> eft daily + capped apply -> R2 state sync.
# The container's disk starts empty, so a run that cannot restore its state does nothing: it applies to no job and leaves
# R2 as it is. Exit 3 says so, exit 4 that the state could not be stored at the end, and exit 6 (from eft apply) that a send
# record could not be stored, so nothing was sent (cloudflare/runs.js reads them).
set -u
cd "${EFT_APP_DIR:-/app}" || exit 1

mode="${EFT_RUN_MODE:-all}"
if [ -z "${R2_BUCKET:-}" ] || [ -z "${R2_ACCOUNT_ID:-}" ] || [ -z "${R2_ACCESS_KEY_ID:-}" ] || [ -z "${R2_SECRET_ACCESS_KEY:-}" ]; then
  echo "eft: the R2 secrets are not set, so no state can be kept: nothing run" >&2
  exit 3
fi
export RCLONE_CONFIG_R2_TYPE=s3
export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
export RCLONE_CONFIG_R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID"
export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"
export RCLONE_CONFIG_R2_ENDPOINT="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
# A key limited to one bucket's objects may not create buckets, which this image's rclone tries before a single new file.
export RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
# eft copies each send record here as it happens (resource_access/application_access.py).
export EFT_STATE_REMOTE="r2:${R2_BUCKET}/data"
# A config that cannot be read stops here: going on would drop the owner's queued actions without doing them.
python -c 'import eft.utilities.config' || { echo "eft: could not read the config: nothing run" >&2; exit 5; }
mkdir -p data
COMMON="--fast-list --exclude browser/** --exclude backups/** --exclude *.log --exclude jobs.db --exclude warehouse.db.bak* --exclude STOP --exclude answer_overrides.json --exclude commands/** --exclude action_results.json"

restore() {
  if [ "$mode" = "actions" ]; then
    rclone sync "r2:${R2_BUCKET}/data" data $COMMON --exclude 'bronze/**' || return 1
  else
    rclone sync "r2:${R2_BUCKET}/data" data $COMMON || return 1
  fi
  # Listed, not just copied: a missing file is normal, a failed read of STOP or of the owner's answers is not.
  control=$(rclone lsf "r2:${R2_BUCKET}/control" -R --files-only) || return 1
  rm -rf data/STOP data/commands
  if printf '%s\n' "$control" | grep -qx STOP; then : > data/STOP; fi
  if printf '%s\n' "$control" | grep -qx answer_overrides.json; then
    rclone copyto "r2:${R2_BUCKET}/control/answer_overrides.json" data/answer_overrides.json || return 1
  fi
  printf '%s\n' "$control" | sed -n 's|^commands/||p' > /tmp/command_ids
  rclone sync "r2:${R2_BUCKET}/control/commands" data/commands --fast-list || return 1
  # Application folders without the warehouse that lists them: the state is broken. Both absent is a new bucket.
  [ -f data/warehouse.db ] || [ ! -d data/applications ] || return 1
}

if ! restore; then
  echo "eft: could not restore the state from R2: nothing applied, nothing overwritten" >&2
  exit 3
fi

PROFILE_OK=1
if [ -n "${EFT_PROFILE_KEY:-}" ]; then
  rm -f /tmp/browser-profile.enc
  private=$(rclone lsf "r2:${R2_BUCKET}/private" --files-only) || PROFILE_OK=0
  if printf '%s\n' "${private:-}" | grep -qx browser-profile.enc; then
    rclone copyto "r2:${R2_BUCKET}/private/browser-profile.enc" /tmp/browser-profile.enc --quiet &&
      openssl enc -d -aes-256-cbc -pbkdf2 -pass env:EFT_PROFILE_KEY -in /tmp/browser-profile.enc | tar xzf - -C data || PROFILE_OK=0
  fi
fi

# Config in parts (EFT_CONFIG_TOML_GZ_1, ...) is read from the environment, and an older config is not written beside it.
if [ -n "${EFT_CONFIG_TOML:-}" ] && ! env | grep -q '^EFT_CONFIG_TOML_GZ_[1-9]'; then
  printf '%s' "$EFT_CONFIG_TOML" > config.toml
fi

status=0
# The last failing step gives the exit code, except that 6 is kept: it says why nothing was sent.
step() {
  "$@" || { code=$?; [ "$status" = 6 ] || status=$code; }
}
if [ "$mode" = "daily" ] || [ "$mode" = "all" ]; then
  step eft daily
fi
if [ "$mode" = "apply" ] || [ "$mode" = "all" ]; then
  step eft apply --auto --max "${EFT_APPLY_MAX:-8}"
fi
step eft actions
step eft summary

if [ "$mode" = "actions" ]; then
  rclone sync data "r2:${R2_BUCKET}/data" $COMMON --exclude 'bronze/**' || status=4
else
  rclone sync data "r2:${R2_BUCKET}/data" $COMMON || status=4
fi
if [ -f data/action_results.json ]; then
  rclone copyto data/action_results.json "r2:${R2_BUCKET}/control/action_results.json" || status=4
fi
while IFS= read -r id; do
  [ -n "$id" ] && rclone deletefile "r2:${R2_BUCKET}/control/commands/$id" >/dev/null 2>&1 || true
done < /tmp/command_ids
rm -rf data/commands
# A profile that could not be restored is not replaced by the one this run made.
if [ -n "${EFT_PROFILE_KEY:-}" ] && [ "$PROFILE_OK" = 1 ] && [ -d data/browser ]; then
  tar czf - -C data browser | openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:EFT_PROFILE_KEY > /tmp/browser-profile.enc
  rclone copyto /tmp/browser-profile.enc "r2:${R2_BUCKET}/private/browser-profile.enc" || status=4
fi
exit "$status"
