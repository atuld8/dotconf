#!/usr/bin/env bash
set -e

# Jira Cloud (*.atlassian.net): Basic email:token + /rest/api/3/search/jql. Server/DC: Bearer PAT + /rest/api/2/search.
if [[ "$JIRA_SERVER_NAME" == *.atlassian.net ]]; then
  : "${JIRA_USER_EMAIL:?JIRA_USER_EMAIL is required for Jira Cloud}"
  JIRA_AUTH_HEADER="Authorization: Basic $(printf '%s:%s' "$JIRA_USER_EMAIL" "$JIRA_ACC_TOKEN" | base64 | tr -d '\n')"
  JIRA_SEARCH_API="/rest/api/3/search/jql"
else
  JIRA_AUTH_HEADER="Authorization: Bearer $JIRA_ACC_TOKEN"
  JIRA_SEARCH_API="/rest/api/2/search"
fi

JQL='Project = \"BnR - NetBackup\" AND labels in (NBServerMigrator_2.8) ORDER BY updated DESC'

curl -s \
  -H "$JIRA_AUTH_HEADER" \
  -H "Content-Type: application/json" \
  -X POST \
  "https://$JIRA_SERVER_NAME$JIRA_SEARCH_API" \
  -d "{
    \"jql\": \"$JQL\",
    \"fields\": [\"key\", \"summary\", \"status\", \"assignee\", \"updated\"]
  }" \
| jq -r '
  .issues[] |
  "\(.key)\t\(.fields.status.name)\t\(.fields.assignee.displayName // "Unassigned")\t\(.fields.updated)"
'

