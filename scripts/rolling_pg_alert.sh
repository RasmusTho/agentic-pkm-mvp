#!/usr/bin/env bash
# Open, update, or close the rolling alert Issue of a PG acceptance job on main (#6806, #6813).
# Usage: rolling_pg_alert.sh --builderops-pg|--product-pg
# Environment: GH_TOKEN, REPO, RESULT (the job result), SHA, RUN_URL.
set -euo pipefail

kind="$1"
render() {
  python3 "$(dirname "$0")/post_merge_heavy_tests_alert.py" "$kind" --sha "$SHA" --run-url "$RUN_URL" \
    --targets "$RESULT" "$@"
}

# Runs of different SHAs overlap. Only the head of main may open or close the alert.
head="$(gh api "repos/$REPO/commits/main" --jq .sha)"
if [[ "$head" != "$SHA" ]]; then
  echo "main is already at $head; its own run owns the alert."
  exit 0
fi

ALERT_TITLE="$(render --print-title)"
export ALERT_TITLE
existing="$(gh issue list --repo "$REPO" --state open --label type:bug --limit 200 \
  --json number,title --jq '[.[] | select(.title == env.ALERT_TITLE) | .number][0] // empty')"
if [[ "$RESULT" == success ]]; then
  if [[ -n "$existing" ]]; then
    gh issue close "$existing" --repo "$REPO" --comment "Green again at \`$SHA\`: $RUN_URL"
  fi
elif [[ -n "$existing" ]]; then
  gh issue comment "$existing" --repo "$REPO" --body "Still red at \`$SHA\` ($RESULT): $RUN_URL"
else
  body="$(mktemp)"
  render --output "$body"
  gh issue create --repo "$REPO" --title "$ALERT_TITLE" --body-file "$body" --label "$(render --print-labels)"
fi
