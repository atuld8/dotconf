#!/usr/bin/env python3
import os
import sys
import argparse
from tabulate import tabulate
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jira_api import load_config, user_search, format_user_row

cfg = load_config()

# Jira credentials and URL
JIRA_PROJECT_KEY    = os.getenv('JIRA_PROJECT_KEY')

parser = argparse.ArgumentParser(description='Get Jira user name details.')
parser.add_argument('jira_user_str', type=str, help='The user string of the Jira (name, e-mail or part of either)')
parser.add_argument('--exact', action='store_true',
                    help='Only users whose display name, e-mail or username equals the string (case-insensitive)')
parser.add_argument('--all', action='store_true',
                    help='Show everything Jira returns (no word filtering, include inactive users)')

args = parser.parse_args()
print(f"[CMD] {' '.join(sys.argv)}", file=sys.stderr)
# A shell-escaped space ("atul\ das" inside double quotes) arrives with a literal
# backslash; drop it and collapse whitespace so the query is "atul das".
JIRA_ASSIGNEE_NAME      = ' '.join(args.jira_user_str.replace('\\', ' ').split())

# Search users (Cloud: query=, Server: username=)
try:
    users = user_search(JIRA_ASSIGNEE_NAME)
except (RuntimeError, ValueError) as e:
    print(f'Failed to retrive user data for user string {JIRA_ASSIGNEE_NAME}: {e}')
    sys.exit(1)



def _fields(user):
    return [str(user.get(k) or '').lower() for k in ('displayName', 'emailAddress', 'name', 'key', 'accountId')]


if users and not args.all:
    # Jira's user search is a loose prefix match on any word, so "atul das" also
    # returns every other Atul and every other Das. Keep users matching ALL words.
    found = len(users)
    words = [w.lower() for w in JIRA_ASSIGNEE_NAME.split()]
    users = [u for u in users if u.get('active', True)]
    if args.exact:
        users = [u for u in users if JIRA_ASSIGNEE_NAME.lower() in _fields(u)]
    else:
        users = [u for u in users if all(any(w in f for f in _fields(u)) for w in words)]
    print(f"[INFO] Jira returned {found} user(s); {len(users)} match all of {words}"
          f"{' exactly' if args.exact else ''} (use --all to see everything)", file=sys.stderr)

if users:
    print(f"\n\nUser ID (accountId) for {JIRA_ASSIGNEE_NAME}")
    table = [format_user_row(user) for user in users]
    id_header = 'AccountId' if cfg.is_cloud else 'Key'
    print(tabulate(table, headers=[id_header, 'Name', 'Email-Address']))
else:
    print(f"No users found for query {JIRA_ASSIGNEE_NAME}")
