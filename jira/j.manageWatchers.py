#!/usr/bin/env python3
"""
Jira Watcher Manager - Manage watchers on Jira issues.

Manage multiple watcher fields including built-in Watchers, Issue Watchers,
Security Issue Watchers, and Watcher Groups. Supports bulk operations via
JQL queries, file input, and command-line arguments.

================================================================================
AVAILABLE WATCHER FIELDS
================================================================================

  Alias                        Display Name                   Notes
  -------------------------    -----------------------------  -------------------------
  W, watchers                  Watchers                       Built-in Jira Watchers
  IW, issue-watchers,          Issue Watchers                 Multi-user picker
    "Issue Watchers"
  SIW, "Security Issue         Security Issue Watchers        Multi-user picker (default)
    Watchers"
  WG, watcher-groups,          Watcher Groups                 Multi-group picker
    "Watcher Groups"

  Use -W to list fields (resolves live field IDs from Jira), or --custom-field.
  Field IDs are discovered at runtime by display name (Cloud and Server/DC).
  Aliases are case-insensitive. Full names must be quoted.

================================================================================
QUICK START EXAMPLES
================================================================================

  List Fields:
    j.manageWatchers.py -W

  List Watchers:
    j.manageWatchers.py -j PROJ-1234 -l              # SIW (default)
    j.manageWatchers.py -j PROJ-1234 -l -w IW        # Issue Watchers
    j.manageWatchers.py -j PROJ-1234 -l -w W         # built-in watchers
    j.manageWatchers.py -j PROJ-1234 -l -w all       # all fields

  Add Watchers:
    j.manageWatchers.py -j PROJ-1234 -a user1 user2
        j.manageWatchers.py -j PROJ-1234 -a user1 -w SIW
    j.manageWatchers.py -j PROJ-1234 -AF users.txt   # from file

  Remove Watchers:
    j.manageWatchers.py -j PROJ-1234 -r user1 user2
    j.manageWatchers.py -j PROJ-1234 -RF users.txt   # from file

  Set Watchers (replace all):
    j.manageWatchers.py -j PROJ-1234 -s user1 user2 user3
    j.manageWatchers.py -j PROJ-1234 -SF team.txt    # from file

    Clear Watchers (explicitly destructive):
        j.manageWatchers.py -j PROJ-1234 --clear -w SIW

    Important:
        -w selects the watcher field; use '-w SIW', not '-SIW'.
        -SF means --set-file and takes a user-list filename.
        Add/remove operations cannot be combined with set operations.
        Missing, unreadable, or empty user-list files abort without updating issues.

================================================================================
BULK OPERATIONS
================================================================================

  Multiple Issues:
    j.manageWatchers.py -j PROJ-1234 PROJ-5678 PROJ-9999 -a user1

  Issues from File:
    j.manageWatchers.py -JF issues.txt -a user1
    j.manageWatchers.py -JF $op/pvms -a new.user1 new.user2 -r old.user1 old.user2 -w SIW

  Issues from JQL:
    j.manageWatchers.py -q "project = PROJ AND status = Open" -a user1

  Pipe Issues:
    echo "PROJ-1234" | j.manageWatchers.py -a user1

================================================================================
OUTPUT OPTIONS
================================================================================

  Export to CSV:
    j.manageWatchers.py -j PROJ-1234 -l -o watchers.csv

  Row Format (one issue per block):
    j.manageWatchers.py -j PROJ-1234 -l --row
    j.manageWatchers.py -j PROJ-1234 -l -w all --row

  Quiet Mode (less verbose):
    j.manageWatchers.py -j PROJ-1234 -a user1 -Q

  Dry Run (preview without changes):
    j.manageWatchers.py -j PROJ-1234 -a user1 -d

================================================================================
ENVIRONMENT VARIABLES
================================================================================

  Required:
    JIRA_SERVER_NAME   - Jira server hostname (e.g., jira.company.com)
    JIRA_ACC_TOKEN     - Personal access token for authentication

  Optional:
    JIRA_PROJECT_KEY   - Default project key for JQL queries

================================================================================
FILE FORMATS
================================================================================

    Issue file (-JF): One issue ID per line, or mixed text with IDs extracted
    PROJ-1234
    PROJ-5678
    # Comments are supported

    User files (-AF, -RF, -SF): One username per line
    john.doe
    jane.smith
    # Comments are supported
"""

from __future__ import print_function

import os
import sys
import argparse
import csv
import json
import re
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jira_api
from jira_api import load_config, empty_search_hints

try:
    from prettytable import PrettyTable
except ImportError:
    PrettyTable = None

# Force line-buffered stdout/stderr so progress prints appear immediately
# even when output is piped or redirected to a file (instead of being
# fully buffered and only flushed at process exit).
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except AttributeError:
    # Python < 3.7 fallback
    sys.stdout = os.fdopen(sys.stdout.fileno(), 'w', buffering=1)
    sys.stderr = os.fdopen(sys.stderr.fileno(), 'w', buffering=1)

# Load the environment variables configured on the system
load_dotenv()

# Jira credentials and URL
JIRA_SERVER_NAME = os.getenv('JIRA_SERVER_NAME')
JIRA_PROJECT_KEY = os.getenv('JIRA_PROJECT_KEY', '')

# Cloud/Server aware connection settings from jira_api (Basic vs Bearer auth, TLS verify)
_JIRA_CFG_ERROR = None
try:
    _JIRA_CFG = load_config()
    JIRA_URL = _JIRA_CFG.base_url
    JIRA_API_TOKEN = _JIRA_CFG.token
except RuntimeError as _cfg_exc:
    _JIRA_CFG = None
    _JIRA_CFG_ERROR = str(_cfg_exc)
    JIRA_URL = None
    JIRA_API_TOKEN = None

# ---------------------------------------------------------------------------
# Watcher Field Configuration
# ---------------------------------------------------------------------------
# Aliases map to Jira *display names*. Field IDs are resolved at runtime from
# GET /rest/api/2/field so Cloud vs Server/DC remapping does not need hardcoding.
#
# Built-in Watchers always use system id "watches" (Watcher API).
# Custom fields use bulk update via the issue edit API.
#
# To add a new field:
#   'myalias': 'Exact Jira Field Display Name',
# ---------------------------------------------------------------------------

_WATCHER_FIELD_NAMES: Dict[str, str] = {
    # Built-in Jira Watchers
    'watchers': 'Watchers',
    'w': 'Watchers',

    # Issue Watchers - custom multi-user picker
    'issue watchers': 'Issue Watchers',
    'issue-watchers': 'Issue Watchers',
    'iw': 'Issue Watchers',

    # Security Issue Watchers - custom multi-user picker (DEFAULT)
    'security issue watchers': 'Security Issue Watchers',
    'siw': 'Security Issue Watchers',

    # Watcher Groups - custom multi-group picker
    'watcher groups': 'Watcher Groups',
    'watcher-groups': 'Watcher Groups',
    'wg': 'Watcher Groups',
}

