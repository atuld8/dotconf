#!/usr/bin/env bash
set -euo pipefail

# =========================
# Configuration (edit once)
# =========================
JIRA_BASE_URL="https://$JIRA_SERVER_NAME"
# Jira Cloud (*.atlassian.net): Basic email:token + /rest/api/3/search/jql. Server/DC: Bearer PAT + /rest/api/2/search.
if [[ "$JIRA_SERVER_NAME" == *.atlassian.net ]]; then
  : "${JIRA_USER_EMAIL:?JIRA_USER_EMAIL is required for Jira Cloud}"
  JIRA_AUTH_HEADER="Authorization: Basic $(printf '%s:%s' "$JIRA_USER_EMAIL" "$JIRA_ACC_TOKEN" | base64 | tr -d '\n')"
  JIRA_SEARCH_API="/rest/api/3/search/jql"
else
  JIRA_AUTH_HEADER="Authorization: Bearer $JIRA_ACC_TOKEN"
  JIRA_SEARCH_API="/rest/api/2/search"
fi
JIRA_API="$JIRA_SEARCH_API"

DEFAULT_FIELDS=("key" "summary" "status" "assignee")

# =========================
# Helpers
# =========================
usage() {
  cat <<EOF
Usage:
  jira_scan.sh "<JQL_QUERY>" [extra_field1,extra_field2,...]

Examples:
  jira_scan.sh "project = PROJ AND status != Done"
  jira_scan.sh "project = PROJ" "components,priority,updated"

Environment:
  JIRA_ACC_TOKEN must be set
EOF
  exit 1
}

log() {
  echo "[jira_scan] $*" >&2
}

fail() {
  echo "[jira_scan][ERROR] $*" >&2
  exit 1
}

# =========================
# Validation
# =========================
[[ $# -lt 1 ]] && usage
[[ -z "${JIRA_ACC_TOKEN:-}" ]] && fail "JIRA_ACC_TOKEN is not set"

JQL_QUERY="$1"
EXTRA_FIELDS="${2:-}"

# =========================
# Build fields list
# =========================
FIELDS=("${DEFAULT_FIELDS[@]}")

if [[ -n "$EXTRA_FIELDS" ]]; then
  IFS=',' read -ra EXTRA <<< "$EXTRA_FIELDS"
  FIELDS+=("${EXTRA[@]}")
fi

# Convert fields array to JSON
FIELDS_JSON=$(printf '"%s",' "${FIELDS[@]}")
FIELDS_JSON="[${FIELDS_JSON%,}]"

# =========================
# Build request body
# =========================
REQUEST_BODY=$(cat <<EOF
{
  "jql": "$JQL_QUERY",
  "fields": $FIELDS_JSON,
  "maxResults": 50
}
EOF
)

# =========================
# Debug output
# =========================
log "JQL        : $JQL_QUERY"
log "Fields     : ${FIELDS[*]}"
log "Endpoint   : $JIRA_BASE_URL$JIRA_API"

# =========================
# Execute request
# =========================
RESPONSE=$(curl -sS -w "\nHTTP_CODE=%{http_code}\n" \
  -H "$JIRA_AUTH_HEADER" \
  -H "Content-Type: application/json" \
  -X POST \
  "$JIRA_BASE_URL$JIRA_API" \
  -d "$REQUEST_BODY"
)

# =========================
# Parse HTTP code
# =========================
HTTP_CODE=$(echo "$RESPONSE" | sed -n 's/.*HTTP_CODE=//p')
BODY=$(echo "$RESPONSE" | sed '/HTTP_CODE=/d')

if [[ "$HTTP_CODE" != "200" ]]; then
  fail "HTTP $HTTP_CODE returned from Jira"
fi

# =========================
# Output
# =========================
echo "$BODY" \
| jq -r '.issues[] | "- \(.key): \(.fields.summary) [\(.fields.status.name)]"' \
| ollama run mistral

