#!/bin/sh
# Cloudflare Container entry point: optional R2 state restore -> eft daily + capped apply -> R2 state sync.
set -u
cd /app || exit 1

mode="${EFT_RUN_MODE:-all}"
R2_READY=0
if [ -n "${R2_BUCKET:-}" ] && [ -n "${R2_ACCOUNT_ID:-}" ] && [ -n "${R2_ACCESS_KEY_ID:-}" ] && [ -n "${R2_SECRET_ACCESS_KEY:-}" ]; then
  export RCLONE_CONFIG_R2_TYPE=s3
  export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
  export RCLONE_CONFIG_R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID"
  export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"
  export RCLONE_CONFIG_R2_ENDPOINT="https://${R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
  R2_READY=1
  mkdir -p /app/data
  COMMON="--fast-list --exclude browser/** --exclude backups/** --exclude *.log --exclude jobs.db --exclude warehouse.db.bak* --exclude STOP --exclude answer_overrides.json --exclude commands/** --exclude action_results.json"
  if [ "$mode" = "actions" ]; then
    rclone sync "r2:${R2_BUCKET}/data" /app/data $COMMON --exclude 'bronze/**' || true
  else
    rclone sync "r2:${R2_BUCKET}/data" /app/data $COMMON || true
  fi
  rm -f /app/data/STOP
  rclone copyto "r2:${R2_BUCKET}/control/STOP" /app/data/STOP --quiet || true
  rclone copyto "r2:${R2_BUCKET}/control/answer_overrides.json" /app/data/answer_overrides.json --quiet || true
  rm -rf /app/data/commands
  rclone lsf "r2:${R2_BUCKET}/control/commands" --files-only > /tmp/command_ids || true
  rclone sync "r2:${R2_BUCKET}/control/commands" /app/data/commands --fast-list || true
  if [ -n "${EFT_PROFILE_KEY:-}" ]; then
    rclone copyto "r2:${R2_BUCKET}/private/browser-profile.enc" /tmp/browser-profile.enc --quiet || true
    if [ -s /tmp/browser-profile.enc ]; then
      openssl enc -d -aes-256-cbc -pbkdf2 -pass env:EFT_PROFILE_KEY -in /tmp/browser-profile.enc | tar xzf - -C /app/data || true
    fi
  fi
fi

if [ -n "${EFT_CONFIG_TOML:-}" ]; then
  printf '%s' "$EFT_CONFIG_TOML" > /app/config.toml
fi

status=0
if [ "$mode" = "daily" ] || [ "$mode" = "all" ]; then
  eft daily || status=$?
fi
if [ "$mode" = "apply" ] || [ "$mode" = "all" ]; then
  eft apply --auto --max "${EFT_APPLY_MAX:-8}" || status=$?
fi
eft actions || status=$?
eft summary || true

if [ "$R2_READY" = 1 ]; then
  if [ "$mode" = "actions" ]; then
    rclone sync /app/data "r2:${R2_BUCKET}/data" $COMMON --exclude 'bronze/**' || status=$?
  else
    rclone sync /app/data "r2:${R2_BUCKET}/data" $COMMON || status=$?
  fi
  if [ -f /app/data/action_results.json ]; then
    rclone copyto /app/data/action_results.json "r2:${R2_BUCKET}/control/action_results.json" || status=$?
  fi
  if [ -f /tmp/command_ids ]; then
    while IFS= read -r id; do
      [ -n "$id" ] && rclone deletefile "r2:${R2_BUCKET}/control/commands/$id" >/dev/null 2>&1 || true
    done < /tmp/command_ids
  fi
  rm -rf /app/data/commands
  if [ -n "${EFT_PROFILE_KEY:-}" ] && [ -d /app/data/browser ]; then
    tar czf - -C /app/data browser | openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:EFT_PROFILE_KEY > /tmp/browser-profile.enc
    rclone copyto /tmp/browser-profile.enc "r2:${R2_BUCKET}/private/browser-profile.enc" || status=$?
  fi
fi
exit "$status"
