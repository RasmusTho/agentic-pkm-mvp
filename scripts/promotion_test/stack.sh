#!/usr/bin/env bash
# Promotion-test stack (#6856). Runs as root INSIDE the isolated Docker instance that
# run_on_host.sh creates, so the instance-state launcher sees no other writer.
#
#   1. empty database -> migrated by the image PROD runs (the PROD baseline schema)
#   2. the candidate image migrates that database to its own head
#   3. the candidate api and companion UI start on it
#   4. readiness, version and schema are observed; the api health payload is kept
#      for the smoke rule in app/release_channels/promotion_test_inputs.py
#
# Usage: stack.sh <src-dir> <out-dir> <baseline-sha> <baseline-image> \
#                 <candidate-sha> <candidate-platform-image> <db-image>
set -euo pipefail

src=$1 out=$2 baseline_sha=$3 baseline_image=$4 candidate_sha=$5 platform_image=$6 db_image=$7
project=pkm-promotion-test
db_volume=promotion-test-db-v1 vault_volume=promotion-test-vault-v1
api_port=18090 ui_port=18091
runtime_uid=1000 runtime_gid=1000
[ "$(id -u)" = 0 ] || { echo "stack.sh must run as root" >&2; exit 2; }
for value in "$baseline_sha" "$candidate_sha"; do
  [[ $value =~ ^[0-9a-f]{40}$ ]] || { echo "invalid sha: $value" >&2; exit 2; }
done
for value in "$baseline_image" "$platform_image" "$db_image"; do
  [[ $value =~ ^[a-z0-9./-]+@sha256:[0-9a-f]{64}$ ]] || { echo "invalid image: $value" >&2; exit 2; }
done
mkdir -p "$out"
cd "$src"

override="$out/compose.promotion-test.yml"
cat > "$override" <<YAML
name: $project
services:
  db:
    image: $db_image
    ports: !reset []
    volumes:
      - $db_volume:/var/lib/postgresql/data
  api:
    # The render declares a read-only api. /app/runtime is the only path the api
    # writes in its own filesystem (TEST's api, docker diff), so it gets a tmpfs.
    read_only: true
    tmpfs:
      - /tmp
      - /app/runtime:mode=1777
    environment:
      PKM_ENVIRONMENT: dev
    ports: !override
      - "$api_port:8000"
    volumes:
      - $vault_volume:/app/vault
  companion-ui:
    ports: !override
      - "$ui_port:8111"
volumes:
  $db_volume:
    name: $db_volume
  $vault_volume:
    name: $vault_volume
YAML

compose() { docker compose -p "$project" -f docker-compose.yaml -f "$override" "$@"; }
use_image() {  # use_image <repository@digest> <tag>
  export APP_IMAGE_REPOSITORY=${1%@*} APP_IMAGE_TAG=$2 APP_IMAGE_DIGEST_SUFFIX=@${1#*@}
}
alembic() {
  compose run --rm --no-deps -T --entrypoint alembic -w /app -e PYTHONPATH=/app migrate \
    -c app/alembic.ini "$@"
}
db_revisions() {
  compose exec -T db psql -U app -d app -At -c 'select version_num from alembic_version order by 1'
}

export LOCAL_UID=$runtime_uid LOCAL_GID=$runtime_gid LLM_PROVIDER=${LLM_PROVIDER:-ollama}
export PKM_ENVIRONMENT=dev COMPANION_UI_BIND_HOST=0.0.0.0
export INSTANCE_OWNERSHIP_HOST_STATE_DIR="$out/instance-ownership"
mkdir -p "$INSTANCE_OWNERSHIP_HOST_STATE_DIR"
chown "$runtime_uid:$runtime_gid" "$INSTANCE_OWNERSHIP_HOST_STATE_DIR"

# Start from nothing.
use_image "$platform_image" "$candidate_sha"
compose down -v --remove-orphans >/dev/null 2>&1 || true
compose up -d --wait db > "$out/db-up.log" 2>&1

# 1. The PROD baseline schema, migrated by the image PROD runs.
use_image "$baseline_image" "$baseline_sha"
compose run --rm --no-deps -T migrate > "$out/baseline-migration.log" 2>&1
db_revisions > "$out/baseline-revision.txt"
[ -s "$out/baseline-revision.txt" ] || { echo "baseline revision unreadable" >&2; exit 3; }

# 2. The candidate's migrations from that baseline.
use_image "$platform_image" "$candidate_sha"
compose run --rm --no-deps -T migrate > "$out/candidate-migration.log" 2>&1
alembic heads 2>/dev/null | awk '/^[0-9a-z_]+ /{print $1}' | sort > "$out/candidate-heads.txt"
[ "$(wc -l < "$out/candidate-heads.txt")" -eq 1 ] || { echo "candidate must have one head" >&2; exit 3; }
compose config --format json | sha256sum | awk '{print "sha256:" $1}' > "$out/config-identity.txt"

# 3. The candidate api and UI, through the production instance-state launcher.
source scripts/lib/instance_ownership_host_state.sh
prepare_instance_ownership_host_state_dir
source scripts/lib/instance_state_deployment.sh
run_compose() { compose "$@"; }
prepare_instance_state_deployment run_compose dev > "$out/instance-state.log" 2>&1
if ! compose up -d --wait --wait-timeout 300 api companion-ui > "$out/services-up.log" 2>&1; then
  compose ps > "$out/services-ps.txt" 2>&1 || true
  compose logs --no-color --tail=300 api companion-ui > "$out/services-fail.log" 2>&1 || true
  echo "candidate services did not become healthy" >&2
  exit 4
fi

# 4. Observations. Each records true/false and never stops the run.
json_ok() {  # the deploy health gate's rule: a JSON object with ok == true
  curl -fsS --max-time 10 "$1" | python3 -c '
import json, sys
d = json.load(sys.stdin); print(d)
raise SystemExit(0 if isinstance(d, dict) and d.get("ok") is True else 1)'
}
readiness_ok() {
  json_ok "http://127.0.0.1:$api_port/healthz" \
    && curl -fsS --max-time 10 "http://127.0.0.1:$api_port/readyz" \
    && json_ok "http://127.0.0.1:$ui_port/healthz"
}
version_ok() {
  local version health
  version=$(curl -fsS --max-time 10 "http://127.0.0.1:$api_port/version")
  health=$(curl -fsS --max-time 10 "http://127.0.0.1:$api_port/api/health")
  python3 - "$candidate_sha" "$version" "$health" <<'PY'
import json, sys
sha, version, health = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3])
reported = health.get("version")
reported = reported.get("git_sha") if isinstance(reported, dict) else reported
print(version.get("git_sha"), reported)
raise SystemExit(0 if version.get("git_sha") == sha == reported else 1)
PY
}
schema_ok() {  # the database stands exactly at the candidate's single head
  diff <(db_revisions) "$out/candidate-heads.txt"
}
observe() {
  if "${@:2}" > "$out/check-$1.out" 2>&1; then echo "$1=true"; else echo "$1=false"; fi
}
{
  observe readiness readiness_ok
  observe version version_ok
  observe schema schema_ok
} > "$out/observations.env"
curl -fsS --max-time 10 "http://127.0.0.1:$api_port/api/health" > "$out/api-health.json" || true
cat "$out/observations.env"
