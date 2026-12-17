#!/bin/bash
# Nightly off-TARS copy of the PROD vault and the instance-state volume (#6786).
#
# Why: the nightly database dump was the only PROD backup. The vault files are
# the only data that cannot be rebuilt, and TARS has no VM backup job.
#
# How it runs: prod-pgdump.sh calls this script after a good database dump. That
# job already runs in the loopback ssh context that may write to /Volumes/T7,
# and a non-zero exit here makes it record `FAIL vault_backup_failed` in the
# status file that com.yggdrasil.prod-backup-probe watches. A failed vault copy
# therefore alerts through the existing watcher; no extra key or job is needed.
#
# It only reads on PROD. Each archive is checked file by file against a SHA-256
# manifest taken on PROD before it is made visible. The newest $KEEP archives are
# kept. Prints one OK line on success; any failure exits non-zero with a reason
# on stderr.
set -euo pipefail
export PATH=/opt/homebrew/bin:/usr/bin:/bin
umask 077

MOUNT="${PROD_VAULT_BACKUP_MOUNT:-/Volumes/T7}"
DEST="${PROD_VAULT_BACKUP_DIR:-$MOUNT/prod-vault-backups}"
KEEP="${PROD_VAULT_BACKUP_KEEP:-14}"
REMOTE_HOST="${PROD_VAULT_BACKUP_HOST:-ygg-prod}"
REMOTE_KEY="${PROD_VAULT_BACKUP_KEY:-$HOME/.ssh/id_ed25519_ygg_channels}"
VAULT_ROOT="/srv/ygg-prod/vault"
VAULT_NAME="Midgard"
STATE_VOLUME="pkm-prod_instance-state"

now() { date -u +%FT%TZ; }
fail() { echo "$(now) FATAL: prod vault backup: $1" >&2; exit "${2:-1}"; }

/sbin/mount | grep -q " on $MOUNT " || fail "$MOUNT is not mounted" 2
mkdir -p "$DEST" || fail "cannot create $DEST" 2
[ -r "$REMOTE_KEY" ] || fail "production channel SSH identity is unreadable" 3

TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$DEST/prod-vault-$TS.tar.gz"
SUM="$DEST/prod-vault-$TS.sha256"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/prod-vault-backup.XXXXXX")
trap 'rm -rf "$WORK"; rm -f "$OUT.partial" "$SUM.partial"' EXIT

remote() {
  ssh -i "$REMOTE_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=30 \
    "$REMOTE_HOST" "$@"
}

# One remote shell resolves the volume path and writes the manifest, so both
# halves describe the same paths. Archive member names: Midgard/..., and
# instance-state/... for the volume contents.
# read -d '' rather than a command substitution: bash 3.2 misparses case inside one.
IFS= read -r -d '' REMOTE_SCRIPT <<EOF || true
set -euo pipefail
S=\$(sudo docker volume inspect $STATE_VOLUME --format '{{.Mountpoint}}')
case "\$1" in
  manifest)
    cd $VAULT_ROOT && sudo find $VAULT_NAME -type f -print0 | sort -z | sudo xargs -0 sha256sum
    sudo sh -c 'cd "\$0" && find . -type f -print0 | sort -z | xargs -0 sha256sum' "\$S" \\
      | sed 's#  \./#  instance-state/#'
    ;;
  archive)
    sudo tar -czf - -C $VAULT_ROOT $VAULT_NAME -C "\$S" --transform 's#^\./#instance-state/#' .
    ;;
esac
EOF

remote "bash -s manifest" <<<"$REMOTE_SCRIPT" >"$SUM.partial" \
  || fail "manifest on $REMOTE_HOST failed" 4
[ -s "$SUM.partial" ] || fail "manifest from $REMOTE_HOST is empty" 4
remote "bash -s archive" <<<"$REMOTE_SCRIPT" >"$OUT.partial" \
  || fail "archive on $REMOTE_HOST failed" 5

tar -xzf "$OUT.partial" -C "$WORK" || fail "archive does not extract" 6
(cd "$WORK" && shasum -a 256 -c --quiet "$SUM.partial") >&2 \
  || fail "archive does not match the PROD manifest" 6
FILES=$(wc -l <"$SUM.partial" | tr -d ' ')
VAULT_FILES=$(grep -c "  $VAULT_NAME/" "$SUM.partial" || true)
[ "${VAULT_FILES:-0}" -gt 0 ] || fail "manifest lists no $VAULT_NAME files" 6

mv "$SUM.partial" "$SUM"
mv "$OUT.partial" "$OUT"
trap 'rm -rf "$WORK"' EXIT
echo "$(now) OK: $OUT ($(du -h "$OUT" | cut -f1), files=$FILES, vault_files=$VAULT_FILES)"

# Retention: keep the newest $KEEP archives and their manifests.
ls -1t "$DEST"/prod-vault-*.tar.gz 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
  rm -f "$old" "${old%.tar.gz}.sha256"
done