# System field id for built-in watchers (never a customfield_*)
_BUILTIN_WATCHERS_ID = 'watches'
_BUILTIN_WATCHERS_NAME = 'Watchers'

# Default watcher field when -w is not specified
DEFAULT_WATCHER_FIELD = 'siw'


def _format_field_aliases(aliases: List[str]) -> str:
    """Pretty-print aliases for -W output."""
    formatted = []
    for a in sorted(aliases, key=len):
        if ' ' in a:
            formatted.append(f'"{a}"')
        elif len(a) <= 3:
            formatted.append(a.upper())
        else:
            formatted.append(a)
    return ', '.join(formatted)


def resolve_watcher_fields(
    client: "JiraClient",
    *,
    required_names: Optional[Set[str]] = None,
) -> Dict[str, Tuple[str, str]]:
    """
    Resolve alias -> (field_id, display_name) against the live Jira field catalog.

    Built-in Watchers maps to system id 'watches'. Custom fields are matched by
    exact display name (case-insensitive).

    If required_names is set, exit when any of those display names cannot be
    resolved. Otherwise missing fields are omitted (with a stderr warning).
    """
    catalog = client.get_fields_by_name()
    resolved: Dict[str, Tuple[str, str]] = {}
    missing: List[str] = []

    for alias, display_name in _WATCHER_FIELD_NAMES.items():
        if display_name == _BUILTIN_WATCHERS_NAME:
            resolved[alias] = (_BUILTIN_WATCHERS_ID, display_name)
            continue

        key = display_name.lower()
        match = catalog.get(key)
        if not match:
            if display_name not in missing:
                missing.append(display_name)
            continue
        resolved[alias] = (match['id'], match['name'])

    if missing:
        needed = {n.lower() for n in (required_names or set())}
        blocking = [n for n in missing if n.lower() in needed] if needed else []
        if blocking:
            print(
                "Error: Could not resolve watcher field(s) on this Jira host by name:",
                file=sys.stderr,
            )
            for name in blocking:
                print(f"  - {name}", file=sys.stderr)
            print(
                "Check the field name in Jira admin, or pass --custom-field ID.",
                file=sys.stderr,
            )
            sys.exit(1)
        print(
            "Warning: watcher field(s) not found on this Jira host "
            "(aliases for these names will be unavailable): "
            + ", ".join(missing),
            file=sys.stderr,
        )

    return resolved

# Issue key pattern (e.g., PROJ-1234)
ISSUE_PATTERN = re.compile(r'^[A-Z]+-\d+$', re.IGNORECASE)


# ---------------------------------------------------------------------------
# Jira Client with Retry Logic
# ---------------------------------------------------------------------------

