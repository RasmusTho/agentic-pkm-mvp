#!/usr/bin/env bash
# Promotion-test run on one host (#6856), normally the TEST VM. Runs as root.
#
# Creates an isolated Docker instance (docker-in-docker) so the instance-state launcher
# sees no other writer, runs stack.sh inside it, runs the UI check from the host, writes
# observations.json, and removes the instance, its storage and its image.
#
# The runner (this checkout) and the candidate source are separate: the candidate's own
# compose files and launcher libraries run the stack; this checkout supplies stack.sh,
# ui_check.py and the health rule.
#
# Usage: run_on_host.sh <src-dir> <out-dir> <baseline-sha> <baseline-image> \
#          <candidate-sha> <candidate-index-image> <candidate-platform-image> <db-image>
# Environment: PROMOTION_TEST_UI_PYTHON  Python with Playwright and Chromium (required)
#              PROMOTION_TEST_UI_USER    user that owns that Chromium install (required)
#              PROMOTION_TEST_DIND_IMAGE docker:dind reference (default docker:dind)
set -euo pipefail

src=$1 out=$2 baseline_sha=$3 baseline_image=$4 candidate_sha=$5
index_image=$6 platform_image=$7 db_image=$8
ui_python=${PROMOTION_TEST_UI_PYTHON:?Python with Playwright required}
ui_user=${PROMOTION_TEST_UI_USER:?owner of the Playwright install required}
dind_image=${PROMOTION_TEST_DIND_IMAGE:-docker:dind}
dind=promotion-test-dind dind_data=promotion-test-dind-data
[ "$(id -u)" = 0 ] || { echo "run_on_host.sh must run as root" >&2; exit 2; }
[[ $src = /* && $out = /* ]] || { echo "paths must be absolute" >&2; exit 2; }
[ "${index_image%@*}" = "${platform_image%@*}" ] || { echo "index and platform repository differ" >&2; exit 2; }
runner=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
[ -f "$src/docker-compose.yaml" ] || { echo "candidate source lacks docker-compose.yaml" >&2; exit 2; }
mkdir -p "$out"

cleanup() {
  docker rm -f "$dind" >/dev/null 2>&1 || true
  docker volume rm "$dind_data" >/dev/null 2>&1 || true
  docker image rm "$dind_image" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

# The candidate source, the runner and the output are mounted at the same paths inside.
docker run -d --privileged --name "$dind" --restart no \
  -p 127.0.0.1:18090:18090 -p 127.0.0.1:18091:18091 \
  -v "$src:$src" -v "$runner:$runner:ro" -v "$out:$out" -v "$dind_data:/var/lib/docker" "$dind_image" >/dev/null
for _ in $(seq 60); do docker exec "$dind" docker info >/dev/null 2>&1 && break; sleep 2; done
docker exec "$dind" apk add --no-cache bash python3 py3-yaml curl diffutils coreutils >/dev/null

# Identity: the platform image is the linux/amd64 member of the stated index, and each
# image carries the source revision it is named for.
docker exec "$dind" docker manifest inspect "$index_image" > "$out/index-manifest.json"
python3 - "$out/index-manifest.json" "${platform_image#*@}" <<'PY'
import json, sys
index = json.load(open(sys.argv[1]))
members = [m.get("digest") for m in index.get("manifests", [])
           if m.get("platform", {}).get("os") == "linux"
           and m.get("platform", {}).get("architecture") == "amd64"]
if members != [sys.argv[2]]:
    raise SystemExit(f"platform image is not the index's linux/amd64 member: {members}")
PY
for pair in "$baseline_image=$baseline_sha" "$platform_image=$candidate_sha"; do
  image=${pair%=*} sha=${pair#*=}
  docker exec "$dind" docker pull -q "$image" >/dev/null
  revision=$(docker exec "$dind" docker image inspect "$image" \
    --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')
  [ "$revision" = "$sha" ] || { echo "$image is revision $revision, not $sha" >&2; exit 5; }
done

set +e
docker exec "$dind" bash "$runner/scripts/promotion_test/stack.sh" "$src" "$out" \
  "$baseline_sha" "$baseline_image" "$candidate_sha" "$platform_image" "$db_image" \
  > "$out/stack.out" 2>&1
stack_rc=$?
set -e
echo "stack.sh exit $stack_rc"
if [ "$stack_rc" -ne 0 ]; then tail -20 "$out/stack.out" >&2; exit "$stack_rc"; fi

chown -R "$ui_user" "$out"
ui_env=(env PYTHONPATH="$runner" HOME="$(getent passwd "$ui_user" | cut -d: -f6)")
smoke=false ui=false
sudo -u "$ui_user" "${ui_env[@]}" "$ui_python" -m app.release_channels.promotion_test_inputs \
  health --payload "$out/api-health.json" > "$out/check-smoke.out" 2>&1 && smoke=true
sudo -u "$ui_user" "${ui_env[@]}" "$ui_python" "$runner/scripts/promotion_test/ui_check.py" \
  http://127.0.0.1:18091/ "$candidate_sha" > "$out/check-ui.out" 2>&1 && ui=true

python3 - "$out" "$candidate_sha" "$index_image" "$platform_image" "$db_image" "$smoke" "$ui" \
  "$baseline_sha" "$baseline_image" <<'PY'
import datetime, json, pathlib, sys
out, sha, index_image, platform_image, db_image, smoke, ui, baseline_sha, baseline_image = sys.argv[1:]
out = pathlib.Path(out)
observed = dict(line.split("=", 1) for line in (out / "observations.env").read_text().split())
checks = {name: observed.get(name) == "true" for name in ("readiness", "schema", "version")}
checks.update(smoke=smoke == "true", ui=ui == "true")
observation = {
    "observation_version": "promotion-test-observation.v1",
    "candidate_sha": sha,
    "baseline_sha": baseline_sha,
    "baseline_image": baseline_image,
    "repository": index_image.split("@")[0],
    "image_index_digest": index_image.split("@")[1],
    "platform_digest": platform_image.split("@")[1],
    "database_image": db_image,
    "config_identity": (out / "config-identity.txt").read_text().strip(),
    "schema_head": (out / "candidate-heads.txt").read_text().strip(),
    "observed_on": datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d"),
    "baseline_revision": (out / "baseline-revision.txt").read_text().strip(),
    "checks": checks,
}
(out / "observations.json").write_text(json.dumps(observation, indent=2, sort_keys=True) + "\n")
print(json.dumps(checks, sort_keys=True))
PY