class JiraClient:
    """Client for interacting with Jira REST API with retry support."""

    def __init__(self, base_url: str, token: str, timeout: int = 30):
        cfg = load_config()
        self.cfg = cfg
        self.base_url = cfg.base_url
        self.token = cfg.token
        self.timeout = timeout
        self.headers = dict(cfg.headers)
        self.headers['Connection'] = 'close'
        self._fields_by_name: Optional[Dict[str, Dict[str, str]]] = None

    def _is_transient_error(self, exc: Exception) -> bool:
        """Check if error is transient and retryable."""
        details = str(exc)
        return any(indicator in details for indicator in [
            'UNEXPECTED_EOF_WHILE_READING',
            'EOF occurred in violation of protocol',
            'SSLEOFError',
            'ConnectionResetError',
            'bad record mac',
        ])

    def _request_with_retry(self, method: str, url: str, params: Optional[Dict] = None,
                            data: Optional[str] = None, operation: str = "Request",
                            max_retries: int = 5) -> requests.Response:
        """Make HTTP request with retry logic for transient failures."""
        # jira_api.request handles Basic/Bearer auth, TLS verify (incl. Zscaler
        # relax) and retries on transient SSL/network/HTTP 429/5xx failures.
        response = jira_api.request(
            method, url,
            params=params,
            data=data,
            timeout=self.timeout,
            max_retries=max_retries,
        )

        if response.status_code == 401:
            # Auth failure applies to every subsequent call too - fail fast
            # instead of retrying or continuing through the rest of the batch.
            print(f"\nError: {operation} failed with HTTP 401 Unauthorized.\n"
                  f"Your JIRA_ACC_TOKEN is missing, invalid, or expired "
                  f"(Cloud also needs JIRA_USER_EMAIL). "
                  f"Please refresh it and try again.", file=sys.stderr)
            sys.exit(1)

        return response

    @staticmethod
    def _friendly_check(response: requests.Response, operation: str) -> None:
        """Raise a clean, user-friendly error (no traceback) for non-2xx responses."""
        if response.ok:
            return
        reason = JiraClient._describe_error(response)
        print(f"\nError: {operation} failed (HTTP {response.status_code}): {reason}",
              file=sys.stderr)
        sys.exit(1)

    def get_fields_by_name(self) -> Dict[str, Dict[str, str]]:
        """
        Return a lowercased display-name -> {id, name} map from /rest/api/2/field.

        Cached per client instance. If multiple fields share a name, prefer a
        custom field over a system field.
        """
        if self._fields_by_name is not None:
            return self._fields_by_name

        url = f"{self.base_url}/rest/api/2/field"
        response = self._request_with_retry('GET', url, operation='List Jira fields')
        self._friendly_check(response, 'List Jira fields')

        by_name: Dict[str, Dict[str, str]] = {}
        for field in response.json() or []:
            name = (field.get('name') or '').strip()
            field_id = (field.get('id') or '').strip()
            if not name or not field_id:
                continue
            key = name.lower()
            entry = {'id': field_id, 'name': name}
            existing = by_name.get(key)
            if existing is None:
                by_name[key] = entry
                continue
            # Prefer customfield_* when names collide with system fields.
            if field_id.startswith('customfield_') and not existing['id'].startswith('customfield_'):
                by_name[key] = entry

        self._fields_by_name = by_name
        return by_name

    def get_issue(self, issue_key: str, fields: Optional[List[str]] = None) -> Optional[Dict]:
        """Fetch a single issue by key."""
        url = f"{self.base_url}/rest/api/2/issue/{issue_key}"
        params = {}
        if fields:
            params['fields'] = ','.join(fields)

        response = self._request_with_retry('GET', url, params=params, operation=f'Fetch {issue_key}')
        if response.status_code == 404:
            return None
        self._friendly_check(response, f'Fetch {issue_key}')
        return response.json()

    @staticmethod
    def _describe_error(response: requests.Response) -> str:
        """Extract a human-readable error message from a Jira API error response."""
        try:
            error_data = response.json()
            error_msgs = error_data.get('errorMessages', [])
            errors = error_data.get('errors', {})
            parts = []
            if error_msgs:
                parts.append('; '.join(error_msgs))
            if errors:
                parts.append('; '.join(f"{k}: {v}" for k, v in errors.items()))
            if parts:
                return '; '.join(parts)
        except Exception:
            pass
        text = (response.text or '').strip()
        return text if text else f"HTTP {response.status_code}"

    def update_issue(self, issue_key: str, fields: Dict) -> bool:
        """Update issue fields."""
        url = f"{self.base_url}/rest/api/2/issue/{issue_key}"
        data = json.dumps({"fields": fields})

        response = self._request_with_retry('PUT', url, data=data, operation=f'Update {issue_key}')
        if response.status_code == 204:
            return True
        print(f"  Update failed for {issue_key} (HTTP {response.status_code}): "
              f"{self._describe_error(response)}", file=sys.stderr)
        return False

    def get_user(self, username: str) -> Optional[Dict]:
        """Fetch user details by username."""
        if self.cfg.is_cloud:
            # Cloud has no username lookup; search by query and prefer exact matches.
            matches = jira_api.user_search(username, max_results=10)
            for user in matches:
                if username.lower() in (str(user.get('emailAddress') or '').lower(),
                                        str(user.get('displayName') or '').lower(),
                                        str(user.get('accountId') or '').lower()):
                    return user
            return matches[0] if matches else None

        url = f"{self.base_url}/rest/api/2/user"
        params = {'username': username}

        response = self._request_with_retry('GET', url, params=params, operation=f'Fetch user {username}')
        if response.status_code == 404:
            return None
        self._friendly_check(response, f'Fetch user {username}')
        return response.json()

    def search_issues(self, jql: str, fields: List[str], max_results: int = 0) -> List[Dict]:
        """Search issues using JQL query."""
        # search_issues/search_all_issues use POST /rest/api/3/search/jql on Cloud
        # and GET /rest/api/2/search on Server/DC.
        try:
            issues = jira_api.search_all_issues(
                jql,
                page_size=100,
                fields=list(fields),
                expand="",
                max_total=max_results if max_results > 0 else None,
            )
        except RuntimeError as exc:
            if "400" in str(exc):
                print(f"JQL Error: {exc}", file=sys.stderr)
                sys.exit(1)
            raise

        all_issues = []
        seen_keys = set()
        for issue in issues:
            key = issue.get('key', '')
            if key and key not in seen_keys:
                seen_keys.add(key)
                all_issues.append(issue)
        return all_issues

    # --- Built-in Watchers API (for 'watches' field) ---

    def get_builtin_watchers(self, issue_key: str) -> List[Dict]:
        """Get watchers using the built-in watchers API."""
        url = f"{self.base_url}/rest/api/2/issue/{issue_key}/watchers"
        response = self._request_with_retry('GET', url, operation=f'Get watchers {issue_key}')
        if response.status_code == 404:
            return []
        self._friendly_check(response, f'Get watchers {issue_key}')
        data = response.json()
        return data.get('watchers', [])

    def add_builtin_watcher(self, issue_key: str, username: str) -> bool:
        """Add a watcher using the built-in watchers API.

        Cloud expects accountId; Server/DC expects username.
        """
        url = f"{self.base_url}/rest/api/2/issue/{issue_key}/watchers"
        identity = username
        if self.cfg.is_cloud:
            user = self.get_user(username)
            identity = (user or {}).get('accountId') or username
        response = self._request_with_retry(
            'POST', url, data=json.dumps(identity),
            operation=f'Add watcher {username} to {issue_key}'
        )
        if response.status_code in (200, 204):
            return True
        print(f"  Add watcher {username} failed for {issue_key} (HTTP {response.status_code}): "
              f"{self._describe_error(response)}", file=sys.stderr)
        return False

    def remove_builtin_watcher(self, issue_key: str, username: str) -> bool:
        """Remove a watcher using the built-in watchers API.

        Cloud uses accountId query param; Server/DC uses username.
        """
        url = f"{self.base_url}/rest/api/2/issue/{issue_key}/watchers"
        if self.cfg.is_cloud:
            user = self.get_user(username)
            account_id = (user or {}).get('accountId') or username
            params = {'accountId': account_id}
        else:
            params = {'username': username}
        response = self._request_with_retry(
            'DELETE', url, params=params,
            operation=f'Remove watcher {username} from {issue_key}'
        )
        if response.status_code in (200, 204):
            return True
        print(f"  Remove watcher {username} failed for {issue_key} (HTTP {response.status_code}): "
              f"{self._describe_error(response)}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Watcher Management
# ---------------------------------------------------------------------------

def _user_label(user: Any) -> str:
    """Human-readable label for a Jira user object (Cloud or Server)."""
    if user is None:
        return ""
    if isinstance(user, str):
        return user
    if not isinstance(user, dict):
        return str(user)
    for key in ("displayName", "name", "emailAddress", "accountId", "value", "key"):
        val = user.get(key)
        if val:
            return str(val)
    return ""


def _user_match_tokens(user: Any) -> Set[str]:
    """Lowercased identity tokens used to match users across Cloud/Server."""
    tokens: Set[str] = set()
    if user is None:
        return tokens
    if isinstance(user, str):
        if user.strip():
            tokens.add(user.strip().lower())
        return tokens
    if not isinstance(user, dict):
        return tokens
    for key in ("accountId", "name", "key", "emailAddress", "displayName", "value"):
        val = user.get(key)
        if val:
            tokens.add(str(val).strip().lower())
    return tokens


def _normalize_watcher_list(raw: Any) -> List[Any]:
    """Normalize custom-field / watches payloads into a list of watcher entries."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        nested = raw.get("watchers")
        if isinstance(nested, list):
            return nested
        return [raw]
    return []


def _watcher_update_payload(user: Dict[str, Any], *, is_cloud: bool) -> Dict[str, Any]:
    """Build the minimal user object Jira accepts when writing a watcher field."""
    if is_cloud:
        account_id = user.get("accountId")
        if account_id:
            return {"accountId": account_id}
        # Force mode / unresolved Cloud identity: keep whatever we have.
        if user.get("name"):
            return {"name": user.get("name")}
        return user
    name = user.get("name")
    if name:
        return {"name": name}
    return user


class WatcherManager:
    """Manage issue watchers for configurable custom fields."""

    def __init__(self, client: JiraClient, custom_field: str):
        self.client = client
        self.custom_field = custom_field
        self._user_cache: Dict[str, Optional[Dict]] = {}
        # Check if using built-in watchers field
        self.is_builtin = (custom_field == 'watches')
        self.is_cloud = bool(getattr(getattr(client, "cfg", None), "is_cloud", False))

    def get_user_details(self, username: str) -> Optional[Dict]:
        """Get user details with caching."""
        if username not in self._user_cache:
            self._user_cache[username] = self.client.get_user(username)
        return self._user_cache[username]

    def get_watchers(self, issue_key: str) -> List[Any]:
        """Get current watchers for an issue."""
        if self.is_builtin:
            # Use built-in watchers API
            return _normalize_watcher_list(self.client.get_builtin_watchers(issue_key))
        else:
            # Use custom field
            issue = self.client.get_issue(issue_key, fields=[self.custom_field])
            if not issue:
                print(f"Warning: Issue {issue_key} not found", file=sys.stderr)
                return []
            raw = issue.get('fields', {}).get(self.custom_field)
            watchers = _normalize_watcher_list(raw)
            if raw is not None and not isinstance(raw, list) and not (
                isinstance(raw, dict) and isinstance(raw.get("watchers"), list)
            ):
                print(
                    f"Warning: {issue_key} field {self.custom_field} has unexpected type "
                    f"{type(raw).__name__}; normalized to {len(watchers)} entr(y/ies).",
                    file=sys.stderr,
                )
            return watchers

    def get_watcher_names(self, issue_key: str) -> List[str]:
        """Get current watcher display labels for an issue."""
        watchers = self.get_watchers(issue_key)
        labels = []
        for watcher in watchers:
            label = _user_label(watcher)
            if label:
                labels.append(label)
        return labels

    def update_watchers(self, issue_key: str, watchers: List[Dict], dry_run: bool = False) -> bool:
        """Update watchers for an issue."""
        if dry_run:
            return True

        if self.is_builtin:
            # Built-in watchers don't support bulk update, handled separately
            # This method shouldn't be called for built-in watchers
            print("Warning: Built-in watchers don't support bulk update", file=sys.stderr)
            return False

        success = self.client.update_issue(issue_key, {self.custom_field: watchers})
        return success

    def update_builtin_watchers(self, issue_key: str,
                                 add_users: List[str], remove_users: List[str],
                                 dry_run: bool = False) -> Tuple[List[str], List[str]]:
        """Update built-in watchers by adding/removing individual users.
        Returns (added_users, removed_users)."""
        added = []
        removed = []

        for username in remove_users:
            if dry_run:
                removed.append(username)
            else:
                if self.client.remove_builtin_watcher(issue_key, username):
                    removed.append(username)
                else:
                    print(f"  Failed to remove {username}", file=sys.stderr)

        for username in add_users:
            if dry_run:
                added.append(username)
            else:
                if self.client.add_builtin_watcher(issue_key, username):
                    added.append(username)
                else:
                    print(f"  Failed to add {username}", file=sys.stderr)

        return added, removed

    def add_watchers(self, watcher_list: List[Dict], users_to_add: List[str],
                     verbose: bool = True, force: bool = False) -> Tuple[List[Dict], List[str]]:
        """
        Add users to watcher list.
        Returns (updated_list, list_of_added_users).
        If force=True, skip user validation (for groups/DLs).
        """
        existing_tokens: Set[str] = set()
        for watcher in watcher_list:
            existing_tokens.update(_user_match_tokens(watcher))
        added = []
        result = list(watcher_list)

        for username in users_to_add:
            if force:
                if username.lower() in existing_tokens:
                    if verbose:
                        print(f"  {username} already in watcher list")
                    continue
                if verbose:
                    print(f"  Adding {username} (force mode)")
                payload = (
                    {"accountId": username} if self.is_cloud and len(username) > 20
                    else {"name": username}
                )
                result.append(payload)
                existing_tokens.add(username.lower())
                added.append(username)
            else:
                user = self.get_user_details(username)
                if not user:
                    print(f"Warning: User '{username}' not found, skipping", file=sys.stderr)
                    continue

                user_tokens = _user_match_tokens(user)
                if user_tokens & existing_tokens:
                    if verbose:
                        print(f"  {_user_label(user)} already in watcher list")
                    continue

                if verbose:
                    print(f"  Adding {_user_label(user)}")
                # Keep full user object for local labels; write path strips identity.
                result.append(user)
                existing_tokens.update(user_tokens)
                added.append(_user_label(user) or username)

        return result, added

    def remove_watchers(self, watcher_list: List[Dict], users_to_remove: List[str],
                        verbose: bool = True) -> Tuple[List[Dict], List[str]]:
        """
        Remove users from watcher list.
        Returns (updated_list, list_of_removed_users).
        """
        removed = []

        # Build lookup of users to remove (Cloud: accountId; Server: name)
        remove_urls = set()
        remove_tokens: Set[str] = set()
        for username in users_to_remove:
            user = self.get_user_details(username)
            if user:
                if user.get('self'):
                    remove_urls.add(user.get('self'))
                remove_tokens.update(_user_match_tokens(user))
            else:
                remove_tokens.add(username.lower())

        result = []
        for watcher in watcher_list:
            watcher_url = watcher.get('self') if isinstance(watcher, dict) else None
            watcher_tokens = _user_match_tokens(watcher)
            watcher_label = _user_label(watcher)

            if (watcher_url and watcher_url in remove_urls) or (watcher_tokens & remove_tokens):
                if verbose:
                    print(f"  Removing {watcher_label or next(iter(watcher_tokens), '?')}")
                removed.append(watcher_label or next(iter(watcher_tokens), ''))
            else:
                result.append(watcher)

        return result, removed

    def set_watchers(self, users: List[str], verbose: bool = True, force: bool = False) -> List[Dict]:
        """
        Create a new watcher list from usernames.
        Returns list of user dicts.
        If force=True, skip user validation (for groups/DLs).
        """
        result = []
        for username in users:
            if force:
                if verbose:
                    print(f"  Setting {username} (force mode)")
                payload = (
                    {"accountId": username} if self.is_cloud and len(username) > 20
                    else {"name": username}
                )
                result.append(payload)
            else:
                user = self.get_user_details(username)
                if not user:
                    print(f"Warning: User '{username}' not found, skipping", file=sys.stderr)
                    continue
                if verbose:
                    print(f"  Setting {_user_label(user)}")
                # Keep full user object for local labels; write path strips identity.
                result.append(user)
        return result


# ---------------------------------------------------------------------------
# Input/Output Utilities
# ---------------------------------------------------------------------------

def load_lines_from_file(filepath: str) -> List[str]:
    """Load non-empty, non-comment lines from file."""
    if not filepath:
        raise ValueError("A user-list file path is required")

    lines = []
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith('#'):
                    continue
                # Strip inline comments
                if '#' in stripped:
                    stripped = stripped.split('#', 1)[0].strip()
                if stripped:
                    lines.append(stripped)
    except OSError as exc:
        raise OSError(f"Unable to read user-list file '{filepath}': {exc}") from exc
    return lines


def load_user_file(filepath: str, operation: str) -> List[str]:
    """Load a non-empty user list and abort before updates on file errors."""
    try:
        users = load_lines_from_file(filepath)
    except (OSError, UnicodeError) as exc:
        print(f"Error: Could not load {operation} user file '{filepath}': {exc}",
              file=sys.stderr)
        sys.exit(1)

    if not users:
        print(f"Error: {operation.capitalize()} user file '{filepath}' is empty; "
              "no issues were updated.", file=sys.stderr)
        sys.exit(1)
    return users


def parse_issue_keys_from_text(text: str) -> List[str]:
    """Extract issue keys from text."""
    # Find all PROJ-NNNN patterns
    matches = re.findall(r'[A-Z]+-\d+', text, re.IGNORECASE)
    # Normalize to uppercase and dedupe while preserving order
    seen = set()
    result = []
    for m in matches:
        key = m.upper()
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result


def read_stdin_input() -> Optional[str]:
    """Read from stdin if available (non-blocking check)."""
    import select
    if select.select([sys.stdin], [], [], 0.0)[0]:
        return sys.stdin.read()
    return None


def print_watchers_table(results: List[Dict], output_file: Optional[str] = None,
                         field_name: str = 'Watchers', row_format: bool = False):
    """Print watcher information in table format."""
    if not results:
        print("No results to display.")
        return

    if output_file:
        # Export to CSV
        with open(output_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(['Issue Key', field_name, 'Count'])
            for r in results:
                writer.writerow([r['key'], ', '.join(r['watchers']), r['count']])
        print(f"Exported {len(results)} issues to {output_file}", file=sys.stderr)
        return

    if row_format:
        # Row format: one issue per block
        for r in results:
            print(f"Issue Key: {r['key']}")
            watchers_str = ', '.join(sorted(r['watchers'])) if r['watchers'] else '(none)'
            print(f"{field_name} ({r['count']}): {watchers_str}")
            print()
        return

    # Wrap long watcher lists for better readability
    max_width = 70

    if PrettyTable:
        table = PrettyTable()
        table.field_names = ['Issue Key', field_name, 'Count']
        table.align['Issue Key'] = 'l'
        table.align[field_name] = 'l'
        table.align['Count'] = 'c'
        table.max_width[field_name] = max_width

        for r in results:
            watchers_str = ', '.join(sorted(r['watchers'])) if r['watchers'] else '(none)'
            # Wrap long lines
            if len(watchers_str) > max_width:
                wrapped = textwrap.fill(watchers_str, width=max_width)
            else:
                wrapped = watchers_str
            table.add_row([r['key'], wrapped, r['count']])
        print(table)
    else:
        # Simple format
        print(f"{'Issue Key':<15} {field_name:<60} {'Count'}")
        print("-" * 80)
        for r in results:
            watchers_str = ', '.join(sorted(r['watchers'])) if r['watchers'] else '(none)'
            if len(watchers_str) > 55:
                watchers_str = watchers_str[:52] + '...'
            print(f"{r['key']:<15} {watchers_str:<60} {r['count']}")


def print_update_results(results: List[Dict], output_file: Optional[str] = None):
    """Print update results in table format."""
    if not results:
        print("No results to display.")
        return

    if output_file:
        with open(output_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(['Issue Key', 'Before', 'After', 'Added', 'Removed', 'Status'])
            for r in results:
                writer.writerow([
                    r['key'],
                    ', '.join(sorted(r['before'])),
                    ', '.join(sorted(r['after'])),
                    ', '.join(sorted(r.get('added', []))),
                    ', '.join(sorted(r.get('removed', []))),
                    r['status']
                ])
        print(f"Exported {len(results)} results to {output_file}", file=sys.stderr)
        return

    max_width = 35

    if PrettyTable:
        table = PrettyTable()
        table.field_names = ['Issue Key', 'Before', 'After', 'Status']
        table.align['Issue Key'] = 'l'
        table.align['Before'] = 'l'
        table.align['After'] = 'l'
        table.align['Status'] = 'c'
        table.max_width['Before'] = max_width
        table.max_width['After'] = max_width

        for r in results:
            before_str = ', '.join(sorted(r['before']))
            after_str = ', '.join(sorted(r['after']))
            before = textwrap.fill(before_str, width=max_width) if len(before_str) > max_width else before_str
            after = textwrap.fill(after_str, width=max_width) if len(after_str) > max_width else after_str
            table.add_row([r['key'], before, after, r['status']])
        print(table)
    else:
        for r in results:
            print(f"\n{r['key']}:")
            print(f"  Before: {', '.join(sorted(r['before']))}")
            print(f"  After:  {', '.join(sorted(r['after']))}")
            print(f"  Status: {r['status']}")


# ---------------------------------------------------------------------------
# Command Handlers
# ---------------------------------------------------------------------------

def cmd_list_watchers(client: JiraClient, issue_keys: List[str],
                      custom_field: str, field_name: str = 'Watchers',
                      output_file: Optional[str] = None, quiet: bool = False,
                      row_format: bool = False):
    """List watchers for issues."""
    manager = WatcherManager(client, custom_field=custom_field)
    results = []

    if not quiet:
        print(f"\nField: {field_name} ({custom_field})", file=sys.stderr)

    def fetch_watchers(key):
        """Fetch watchers for a single issue."""
        watchers = manager.get_watcher_names(key)
        return {'key': key, 'watchers': watchers, 'count': len(watchers)}

    # Parallel fetch
    with ThreadPoolExecutor(max_workers=min(10, len(issue_keys))) as executor:
        futures = {executor.submit(fetch_watchers, key): key for key in issue_keys}
        for future in as_completed(futures):
            key = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                print(f"Error fetching watchers for {key}: {exc}", file=sys.stderr)
                result = {'key': key, 'watchers': [], 'count': 0}
            if not quiet:
                count = result.get('count', 0)
                print(
                    f"Fetched watchers for {key} ({count})",
                    file=sys.stderr,
                )
            results.append(result)

    # Sort results to maintain original order
    key_order = {key: i for i, key in enumerate(issue_keys)}
    results.sort(key=lambda x: key_order[x['key']])

    if not quiet:
        print(file=sys.stderr)  # Blank line between progress and output
    print_watchers_table(results, output_file, field_name, row_format)
    return results


def cmd_update_watchers(client: JiraClient, issue_keys: List[str],
                        add_users: List[str], remove_users: List[str],
                        custom_field: str, field_name: str = 'Watchers',
                        set_users: Optional[List[str]] = None,
                        dry_run: bool = False, quiet: bool = False,
                        output_file: Optional[str] = None, force: bool = False):
    """Add/remove/set watchers for issues."""
    manager = WatcherManager(client, custom_field=custom_field)
    results = []
    is_builtin = (custom_field == 'watches')
    prepared_set_users = None

    if not is_builtin and not force:
        invalid_add_users = [user for user in add_users if not manager.get_user_details(user)]
        if invalid_add_users:
            print("Error: Unknown user(s) for add; no issues were updated: " +
                  ", ".join(invalid_add_users), file=sys.stderr)
            sys.exit(1)

        if set_users is not None:
            prepared_set_users = manager.set_watchers(set_users, verbose=not quiet, force=False)
            if len(prepared_set_users) != len(set_users):
                print("Error: Could not validate every set user; no issues were updated.",
                      file=sys.stderr)
                sys.exit(1)
    elif set_users is not None:
        prepared_set_users = manager.set_watchers(set_users, verbose=not quiet, force=force)

    print(f"\nField: {field_name} ({custom_field})")
    if is_builtin:
        print("(Using built-in Jira watchers API)")

    for key in issue_keys:
        print(f"\n{'='*60}")
        print(f"Processing {key}")
        print(f"{'='*60}")

        # Get current watchers
        current_watchers = manager.get_watchers(key)
        before_names = [label for label in (_user_label(w) for w in current_watchers) if label]

        if is_builtin:
            # Built-in watchers: handle add/remove individually
            actual_add = list(add_users)
            actual_remove = list(remove_users)

            if set_users is not None:
                # Set mode: remove all current, add all new
                actual_remove = [n for n in before_names if n not in set_users]
                actual_add = [u for u in set_users if u not in before_names]
                print(f"Setting {field_name} (built-in mode):")

            if actual_remove:
                print(f"Removing from {field_name}:")
                for u in actual_remove:
                    if not quiet:
                        print(f"  Removing {u}")

            if actual_add:
                print(f"Adding to {field_name}:")
                for u in actual_add:
                    if not quiet:
                        print(f"  Adding {u}")

            # Calculate expected after state
            after_names = [n for n in before_names if n not in actual_remove]
            after_names.extend([u for u in actual_add if u not in after_names])

            print(f"\nBefore: {before_names}")
            print(f"After:  {after_names}")

            # Execute updates
            if set(before_names) == set(after_names):
                status = "No changes"
                added = []
                removed = []
            elif dry_run:
                status = "Dry run (not updated)"
                added = actual_add
                removed = actual_remove
            else:
                added, removed = manager.update_builtin_watchers(
                    key, actual_add, actual_remove, dry_run=False)
                status = "Updated"

            print(f"\nStatus: {status}")

        else:
            # Custom field: bulk update
            if set_users is not None:
                # Set mode: replace entire list
                print(f"Setting {field_name}:")
                final_watchers = prepared_set_users or []
                added = set_users
                removed = before_names
            else:
                # Add/Remove mode
                final_watchers = current_watchers[:]

                if remove_users:
                    print(f"Removing from {field_name}:")
                    final_watchers, removed = manager.remove_watchers(
                        final_watchers, remove_users, verbose=not quiet)
                else:
                    removed = []

                if add_users:
                    print(f"Adding to {field_name}:")
                    final_watchers, added = manager.add_watchers(
                        final_watchers, add_users, verbose=not quiet, force=force)
                else:
                    added = []

            # Cloud user objects use displayName/accountId, not Server "name".
            after_names = [
                label for label in (_user_label(w) for w in final_watchers) if label
            ]

            print(f"\nBefore: {before_names}")
            print(f"After:  {after_names}")

            # Prefer add/remove deltas for no-op detection; name-set compare is a
            # fallback for set-mode (and avoids false updates when Cloud labels
            # differ from accountId-only write payloads).
            if set_users is not None:
                no_change = set(before_names) == set(after_names)
            else:
                no_change = not added and not removed

            if no_change:
                status = "No changes"
                print(f"\nStatus: {status}")
            elif dry_run:
                status = "Dry run (not updated)"
                print(f"\nStatus: {status}")
            else:
                # Write minimal Cloud/Server identity objects; keep full objects
                # only for local Before/After labeling above.
                write_payload = [
                    _watcher_update_payload(w, is_cloud=manager.is_cloud)
                    if isinstance(w, dict) else w
                    for w in final_watchers
                ]
                success = manager.update_watchers(key, write_payload)
                status = "Updated" if success else "Failed"
                print(f"\nStatus: {status}")

        results.append({
            'key': key,
            'before': before_names,
            'after': after_names,
            'added': added if isinstance(added, list) else [],
            'removed': removed if isinstance(removed, list) else [],
            'status': status
        })

    if output_file:
        print_update_results(results, output_file)

    return results


# ---------------------------------------------------------------------------
# Argument Parsing
# ---------------------------------------------------------------------------

def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Manage watchers on Jira issues. Supports multiple watcher fields '
                    'including built-in Watchers, Issue Watchers, Security Issue Watchers, '
                    'and Watcher Groups. Use -W to list available fields.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )

    # Input sources
    input_group = parser.add_argument_group('Input Sources',
        'Specify which issues to process. Multiple sources can be combined.')
    input_group.add_argument(
        '-j', '--jira-ids', nargs='+', dest='jira_ids', metavar='ID',
        help='Issue IDs to process (e.g., -j PROJ-1234 PROJ-5678)')
    input_group.add_argument(
        '-JF', '--file', type=str, metavar='FILE',
        help='File containing issue IDs (one per line, comments with #)')
    input_group.add_argument(
        '-q', '--jql', type=str, metavar='JQL',
        help='JQL query to select issues (e.g., "project = PROJ AND status = Open")')

    # Operations
    ops_group = parser.add_argument_group('Operations',
        'What to do with watchers. Default is -l (list) if no operation specified.')
    ops_group.add_argument(
        '-l', '--list', action='store_true',
        help='List current watchers (default if no operation specified)')
    ops_group.add_argument(
        '-a', '--add', nargs='*', default=[], metavar='USER',
        help='Add users as watchers (e.g., -a john.doe jane.smith)')
    ops_group.add_argument(
        '-r', '--remove', nargs='*', default=[], metavar='USER',
        help='Remove users from watchers (e.g., -r john.doe)')
    ops_group.add_argument(
        '-s', '--set', nargs='*', default=None, dest='set_users', metavar='USER',
        help='Replace the entire watcher list (cannot combine with add/remove)')
    ops_group.add_argument(
        '--clear', action='store_true',
        help='Explicitly clear the selected watcher field for every issue (destructive)')

    # User lists from file
    file_group = parser.add_argument_group('User Lists from File',
        'Load usernames from files instead of command line.')
    file_group.add_argument(
        '-AF', '--add-file', type=str, metavar='FILE',
        help='File with usernames to add (one per line)')
    file_group.add_argument(
        '-RF', '--remove-file', type=str, metavar='FILE',
        help='File with usernames to remove (one per line)')
    file_group.add_argument(
        '-SF', '--set-file', type=str, metavar='FILE',
        help='File with usernames to replace the watcher list; file must be non-empty')

    # Output options
    output_group = parser.add_argument_group('Output Options')
    output_group.add_argument(
        '-o', '--output', type=str, metavar='FILE',
        help='Export results to CSV file')
    output_group.add_argument(
        '-Q', '--quiet', action='store_true',
        help='Suppress verbose output (show only summary)')
    output_group.add_argument(
        '--row', action='store_true',
        help='Row format: print each issue with watchers on separate lines')

    # Execution options
    exec_group = parser.add_argument_group('Execution Options')
    exec_group.add_argument(
        '-d', '--dry-run', action='store_true',
        help='Preview changes without actually updating issues')
    exec_group.add_argument(
        '-m', '--max', type=int, default=0, metavar='N',
        help='Limit number of issues to process (0 = unlimited)')
    exec_group.add_argument(
        '-F', '--force', action='store_true',
        help='Skip user validation (use for groups/distribution lists)')

    # Watcher field selection
    field_group = parser.add_argument_group('Watcher Field Selection',
        f'Choose which watcher field to manage. Default: {DEFAULT_WATCHER_FIELD}')
    field_group.add_argument(
        '-w', '--watcher-field', type=str, default=DEFAULT_WATCHER_FIELD,
        metavar='FIELD',
        help='Watcher field alias (e.g., SIW, IW, WG, W, "all" for all fields). '
             'Use -w SIW to select SIW; -SF is set-file. Use -W to list fields')
    field_group.add_argument(
        '-W', '--list-fields', action='store_true',
        help='List all available watcher fields with their IDs and exit')
    field_group.add_argument(
        '--custom-field', type=str, metavar='ID',
        help='Use a custom field ID directly (e.g., customfield_12345)')

    args = parser.parse_args()
    has_set_source = args.set_users is not None or args.set_file is not None
    has_add_or_remove = bool(args.add or args.remove or args.add_file or args.remove_file)
    has_operation = has_set_source or has_add_or_remove or args.clear

    if args.clear:
        if has_set_source or has_add_or_remove:
            parser.error('--clear cannot be combined with add, remove, --set, or --set-file')
        args.set_users = []
    elif args.set_users == []:
        parser.error('empty --set is destructive; use --clear to explicitly clear the field')

    if args.set_file and args.set_users is not None:
        parser.error('--set and --set-file cannot be combined')
    if has_set_source and has_add_or_remove:
        parser.error(
            'set mode replaces the entire list and cannot be combined with add/remove. '
            'If you meant to select the SIW field, use -w SIW (not -SIW).'
        )
    if args.list and has_operation:
        parser.error('--list cannot be combined with watcher update operations')

    return args


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    """Main entry point."""
    args = parse_args()
    print(f"[CMD] {' '.join(sys.argv)}", file=sys.stderr)

    # Validate environment (needed for -W runtime ID resolution too)
    if not JIRA_URL or not JIRA_API_TOKEN:
        print("Error: JIRA_SERVER_NAME and JIRA_ACC_TOKEN environment variables required."
              + (f" ({_JIRA_CFG_ERROR})" if _JIRA_CFG_ERROR else ""),
              file=sys.stderr)
        sys.exit(1)

    # Initialize client early so field IDs can be resolved from the live catalog.
    client = JiraClient(JIRA_URL, JIRA_API_TOKEN)

    field_key = args.watcher_field.lower()
    all_fields = (field_key == 'all')  # Special case for -w all
    required_names: Optional[Set[str]] = None
    if not args.list_fields and not args.custom_field and not all_fields:
        if field_key in _WATCHER_FIELD_NAMES:
            required_names = {_WATCHER_FIELD_NAMES[field_key]}
        elif not args.watcher_field.startswith('customfield_'):
            # Unknown alias — still resolve catalog so -W-style hints stay useful,
            # then fail in the alias lookup below.
            required_names = None

    watcher_fields = resolve_watcher_fields(client, required_names=required_names)

    if args.list_fields:
        print()
        print("=" * 88)
        print("AVAILABLE WATCHER FIELDS (resolved from live Jira)")
        print("=" * 88)
        print()
        print(f"  {'Alias':<35} {'Field ID':<22} Display Name")
        print(f"  {'-'*33:<35} {'-'*20:<22} {'-'*20}")

        by_name: Dict[str, Dict[str, Any]] = {}
        for alias, (field_id, display_name) in watcher_fields.items():
            if display_name not in by_name:
                by_name[display_name] = {'field_id': field_id, 'aliases': []}
            by_name[display_name]['aliases'].append(alias)

        for display_name, info in sorted(by_name.items(), key=lambda x: x[0]):
            aliases = _format_field_aliases(info['aliases'])
            print(f"  {aliases:<35} {info['field_id']:<22} {display_name}")

        host_type = 'Cloud' if getattr(client.cfg, 'is_cloud', False) else 'Server/DC'
        print()
        print(f"  Host: {client.base_url} ({host_type})")
        print(f"  Default field: {DEFAULT_WATCHER_FIELD.upper()}")
        print(f"  Use -w all to list all watcher fields at once (list mode only).")
        print()
        print("  Aliases are case-insensitive. Full names must be quoted on command line.")
        print("  Note: 'watchers' (W) uses the built-in Jira Watchers API.")
        print("  Field IDs are discovered at runtime by display name.")
        print()
        print("  Use --custom-field ID to use an unlisted custom field.")
        print()
        sys.exit(0)

    # Resolve watcher field (case-insensitive lookup)
    if all_fields:
        # Will iterate through all fields later
        custom_field = None
        field_name = None
    elif args.custom_field:
        # Direct custom field ID
        custom_field = args.custom_field
        field_name = f"Custom ({custom_field})"
    elif field_key in watcher_fields:
        custom_field, field_name = watcher_fields[field_key]
    elif args.watcher_field.startswith('customfield_'):
        # Allow direct field ID via -w too
        custom_field = args.watcher_field
        field_name = f"Custom ({custom_field})"
    else:
        print(f"Error: Unknown watcher field '{args.watcher_field}'.", file=sys.stderr)
        print("Use -W to list available fields, or --custom-field for unlisted fields.",
              file=sys.stderr)
        sys.exit(1)

    # Collect issue keys from all sources
    issue_keys = []

    # From command line
    if args.jira_ids:
        issue_keys.extend(args.jira_ids)

    # From file
    if args.file:
        file_content = ""
        try:
            with open(args.file, 'r', encoding='utf-8') as f:
                file_content = f.read()
        except FileNotFoundError:
            print(f"Error: Issue file not found: {args.file}", file=sys.stderr)
            sys.exit(1)
        except PermissionError:
            print(f"Error: Permission denied reading issue file: {args.file}", file=sys.stderr)
            sys.exit(1)
        file_keys = parse_issue_keys_from_text(file_content)
        issue_keys.extend(file_keys)
        if not args.quiet:
            print(f"Loaded {len(file_keys)} issues from {args.file}", file=sys.stderr)

    # From stdin
    stdin_input = read_stdin_input()
    if stdin_input:
        stdin_keys = parse_issue_keys_from_text(stdin_input)
        issue_keys.extend(stdin_keys)
        if not args.quiet and stdin_keys:
            print(f"Loaded {len(stdin_keys)} issues from stdin", file=sys.stderr)

    # From JQL
    if args.jql:
        if not args.quiet:
            print(f"Executing JQL: {args.jql}", file=sys.stderr)
        issues = client.search_issues(args.jql, ['key'], max_results=args.max or 0)
        if not issues:
            empty_search_hints(args.jql)
        jql_keys = [i['key'] for i in issues]
        issue_keys.extend(jql_keys)
        if not args.quiet:
            print(f"Found {len(jql_keys)} issues from JQL", file=sys.stderr)

    # Deduplicate and validate
    seen = set()
    unique_keys = []
    for key in issue_keys:
        key_upper = key.upper()
        if key_upper not in seen:
            seen.add(key_upper)
            unique_keys.append(key_upper)
    issue_keys = unique_keys

    # Apply max limit
    if args.max > 0 and len(issue_keys) > args.max:
        issue_keys = issue_keys[:args.max]
        if not args.quiet:
            print(f"Limited to first {args.max} issues", file=sys.stderr)

    if not issue_keys:
        if args.jql:
            print("No issues found matching the JQL query.", file=sys.stderr)
        else:
            print("Error: No issue keys provided. Use -j, -JF, -q, or pipe to stdin.",
                  file=sys.stderr)
        # Zero results from JQL (hints already printed) is a non-zero exit.
        sys.exit(2 if args.jql else 1)

    # Collect users to add/remove/set
    add_users = list(args.add) if args.add else []
    remove_users = list(args.remove) if args.remove else []
    set_users = list(args.set_users) if args.set_users is not None else None

    # Load users from files
    if args.add_file:
        file_users = load_user_file(args.add_file, 'add')
        add_users.extend(file_users)
        if not args.quiet:
            print(f"Loaded {len(file_users)} users to add from {args.add_file}", file=sys.stderr)

    if args.remove_file:
        file_users = load_user_file(args.remove_file, 'remove')
        remove_users.extend(file_users)
        if not args.quiet:
            print(f"Loaded {len(file_users)} users to remove from {args.remove_file}", file=sys.stderr)

    if args.set_file:
        set_users = load_user_file(args.set_file, 'set')
        if not args.quiet:
            print(f"Loaded {len(set_users)} users to set from {args.set_file}", file=sys.stderr)

    # Determine operation
    is_list = args.list
    is_update = add_users or remove_users or set_users is not None

    # Default to list if no operation specified
    if not is_list and not is_update:
        is_list = True

    # Handle -w all (all fields)
    if all_fields:
        if is_update:
            print("Error: -w all is only supported for listing (-l), not for add/remove/set.",
                  file=sys.stderr)
            sys.exit(1)

        # Get unique fields (dedupe by field_id)
        unique_fields = {}
        for alias, (fid, fname) in watcher_fields.items():
            if fid not in unique_fields:
                unique_fields[fid] = fname

        if args.row:
            # Row format for -w all: group by issue key (parallel fetch)
            all_results = {}  # key -> {field_name: watchers}

            def fetch_field_watchers(fid, fname, key):
                """Fetch watchers for a single field/issue combination."""
                manager = WatcherManager(client, custom_field=fid)
                watchers = manager.get_watcher_names(key)
                return (key, fname, watchers)

            # Build list of all fetch tasks
            fetch_tasks = []
            for fid, fname in sorted(unique_fields.items(), key=lambda x: x[1]):
                for key in issue_keys:
                    fetch_tasks.append((fid, fname, key))

            # Parallel fetch all combinations
            with ThreadPoolExecutor(max_workers=min(10, len(fetch_tasks))) as executor:
                futures = {
                    executor.submit(fetch_field_watchers, fid, fname, key): (fname, key)
                    for fid, fname, key in fetch_tasks
                }
                for future in as_completed(futures):
                    fname, key = futures[future]
                    if not args.quiet:
                        print(f"Fetched {fname} for {key}", file=sys.stderr)
                    issue_key, field_name_result, watchers = future.result()
                    if issue_key not in all_results:
                        all_results[issue_key] = {}
                    all_results[issue_key][field_name_result] = watchers

            # Separator between progress and output
            if not args.quiet:
                print(file=sys.stderr)

            # Print in row format grouped by issue
            for key in issue_keys:
                if key in all_results:
                    print(f"Issue Key: {key}")
                    for fname in sorted(all_results[key].keys()):
                        watchers = all_results[key][fname]
                        count = len(watchers)
                        watchers_str = ', '.join(sorted(watchers)) if watchers else '(none)'
                        print(f"{fname} ({count}): {watchers_str}")
                    print()
        else:
            # Table format: separate table per field
            for fid, fname in sorted(unique_fields.items(), key=lambda x: x[1]):
                cmd_list_watchers(client, issue_keys, fid, fname,
                                  args.output, args.quiet, args.row)
    elif is_list:
        cmd_list_watchers(client, issue_keys, custom_field, field_name,
                          args.output, args.quiet, args.row)
    else:
        cmd_update_watchers(
            client, issue_keys,
            add_users, remove_users,
            custom_field, field_name,
            set_users=set_users,
            dry_run=args.dry_run,
            quiet=args.quiet,
            output_file=args.output,
            force=args.force
        )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled by user.", file=sys.stderr)
        sys.exit(130)
    except requests.exceptions.ConnectionError:
        print(f"\nError: Could not connect to Jira server ({JIRA_URL}). "
              f"Check the server name and your network connection.", file=sys.stderr)
        sys.exit(1)
    except requests.exceptions.Timeout:
        print(f"\nError: Request to Jira server ({JIRA_URL}) timed out. "
              f"The server may be slow or unreachable; try again.", file=sys.stderr)
        sys.exit(1)
    except requests.exceptions.SSLError as exc:
        print(f"\nError: SSL/TLS connection to Jira server failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except requests.exceptions.RequestException as exc:
        print(f"\nError: Jira request failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"\nError: Unexpected failure: {exc}", file=sys.stderr)
        if os.getenv('JIRA_DEBUG'):
            raise
        print("Set JIRA_DEBUG=1 to see the full traceback.", file=sys.stderr)
        sys.exit(1)
