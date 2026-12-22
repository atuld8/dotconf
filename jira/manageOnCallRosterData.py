#!/usr/bin/env python3
"""manageOnCallRosterData.py - manage the ROSTER on-call data in Jira and Excel.

One tool that replaces three scripts:
  j.createJiraIfEmptyCellAtColumnB.py                 -> sync  (create part)
  j.updateJiraTicketIfDiffBetweenJiraKeyExcelData.py  -> sync  (update part)
  j.updateExcelBasedOnJiraData.py                     -> pull

Commands
  sync          Excel -> Jira.  Row without a key (but with data) -> create the issue and
                write the new key back.  Row with a key -> update only the fields that differ.
  pull          Jira -> Excel.  Refresh the sheet cells from Jira.
  clone         Copy an existing ROSTER issue for a new on-call window (new start/end date).
  update-field  Set one or more fields of one issue (--field NAME --value VALUE, repeatable).
  list-fields   Print every field/column this tool knows about (no workbook needed).
  check-sheet   Check the header row of a sheet against the known fields.

Sheet layout (same as before): row 2 = headers, data starts at row 3, key in "Work item key".
Columns are found by header TEXT, not by position, so you can add/reorder columns.

Input / output sheets
  -ips / --input-sheet   sheet that is read.
  -ops / --output-sheet  sheet that is written.  MANDATORY whenever the workbook is changed.
                         Same name as -ips = update in place.  Different name = the input sheet
                         is copied to a new sheet and only the copy is changed.  If that sheet
                         already exists the run fails unless --force is given.

Known columns (edit COLUMN SPEC below to change the behaviour):
  Work type                       create-only (Jira issue type)
  Work item key                   identity, written back on create / clone
  Squad Name                      editable, required to create
  Roster Status                   read-only; not sent on create.  clone / update-field try to
                                  move the issue to the wanted status (failure is only logged)
  Summary                         editable, required to create
  On Call Start / End Date        editable, dates (YYYY-MM-DD), start must not be after end
  <role> Name / <role> Phone      editable.  Roles: US Engr, India Engr, Secondary Engr,
                                  US Escalation, India Escalation, Escalation Level 2, 3
  FI Swimlane Slack Channel Link  editable.  {"text":"","hyperlink":""} means "not set"
  Assignee                        editable.  "Unassigned" means "not set"
  (user columns: Name columns and Assignee accept a display name, an e-mail or a Cloud accountId;
   if a display name matches several Jira accounts the error lists them - use the e-mail/accountId)
  Reporter, Created date, Updated date   read-only (refreshed by pull / clone)

Optional --comment TEXT (sync, clone, update-field) adds a Jira comment to each issue that was
created/changed. A failed comment is logged as an error and makes the exit code 1.

Connection: JIRA_SERVER_NAME, JIRA_ACC_TOKEN (+ JIRA_USER_EMAIL for Jira Cloud); see jira_api.py.
Exit codes: 0 ok | 1 some rows/operations failed | 2 usage or validation error.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import difflib
import json
import logging
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import openpyxl  # noqa: E402
from openpyxl.utils import get_column_letter  # noqa: E402

import jira_api as api  # noqa: E402

log = logging.getLogger("roster")

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------
DEFAULT_PROJECT = "ROSTER"
DEFAULT_WORK_TYPE = "On-Call Rotation"
ISSUE_API = "rest/api/2"        # v2 accepts plain strings for text fields on Cloud and Server
HEADER_ROW = 2
FIRST_DATA_ROW = 3
STATUS_PREFIX = "\u2b24  "      # the "dot" in front of the status text in the sheet
BATCH_SIZE = 50
HTTP_TIMEOUT = 30

KEY, EDIT, CREATE_ONLY, READONLY = "key", "edit", "create-only", "read-only"


# --------------------------------------------------------------------------------------
# COLUMN SPEC - the one place that describes the known columns.
#   header         exact header text in row 2 (matched case/space-insensitively)
#   role           KEY | EDIT | CREATE_ONLY | READONLY
#   kind           "" = decide from the Jira field schema; or text|phone|slack|date|datetime|
#                  user|option|array|number|issuetype|status
#   jira           extra Jira field names to try when the header is not a Jira field name
#   required_create  must be non-empty to create an issue
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Spec:
    header: str
    role: str
    kind: str = ""
    jira: Tuple[str, ...] = ()
    required_create: bool = False
    note: str = ""


def _build_specs() -> List[Spec]:
    specs = [
        Spec("Work type", CREATE_ONLY, "issuetype", ("Issue Type",), note="set on create only"),
        Spec("Work item key", KEY, note="identity of the row"),
        Spec("Squad Name", EDIT, required_create=True),
        Spec("Roster Status", READONLY, "status", ("Roster Status", "Status"),
             note="not sent on create; clone/update-field try a transition"),
        Spec("Summary", EDIT, required_create=True),
        Spec("On Call Start Date", EDIT, "date"),
        Spec("On Call End Date", EDIT, "date"),
    ]
    for role in ("US Engr", "India Engr", "Secondary Engr", "US Escalation",
                 "India Escalation", "Escalation Level 2", "Escalation Level 3"):
        specs.append(Spec(f"{role} Name", EDIT))
        specs.append(Spec(f"{role} Phone", EDIT, "phone"))
    specs += [
        Spec("FI Swimlane Slack Channel Link", EDIT, "slack",
             note='{"text":"","hyperlink":""} = not set'),
        Spec("Assignee", EDIT, "user", note='"Unassigned" = not set'),
        Spec("Reporter", READONLY, "user"),
        Spec("Created date", READONLY, "datetime", ("Created",)),
        Spec("Updated date", READONLY, "datetime", ("Updated",)),
    ]
    return specs


SPECS: List[Spec] = _build_specs()


def norm_header(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().casefold()


SPEC_BY_HEADER: Dict[str, Spec] = {norm_header(s.header): s for s in SPECS}
START_HDR, END_HDR = "On Call Start Date", "On Call End Date"
CASEFOLD_KINDS = {"user", "status", "option"}


class UsageError(Exception):
    """Bad arguments / bad sheet / bad input value (exit code 2)."""


class JiraError(Exception):
    """Jira call failed (exit code 1)."""


# --------------------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------------------
def setup_logging(verbose: bool, log_file: Optional[str]) -> None:
    logging.addLevelName(logging.WARNING, "WARN")
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    sh = logging.StreamHandler(sys.stderr)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        log.addHandler(fh)


def short(text: Any, n: int = 400) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[: n - 3] + "..."


def jdump(obj: Any) -> str:
    return short(json.dumps(obj, ensure_ascii=False, default=str), 600)


# --------------------------------------------------------------------------------------
# Value normalisation.  Excel and Jira values are both reduced to a comparable string
# ("" = not set).  Invalid Excel input raises ValueError with a readable message.
# --------------------------------------------------------------------------------------
def excel_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, dt.date):
        return v.isoformat()
    return re.sub(r"\s*[\r\n]+\s*", " ", str(v)).strip()


def excel_date(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v).strip()
    if not s:
        return ""
    s = re.sub(r"[ T]00:00:00(\.0+)?$", "", s)
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ValueError(f"invalid date {v!r} (expected YYYY-MM-DD)")


def strip_glyph(s: str) -> str:
    """'<dot>  Active' -> 'Active'."""
    return re.sub(r"^[^\w]+", "", s).strip()


def is_slack_empty(s: str) -> bool:
    s = s.strip()
    if s in ("", "{}"):
        return True
    try:
        d = json.loads(s)
    except ValueError:
        return False
    return isinstance(d, dict) and all(not str(x).strip() for x in d.values())


def adf_text(node: Any) -> str:
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node.get("text", ""))
        return " ".join(t for t in (adf_text(c) for c in node.get("content", [])) if t)
    return ""


def jira_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else repr(v)
    if isinstance(v, str):
        return re.sub(r"\s*[\r\n]+\s*", " ", v).strip()
    if isinstance(v, list):
        return ", ".join(x for x in (jira_text(i) for i in v) if x)
    if isinstance(v, dict):
        if v.get("type") == "doc":
            return adf_text(v)
        for k in ("displayName", "name", "value", "key", "text"):
            if v.get(k) not in (None, ""):
                return jira_text(v[k])
        return ""
    return str(v)


@dataclass
class FieldInfo:
    id: str
    name: str
    schema_type: str
    items: str
    custom: bool


@dataclass(eq=False)
class Col:
    idx: int
    header: str
    spec: Optional[Spec]
    finfo: Optional[FieldInfo] = None

    @property
    def letter(self) -> str:
        return get_column_letter(self.idx) if self.idx else "-"

    @property
    def role(self) -> Optional[str]:
        return self.spec.role if self.spec else None

    @property
    def kind(self) -> str:
        if self.spec and self.spec.kind:
            return self.spec.kind
        t = self.finfo.schema_type if self.finfo else "string"
        return {"array": "array", "date": "date", "datetime": "datetime", "user": "user",
                "option": "option", "number": "number", "issuetype": "issuetype",
                "status": "status"}.get(t, "text")


def norm_excel(col: Col, raw: Any) -> str:
    k = col.kind
    if raw is None:
        return ""
    if k == "date":
        return excel_date(raw)
    s = excel_text(raw)
    if s == "":
        return ""
    if k == "datetime":
        return s[:19]
    if k == "slack":
        return "" if is_slack_empty(s) else s
    if k == "user":
        return "" if s.casefold() == "unassigned" else re.sub(r"\s+", " ", s)
    if k == "status":
        return strip_glyph(s)
    if k == "number":
        try:
            f = float(s)
        except ValueError:
            raise ValueError(f"invalid number {s!r}")
        return str(int(f)) if f.is_integer() else repr(f)
    if k == "array":
        return ", ".join(p.strip() for p in s.split(",") if p.strip())
    return s


def norm_jira(col: Col, v: Any) -> str:
    k = col.kind
    if v is None:
        return ""
    if k == "date":
        return jira_text(v)[:10]
    if k == "datetime":
        return jira_text(v)[:19].replace("T", " ")
    if k == "slack":
        if isinstance(v, dict):
            if all(not jira_text(x) for x in v.values()):
                return ""
            return json.dumps(v, separators=(",", ":"), ensure_ascii=False)
        s = jira_text(v)
        return "" if is_slack_empty(s) else s
    s = jira_text(v)
    if k == "status":
        return strip_glyph(s)
    if k == "user" and s.casefold() == "unassigned":
        return ""
    return s


def same(col: Col, a: str, b: str) -> bool:
    if col.kind in CASEFOLD_KINDS:
        return a.casefold() == b.casefold()
    return a == b


def to_cell(col: Col, val: str, existing: Any = None) -> Any:
    """Normalised string -> value to store in an Excel cell."""
    if val == "":
        return None
    k = col.kind
    if k == "date":
        return dt.datetime.strptime(val, "%Y-%m-%d")
    if k == "datetime":
        return dt.datetime.strptime(val[:19], "%Y-%m-%d %H:%M:%S")
    if k == "status":
        m = re.match(r"^[^\w]+", str(existing)) if existing else None
        return (m.group(0) if m else STATUS_PREFIX) + val
    if k == "number":
        f = float(val)
        return int(f) if f.is_integer() else f
    return val


def looks_like_placeholder(phone: str) -> bool:
    return bool(phone) and (re.fullmatch(r"[xX*#_\s-]+", phone) is not None or phone.endswith("-"))


# --------------------------------------------------------------------------------------
# Jira helpers
# --------------------------------------------------------------------------------------
def http_err(resp: Any) -> str:
    try:
        d = resp.json()
        parts = list(d.get("errorMessages") or [])
        parts += [f"{k}: {v}" for k, v in (d.get("errors") or {}).items()]
        if parts:
            return short("; ".join(parts))
    except Exception:
        pass
    return f"HTTP {resp.status_code} {short(resp.text)}"


class Catalog:
    """Jira field catalogue: display name -> id / schema."""

    def __init__(self, fields: List[Dict[str, Any]]):
        self.by_name: Dict[str, List[FieldInfo]] = {}
        for f in fields:
            sch = f.get("schema") or {}
            info = FieldInfo(f.get("id", ""), f.get("name", ""), sch.get("type", ""),
                             sch.get("items", ""), bool(f.get("custom")))
            self.by_name.setdefault(norm_header(info.name), []).append(info)

    @classmethod
    def load(cls) -> "Catalog":
        r = api.get(f"{ISSUE_API}/field", timeout=HTTP_TIMEOUT)
        if not r.ok:
            raise JiraError(f"GET {ISSUE_API}/field failed: {http_err(r)}")
        data = r.json()
        log.info("Loaded %d Jira field definitions", len(data))
        return cls(data)

    def find(self, spec: Spec) -> Optional[FieldInfo]:
        for name in (spec.header,) + tuple(spec.jira):
            hits = self.by_name.get(norm_header(name))
            if hits:
                hits = sorted(hits, key=lambda h: (h.custom, h.id))
                if len(hits) > 1:
                    log.warning("Several Jira fields are named '%s' (%s); using %s", name,
                                ", ".join(h.id for h in hits), hits[0].id)
                return hits[0]
        return None


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ACCOUNT_ID_RE = re.compile(r"^(?:[0-9a-f]{24}|\d+:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)


def _pname(text: Any) -> str:
    return re.sub(r"[\s._-]+", " ", str(text).strip().casefold())


def describe_user(u: Dict[str, Any]) -> str:
    return (f"accountId={u.get('accountId') or u.get('name') or u.get('key')} "
            f"email={u.get('emailAddress') or 'hidden'} type={u.get('accountType', '?')}")


class UserResolver:
    """Cell text -> Jira user.  The text may be a display name, an e-mail address, or (Cloud) an accountId.
    A display name that matches several accounts is an error that lists them; use the e-mail or
    accountId of the right person in the cell to choose."""

    def __init__(self) -> None:
        self.cache: Dict[str, Dict[str, Any]] = {}

    def find(self, text: str) -> Dict[str, Any]:
        t = text.strip()
        key = t.casefold()
        if key in self.cache:
            return self.cache[key]
        if api.load_config().is_cloud and ACCOUNT_ID_RE.match(t):
            user: Dict[str, Any] = {"accountId": t, "displayName": t}
        else:
            try:
                found = api.user_search(t, max_results=50)
            except Exception as exc:
                raise ValueError(f"user lookup for {t!r} failed: {short(exc)}")
            uniq: Dict[str, Dict[str, Any]] = {}
            for u in found:                                   # the same account can be returned twice
                uid = u.get("accountId") or u.get("key") or u.get("name")
                if uid and uid not in uniq:
                    uniq[uid] = u
            active = [u for u in uniq.values()
                      if u.get("active", True) and u.get("accountType", "atlassian") == "atlassian"]
            if EMAIL_RE.match(t):
                what = "e-mail"
                hit = [u for u in active if str(u.get("emailAddress") or "").casefold() == key]
                if not hit and active and not any(u.get("emailAddress") for u in active):
                    hit = active     # e-mail hidden by privacy settings; the search itself matched on it
            else:
                what = "display name"
                hit = [u for u in active if _pname(u.get("displayName", "")) == _pname(t)]
            if not hit:
                extra = (" (Jira Cloud may hide e-mail addresses; try the display name or the accountId)"
                         if what == "e-mail" else "")
                raise ValueError(f"no active Jira user with {what} {t!r}{extra}")
            if len(hit) > 1:
                raise ValueError(f"{len(hit)} Jira users match {what} {t!r} ["
                                 + "; ".join(describe_user(u) for u in hit)
                                 + "] - put that person's e-mail or accountId in the cell to choose")
            user = hit[0]
        self.cache[key] = user
        return user

    def payload(self, text: str) -> Dict[str, str]:
        u = self.find(text)
        if api.load_config().is_cloud and u.get("accountId"):
            return {"accountId": u["accountId"]}
        return {"name": u.get("name") or u.get("key") or ""}


def values_same(col: Col, new: str, raw: Any, cur: str, users: "UserResolver") -> bool:
    """Like same(), but a user cell holding an e-mail / accountId is compared by identity,
    not by display name (so it is not seen as a change on every run)."""
    if col.kind == "user" and new and (EMAIL_RE.match(new) or ACCOUNT_ID_RE.match(new)):
        if not isinstance(raw, dict):
            return False
        if EMAIL_RE.match(new) and raw.get("emailAddress"):
            return str(raw["emailAddress"]).casefold() == new.casefold()
        try:
            u = users.find(new)
        except ValueError:
            return False                    # the payload step reports the real error
        if u.get("accountId") and raw.get("accountId"):
            return u["accountId"] == raw["accountId"]
        return bool(u.get("name")) and u.get("name") == raw.get("name")
    return same(col, new, cur)


def payload_value(col: Col, val: str, users: UserResolver) -> Any:
    """Normalised string -> Jira REST value.  None clears the field."""
    if val == "":
        return None
    k = col.kind
    if k == "user":
        return users.payload(val)
    if k == "option":
        return {"value": val}
    if k == "issuetype":
        return {"name": val}
    if k == "number":
        f = float(val)
        return int(f) if f.is_integer() else f
    if k == "array":
        items = [x.strip() for x in val.split(",") if x.strip()]
        return [{"value": x} for x in items] if (col.finfo and col.finfo.items == "option") else items
    return val


def fetch_issues(keys: List[str], field_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fetch issues by key, 50 per search call.  A batch that fails (e.g. one bad key) is
    retried key by key so one typo does not hide the other rows."""
    ids = sorted(set(field_ids) | {"status", "summary"})
    out: Dict[str, Dict[str, Any]] = {}

    def run(batch: List[str], ctx: str) -> List[Dict[str, Any]]:
        return api.search_all_or_fail("key in (%s)" % ",".join(batch), page_size=100, fields=ids,
                                      expand="", context=ctx, on_empty="return")

    for i in range(0, len(keys), BATCH_SIZE):
        batch = keys[i:i + BATCH_SIZE]
        try:
            found = run(batch, f"ROSTER key batch {i // BATCH_SIZE + 1}")
        except RuntimeError as exc:
            log.warning("Batch search failed (%s); retrying key by key", short(exc, 200))
            found = []
            for k in batch:
                try:
                    found += run([k], f"ROSTER key {k}")
                except RuntimeError as exc2:
                    log.error("%s: cannot be read (does not exist or no permission): %s", k, short(exc2, 200))
        for issue in found:
            out[issue["key"].upper()] = issue
    return out


def jira_put(key: str, fields: Dict[str, Any]) -> Tuple[bool, str]:
    r = api.put(f"{ISSUE_API}/issue/{key}", json={"fields": fields}, timeout=HTTP_TIMEOUT)
    return (r.status_code in (200, 204)), ("" if r.status_code in (200, 204) else http_err(r))


def jira_create(fields: Dict[str, Any]) -> Tuple[Optional[str], str]:
    r = api.post(f"{ISSUE_API}/issue", json={"fields": fields}, timeout=HTTP_TIMEOUT)
    if r.status_code in (200, 201):
        return r.json()["key"], ""
    return None, http_err(r)


def set_status(key: str, target: str, col: Col) -> bool:
    """Best effort: move the issue to `target`.  Never raises; failures are only logged."""
    if not target:
        return False
    try:
        ft = col.finfo
        if ft is None or ft.schema_type == "status":
            r = api.get(f"{ISSUE_API}/issue/{key}/transitions", timeout=HTTP_TIMEOUT)
            if not r.ok:
                log.warning("%s: cannot read transitions to set status '%s': %s", key, target, http_err(r))
                return False
            ts = r.json().get("transitions", [])
            want = target.casefold()
            hit = [t for t in ts if str((t.get("to") or {}).get("name", "")).casefold() == want
                   or str(t.get("name", "")).casefold() == want]
            if not hit:
                log.warning("%s: no transition to status '%s' (available: %s) - status left as is",
                            key, target, ", ".join(sorted({(t.get("to") or {}).get("name", "?") for t in ts})) or "none")
                return False
            r = api.post(f"{ISSUE_API}/issue/{key}/transitions",
                         json={"transition": {"id": hit[0]["id"]}}, timeout=HTTP_TIMEOUT)
            if r.status_code in (200, 204):
                log.info("%s: status moved to '%s'", key, target)
                return True
            log.warning("%s: transition to '%s' failed: %s", key, target, http_err(r))
            return False
        val: Any = {"value": target} if ft.schema_type == "option" else target
        ok, err = jira_put(key, {ft.id: val})
        if ok:
            log.info("%s: %s set to '%s'", key, ft.name, target)
        else:
            log.warning("%s: could not set %s to '%s': %s", key, ft.name, target, err)
        return ok
    except Exception as exc:  # status is best effort by design
        log.warning("%s: status update to '%s' failed: %s", key, target, short(exc))
        return False


MAX_COMMENT_LEN = 32767     # Jira's comment size limit


def post_comment(args: argparse.Namespace, key: str, st: Optional[Counter] = None) -> bool:
    """Add --comment to the issue (only called for issues that were created/changed).
    Returns False only if Jira rejected it; nothing to do (no --comment / dry run) returns True."""
    text = getattr(args, "comment", None)
    if text is None:
        return True
    if args.dry_run:
        log.info("DRY-RUN %s: would add comment (%d chars)", key, len(text))
        return True
    r = api.post(f"{ISSUE_API}/issue/{key}/comment", json={"body": text}, timeout=HTTP_TIMEOUT)
    if r.status_code in (200, 201):
        log.info("%s: comment added (%d chars)", key, len(text))
        if st is not None:
            st["commented"] += 1
        return True
    log.error("%s: comment NOT added: %s", key, http_err(r))
    if st is not None:
        st["failed"] += 1
    return False


# --------------------------------------------------------------------------------------
# Workbook helpers
# --------------------------------------------------------------------------------------
class Table:
    """Header-driven view of one worksheet."""

    def __init__(self, ws: Any):
        self.ws = ws
        self.cols: List[Col] = []
        self.unknown: List[Col] = []
        seen: Dict[str, str] = {}
        for c in range(1, ws.max_column + 1):
            h = ws.cell(HEADER_ROW, c).value
            if h is None or str(h).strip() == "":
                continue
            h = str(h).strip()
            n = norm_header(h)
            if n in seen:
                raise UsageError(f"Duplicate header '{h}' in row {HEADER_ROW} of sheet "
                                 f"'{ws.title}' (columns {seen[n]} and {get_column_letter(c)})")
            seen[n] = get_column_letter(c)
            col = Col(c, h, SPEC_BY_HEADER.get(n))
            self.cols.append(col)
            if col.spec is None:
                self.unknown.append(col)
        self.by_spec: Dict[str, Col] = {c.spec.header: c for c in self.cols if c.spec}

    @property
    def key_col(self) -> Optional[Col]:
        return self.by_spec.get("Work item key")

    def bind(self, catalog: Catalog) -> None:
        for c in self.cols:
            if c.spec and c.spec.role != KEY:
                c.finfo = catalog.find(c.spec)

    def raw(self, row: int, col: Col) -> Any:
        return self.ws.cell(row, col.idx).value

    def data_rows(self) -> List[int]:
        rows = []
        for rn in range(FIRST_DATA_ROW, self.ws.max_row + 1):
            if any(excel_text(self.ws.cell(rn, c.idx).value) != "" for c in self.cols):
                rows.append(rn)
        return rows

    def last_data_row(self) -> int:
        rows = self.data_rows()
        return rows[-1] if rows else FIRST_DATA_ROW - 1

    def find_row(self, key: str) -> Optional[int]:
        kc = self.key_col
        if kc is None:
            return None
        for rn in self.data_rows():
            if excel_text(self.raw(rn, kc)).upper() == key.upper():
                return rn
        return None

    def set(self, row: int, col: Col, value: Any) -> None:
        cell = self.ws.cell(row, col.idx)
        cell.value = value
        if isinstance(value, dt.datetime) and cell.number_format == "General":
            midnight = value.hour == value.minute == value.second == 0
            cell.number_format = "yyyy-mm-dd" if midnight else "yyyy-mm-dd hh:mm:ss"

    def report_unknown(self, strict: bool) -> None:
        for c in self.unknown:
            msg = f"Column {c.letter} '{c.header}' is not a known field - ignored"
            if strict:
                raise UsageError(msg + " (--strict)")
            log.warning(msg)

    def warn_unbound(self, strict: bool) -> None:
        for c in self.cols:
            if c.spec and c.spec.role != KEY and c.finfo is None:
                msg = f"Column {c.letter} '{c.header}' has no matching Jira field - ignored"
                if strict:
                    raise UsageError(msg + " (--strict)")
                log.warning(msg)

    def require(self, headers: List[str]) -> None:
        missing = [h for h in headers if h not in self.by_spec]
        if missing:
            raise UsageError(f"Sheet '{self.ws.title}' is missing required header(s) in row "
                             f"{HEADER_ROW}: {', '.join(missing)}")


class Output:
    """The sheet that gets written.  Created lazily so that nothing is touched unless needed."""

    def __init__(self, wb: Any, path: str, ips: str, ops: Optional[str], force: bool, dry_run: bool):
        self.wb, self.path, self.ips, self.ops = wb, path, ips, ops
        self.force, self.dry_run = force, dry_run
        self.dirty = False
        self.catalog: Optional[Catalog] = None
        self._tbl: Optional[Table] = None

    @property
    def inplace(self) -> bool:
        return self.ops == self.ips

    def precheck(self) -> None:
        if not self.ops:
            raise UsageError("-ops/--output-sheet is required because this run changes the workbook")
        if not self.inplace and self.ops in self.wb.sheetnames:
            if not self.force:
                raise UsageError(f"Output sheet '{self.ops}' already exists in {self.path}; use another "
                                 f"-ops name, or pass --force to overwrite it")
            log.warning("Output sheet '%s' exists and will be overwritten (--force)", self.ops)

    def table(self) -> Table:
        if self._tbl is None:
            self.precheck()
            if self.inplace:
                ws = self.wb[self.ips]
            else:
                if self.ops in self.wb.sheetnames:
                    del self.wb[self.ops]
                ws = self.wb.copy_worksheet(self.wb[self.ips])
                ws.title = self.ops
                self.dirty = True
                log.info("Output sheet '%s' created as a copy of '%s'", self.ops, self.ips)
            self._tbl = Table(ws)
            if self.catalog:
                self._tbl.bind(self.catalog)
        return self._tbl

    def touch(self) -> None:
        self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            log.info("Workbook: no changes to save")
            return
        if self.dry_run:
            log.info("DRY-RUN: workbook not saved")
            return
        lock = os.path.join(os.path.dirname(os.path.abspath(self.path)), "~$" + os.path.basename(self.path))
        if os.path.exists(lock):
            log.warning("%s looks open in Excel (lock file present); close it, or Excel may overwrite "
                        "these changes", self.path)
        tmp = f"{self.path}.tmp-{os.getpid()}"
        try:
            self.wb.save(tmp)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        log.info("Workbook saved: %s (sheet '%s')", self.path, self.ops)


def open_workbook(args: argparse.Namespace, report_unknown: bool = True) -> Tuple[Any, Table]:
    if not os.path.isfile(args.file):
        raise UsageError(f"File '{args.file}' does not exist")
    if not args.file.lower().endswith(".xlsx"):
        raise UsageError("Only .xlsx workbooks are supported")
    try:
        wb = openpyxl.load_workbook(args.file)
    except Exception as exc:
        raise UsageError(f"Cannot open '{args.file}': {short(exc)}")
    if args.input_sheet not in wb.sheetnames:
        raise UsageError(f"Input sheet '{args.input_sheet}' not found; available: {', '.join(wb.sheetnames)}")
    tbl = Table(wb[args.input_sheet])
    if report_unknown:
        tbl.report_unknown(getattr(args, "strict", False))
    return wb, tbl


def key_regex(project: str) -> "re.Pattern[str]":
    return re.compile(rf"^{re.escape(project.upper())}-\d+$")


def parse_iso_date(text: str, what: str) -> str:
    try:
        return excel_date(text)
    except ValueError:
        raise UsageError(f"{what}: invalid date {text!r} (expected YYYY-MM-DD)")


def row_values(tbl: Table, rn: int, cols: List[Col]) -> Tuple[Dict[Col, str], List[str]]:
    vals: Dict[Col, str] = {}
    errs: List[str] = []
    for c in cols:
        try:
            vals[c] = norm_excel(c, tbl.raw(rn, c))
        except ValueError as exc:
            errs.append(f"{c.header} ({c.letter}{rn}): {exc}")
    return vals, errs


def check_values(vals: Dict[Col, str], label: str) -> List[str]:
    """Cross-field checks.  Returns errors; logs warnings."""
    errs: List[str] = []
    byh = {c.spec.header: v for c, v in vals.items() if c.spec}
    s, e = byh.get(START_HDR, ""), byh.get(END_HDR, "")
    if s and e and s > e:
        errs.append(f"{START_HDR} {s} is after {END_HDR} {e}")
    elif bool(s) != bool(e) and (START_HDR in byh and END_HDR in byh):
        log.warning("%s: only one of '%s' / '%s' is set", label, START_HDR, END_HDR)
    for c, v in vals.items():
        if c.kind == "phone" and looks_like_placeholder(v):
            log.warning("%s: %s has a placeholder value %r", label, c.header, v)
    return errs


# --------------------------------------------------------------------------------------
# Command: sync
# --------------------------------------------------------------------------------------
def cmd_sync(args: argparse.Namespace) -> int:
    wb, tbl = open_workbook(args)
    tbl.require(["Work item key", "Summary", "Squad Name"])
    kc = tbl.key_col
    key_re = key_regex(args.project)
    editable = [c for c in tbl.cols if c.role == EDIT]
    out = Output(wb, args.file, args.input_sheet, args.output_sheet, args.force, args.dry_run)
    st: Counter = Counter()

    plan: List[Tuple[str, int, str]] = []
    seen: Dict[str, int] = {}
    for rn in tbl.data_rows():
        key = excel_text(tbl.raw(rn, kc)).upper()
        if key:
            if not key_re.match(key):
                log.error("Row %d: invalid key %r (expected %s-<number>)", rn, key, args.project.upper())
                st["failed"] += 1
            elif key in seen:
                log.warning("Row %d: %s already seen in row %d - skipped", rn, key, seen[key])
                st["skipped"] += 1
            else:
                seen[key] = rn
                plan.append(("update", rn, key))
            continue
        vals, errs = row_values(tbl, rn, editable)
        if errs or any(v for v in vals.values()):
            plan.append(("create", rn, ""))
        else:
            st["blank-rows"] += 1

    n_create = sum(1 for p in plan if p[0] == "create")
    if n_create:
        log.info("%d row(s) without key will be created; the workbook will be updated", n_create)
        out.precheck()          # -ops mandatory as soon as a create is detected
    elif args.output_sheet:
        log.info("No row needs a new key, so the sheet is not changed; -ops is not used")
    if not plan:
        log.info("Nothing to do")
        return 1 if st["failed"] else 0

    api.log_connection(api.load_config_or_exit())
    catalog = Catalog.load()
    tbl.bind(catalog)
    out.catalog = catalog
    tbl.warn_unbound(args.strict)
    live = [c for c in editable if c.finfo]
    fids = [c.finfo.id for c in tbl.cols if c.finfo]
    upd_keys = [k for m, _, k in plan if m == "update"]
    issues = fetch_issues(upd_keys, fids) if upd_keys else {}
    users = UserResolver()
    worktype_col = tbl.by_spec.get("Work type")
    created: List[Tuple[int, str]] = []

    try:
        for mode, rn, key in plan:
            label = f"Row {rn}" + (f" {key}" if key else "")
            vals, errs = row_values(tbl, rn, live)
            errs += check_values(vals, label)
            if mode == "update":
                issue = issues.get(key)
                if not issue:
                    log.error("%s: not found in Jira (or no permission)", label)
                    st["failed"] += 1
                    continue
                fields: Dict[str, Any] = {}
                clears: List[str] = []
                for c, new in vals.items():
                    cur = norm_jira(c, issue["fields"].get(c.finfo.id))
                    if values_same(c, new, issue["fields"].get(c.finfo.id), cur, users):
                        continue
                    if new == "":
                        clears.append(c.header)
                        if not args.clear_blanks:
                            continue
                    try:
                        fields[c.finfo.id] = payload_value(c, new, users)
                    except ValueError as exc:
                        errs.append(f"{c.header}: {exc}")
                        continue
                    log.info("%s: '%s' '%s' -> '%s'", label, c.header, cur, new or "<clear>")
                if worktype_col and worktype_col.finfo:
                    wt, _ = row_values(tbl, rn, [worktype_col])
                    cur = norm_jira(worktype_col, issue["fields"].get(worktype_col.finfo.id))
                    if wt.get(worktype_col) and not same(worktype_col, wt[worktype_col], cur):
                        log.warning("%s: Work type differs ('%s' vs Jira '%s') - it can only be set on create",
                                    label, wt[worktype_col], cur)
                if clears and not args.clear_blanks:
                    log.warning("%s: blank cell(s) would clear Jira value(s) of: %s - use --clear-blanks to apply",
                                label, ", ".join(clears))
                    st["clears-ignored"] += len(clears)
                if errs:
                    log.error("%s: not updated - %s", label, "; ".join(errs))
                    st["failed"] += 1
                    continue
                if not fields:
                    log.info("%s: no differences", label)
                    st["unchanged"] += 1
                    continue
                if args.dry_run:
                    log.info("DRY-RUN %s: would PUT %s", label, jdump(fields))
                    st["would-update"] += 1
                    post_comment(args, key)
                    continue
                ok, err = jira_put(key, fields)
                if ok:
                    log.info("%s: updated %d field(s)", label, len(fields))
                    st["updated"] += 1
                    post_comment(args, key, st)
                else:
                    log.error("%s: update failed: %s", label, err)
                    st["failed"] += 1
            else:
                missing = [c.header for c in live if c.spec.required_create and not vals.get(c)]
                if missing:
                    errs.append("required value(s) missing: " + ", ".join(missing))
                wt = ""
                if worktype_col:
                    wvals, werrs = row_values(tbl, rn, [worktype_col])
                    wt = wvals.get(worktype_col, "")
                    errs += werrs
                fields = {"project": {"key": args.project.upper()},
                          "issuetype": {"name": wt or DEFAULT_WORK_TYPE}}
                for c, v in vals.items():
                    if v == "":
                        continue
                    try:
                        fields[c.finfo.id] = payload_value(c, v, users)
                    except ValueError as exc:
                        errs.append(f"{c.header}: {exc}")
                if errs:
                    log.error("%s: not created - %s", label, "; ".join(errs))
                    st["failed"] += 1
                    continue
                if args.dry_run:
                    log.info("DRY-RUN %s: would create %s", label, jdump(fields))
                    st["would-create"] += 1
                    post_comment(args, label)
                    continue
                newkey, err = jira_create(fields)
                if not newkey:
                    log.error("%s: create failed: %s", label, err)
                    st["failed"] += 1
                    continue
                log.info("%s: created %s", label, newkey)
                st["created"] += 1
                post_comment(args, newkey, st)
                otbl = out.table()
                otbl.set(rn, otbl.key_col, newkey)
                out.touch()
                created.append((rn, newkey))

        if created:
            log.info("Refreshing read-only columns of %d new issue(s)", len(created))
            new_issues = fetch_issues([k for _, k in created], fids)
            otbl = out.table()
            for rn, nk in created:
                issue = new_issues.get(nk)
                if not issue:
                    continue
                for c in otbl.cols:
                    if c.spec and c.spec.role == READONLY and c.finfo:
                        val = norm_jira(c, issue["fields"].get(c.finfo.id))
                        otbl.set(rn, c, to_cell(c, val, otbl.raw(rn, c)))
    finally:
        out.save()

    log.info("Summary: %s", ", ".join(f"{k}={v}" for k, v in sorted(st.items())) or "nothing done")
    return 1 if st["failed"] else 0


# --------------------------------------------------------------------------------------
# Command: pull
# --------------------------------------------------------------------------------------
def cmd_pull(args: argparse.Namespace) -> int:
    wb, tbl = open_workbook(args)
    tbl.require(["Work item key"])
    kc = tbl.key_col
    key_re = key_regex(args.project)
    out = Output(wb, args.file, args.input_sheet, args.output_sheet, args.force, args.dry_run)
    out.precheck()
    st: Counter = Counter()
    rows: List[Tuple[int, str]] = []
    for rn in tbl.data_rows():
        key = excel_text(tbl.raw(rn, kc)).upper()
        if not key:
            st["no-key"] += 1
        elif not key_re.match(key):
            log.error("Row %d: invalid key %r", rn, key)
            st["failed"] += 1
        else:
            rows.append((rn, key))
    api.log_connection(api.load_config_or_exit())
    catalog = Catalog.load()
    tbl.bind(catalog)
    out.catalog = catalog
    tbl.warn_unbound(args.strict)
    cols = [c for c in tbl.cols if c.finfo]
    issues = fetch_issues([k for _, k in rows], [c.finfo.id for c in cols]) if rows else {}
    users = UserResolver()
    try:
        otbl = out.table()
        for rn, key in rows:
            issue = issues.get(key)
            if not issue:
                log.error("Row %d %s: not found in Jira (or no permission)", rn, key)
                st["failed"] += 1
                continue
            changed = 0
            for c in cols:
                jv = norm_jira(c, issue["fields"].get(c.finfo.id))
                try:
                    xv = norm_excel(c, tbl.raw(rn, c))
                except ValueError:
                    xv = None  # invalid text in the sheet: Jira wins
                if xv is not None and values_same(c, xv, issue["fields"].get(c.finfo.id), jv, users):
                    continue
                oc = next(x for x in otbl.cols if x.header == c.header)
                log.info("Row %d %s: '%s' '%s' -> '%s'", rn, key, c.header, xv, jv)
                if not args.dry_run:
                    otbl.set(rn, oc, to_cell(c, jv, otbl.raw(rn, oc)))
                    out.touch()
                changed += 1
            st["changed-rows" if changed else "unchanged"] += 1
            st["changed-cells"] += changed
    finally:
        out.save()
    log.info("Summary: %s", ", ".join(f"{k}={v}" for k, v in sorted(st.items())) or "nothing done")
    return 1 if st["failed"] else 0


# --------------------------------------------------------------------------------------
# Command: clone
# --------------------------------------------------------------------------------------
def overlap_warnings(tbl: Table, squad: str, start: str, end: str, skip_key: str) -> None:
    sq, sd, ed, kc = tbl.by_spec.get("Squad Name"), tbl.by_spec.get(START_HDR), tbl.by_spec.get(END_HDR), tbl.key_col
    if not (sq and sd and ed and squad):
        return
    for rn in tbl.data_rows():
        if excel_text(tbl.raw(rn, sq)).casefold() != squad.casefold():
            continue
        try:
            s2, e2 = excel_date(tbl.raw(rn, sd)), excel_date(tbl.raw(rn, ed))
        except ValueError:
            continue
        if s2 and e2 and s2 <= end and start <= e2:
            k = excel_text(tbl.raw(rn, kc)) or f"row {rn}"
            log.warning("New window %s..%s overlaps %s of squad '%s' (%s..%s)%s", start, end, k, squad, s2, e2,
                        " [the clone source]" if k.upper() == skip_key else "")


def cmd_clone(args: argparse.Namespace) -> int:
    key = args.key.strip().upper()
    if not key_regex(args.project).match(key):
        raise UsageError(f"Invalid key {args.key!r} (expected {args.project.upper()}-<number>)")
    start = parse_iso_date(args.oc_sdate, "--oc-sdate")
    end = parse_iso_date(args.oc_edate, "--oc-edate")
    if not start or not end:
        raise UsageError("--oc-sdate and --oc-edate must not be empty")
    if start > end:
        raise UsageError(f"--oc-sdate {start} is after --oc-edate {end}")

    wb, tbl = open_workbook(args)
    tbl.require(["Work item key", "Summary", "Squad Name", START_HDR, END_HDR])
    out = Output(wb, args.file, args.input_sheet, args.output_sheet, args.force, args.dry_run)
    out.precheck()

    api.log_connection(api.load_config_or_exit())
    catalog = Catalog.load()
    tbl.bind(catalog)
    out.catalog = catalog
    tbl.warn_unbound(args.strict)
    live = [c for c in tbl.cols if c.finfo]
    issues = fetch_issues([key], [c.finfo.id for c in live])
    src = issues.get(key)
    if not src:
        raise UsageError(f"Source issue {key} not found in Jira (or no permission)")

    src_row = tbl.find_row(key)
    if src_row is None:
        log.warning("%s is not in sheet '%s' - using the Jira values only", key, args.input_sheet)
    wanted = [c for c in live if c.role in (EDIT, CREATE_ONLY)]
    vals: Dict[Col, str] = {}
    for c in wanted:
        jv = norm_jira(c, src["fields"].get(c.finfo.id))
        sv = ""
        if src_row is not None:
            try:
                sv = norm_excel(c, tbl.raw(src_row, c))
            except ValueError as exc:
                log.warning("Sheet value ignored for '%s': %s", c.header, exc)
        if sv and jv and not same(c, sv, jv):
            log.info("'%s': sheet value '%s' used instead of Jira value '%s'", c.header, sv, jv)
        vals[c] = sv or jv
    for c in wanted:
        if c.spec.header == START_HDR:
            vals[c] = start
        elif c.spec.header == END_HDR:
            vals[c] = end
    errs = check_values(vals, f"clone of {key}")
    missing = [c.header for c in wanted if c.spec.required_create and not vals.get(c)]
    if missing:
        errs.append("required value(s) missing: " + ", ".join(missing))
    byh = {c.spec.header: v for c, v in vals.items()}
    overlap_warnings(tbl, byh.get("Squad Name", ""), start, end, key)

    users = UserResolver()
    fields: Dict[str, Any] = {"project": {"key": args.project.upper()}}
    for c, v in vals.items():
        if v == "" and c.role != CREATE_ONLY:
            continue
        if c.role == CREATE_ONLY:
            fields[c.finfo.id if c.finfo else "issuetype"] = {"name": v or DEFAULT_WORK_TYPE}
            continue
        try:
            fields[c.finfo.id] = payload_value(c, v, users)
        except ValueError as exc:
            errs.append(f"{c.header}: {exc}")
    if "issuetype" not in fields:
        fields["issuetype"] = {"name": DEFAULT_WORK_TYPE}
    if errs:
        raise UsageError("Clone not created - " + "; ".join(errs))

    status_col = tbl.by_spec.get("Roster Status")
    src_status = ""
    if status_col and status_col.finfo:
        src_status = norm_jira(status_col, src["fields"].get(status_col.finfo.id))
    if not src_status and status_col and src_row is not None:
        src_status = norm_excel(status_col, tbl.raw(src_row, status_col))

    if args.dry_run:
        log.info("DRY-RUN: would create %s", jdump(fields))
        log.info("DRY-RUN: would then try to set status '%s' and append a row to sheet '%s'",
                 src_status, args.output_sheet)
        post_comment(args, "new issue")
        return 0

    newkey, err = jira_create(fields)
    if not newkey:
        log.error("Clone of %s failed: %s", key, err)
        return 1
    log.info("Created %s as a clone of %s (%s .. %s)", newkey, key, start, end)
    if status_col and src_status:
        set_status(newkey, src_status, status_col)       # best effort, only logged
    comment_ok = post_comment(args, newkey)
    fresh = fetch_issues([newkey], [c.finfo.id for c in live]).get(newkey)

    try:
        otbl = out.table()
        rn = otbl.last_data_row() + 1
        template = src_row if src_row is not None else rn - 1
        if template >= FIRST_DATA_ROW:
            for c in otbl.cols:
                otbl.ws.cell(rn, c.idx)._style = copy.copy(otbl.ws.cell(template, c.idx)._style)
        for oc in otbl.cols:
            if oc.spec is None:
                continue
            ic = tbl.by_spec.get(oc.spec.header)
            if oc.spec.role == KEY:
                otbl.set(rn, oc, newkey)
            elif ic is not None and ic.finfo is not None:
                if oc.spec.role == READONLY:
                    v = norm_jira(ic, fresh["fields"].get(ic.finfo.id)) if fresh else ""
                else:
                    v = vals.get(ic, "")
                otbl.set(rn, oc, to_cell(ic, v, None))
        out.touch()
        log.info("New row %d written to sheet '%s' with key %s", rn, otbl.ws.title, newkey)
    finally:
        out.save()
    if fresh is None:
        log.warning("%s was created but could not be re-read; read-only cells may be empty - run pull", newkey)
    return 0 if comment_ok else 1


# --------------------------------------------------------------------------------------
# Command: update-field
# --------------------------------------------------------------------------------------
def resolve_spec(name: str) -> Spec:
    n = norm_header(name)
    spec = SPEC_BY_HEADER.get(n)
    if spec is None:
        for s in SPECS:
            if n in {norm_header(j) for j in s.jira}:
                spec = s
                break
    if spec is None:
        close = difflib.get_close_matches(name, [s.header for s in SPECS], n=3, cutoff=0.5)
        raise UsageError(f"Unknown field {name!r}." + (f" Did you mean: {', '.join(close)}?" if close else "")
                         + " Run 'list-fields' to see all fields.")
    return spec


def cmd_update_field(args: argparse.Namespace) -> int:
    key = args.key.strip().upper()
    if not key_regex(args.project).match(key):
        raise UsageError(f"Invalid key {args.key!r} (expected {args.project.upper()}-<number>)")
    names, values = args.field or [], args.value or []
    if not names:
        raise UsageError("At least one --field NAME --value VALUE pair is required")
    if len(names) != len(values):
        raise UsageError(f"{len(names)} --field but {len(values)} --value given; they must be paired")

    pairs: List[Tuple[Spec, str]] = []
    for n, v in zip(names, values):
        spec = resolve_spec(n)
        if spec.role in (KEY, CREATE_ONLY) or (spec.role == READONLY and spec.kind != "status"):
            raise UsageError(f"Field '{spec.header}' is {spec.role} and cannot be updated")
        if any(s is spec for s, _ in pairs):
            raise UsageError(f"Field '{spec.header}' given more than once")
        pairs.append((spec, v))

    out = None
    tbl = None
    if args.file:
        wb, tbl = open_workbook(args)
        tbl.require(["Work item key"])
        out = Output(wb, args.file, args.input_sheet, args.output_sheet, args.force, args.dry_run)
        out.precheck()

    api.log_connection(api.load_config_or_exit())
    catalog = Catalog.load()
    if out is not None:
        out.catalog = catalog
    cols: List[Tuple[Col, str]] = []
    for spec, raw in pairs:
        col = Col(0, spec.header, spec, catalog.find(spec))
        if col.finfo is None:
            raise UsageError(f"Field '{spec.header}' has no matching field in Jira")
        try:
            val = norm_excel(col, raw)
        except ValueError as exc:
            raise UsageError(f"{spec.header}: {exc}")
        if val == "" and not args.clear_blanks:
            raise UsageError(f"{spec.header}: an empty value would clear the field; pass --clear-blanks to allow it")
        if col.kind == "phone" and looks_like_placeholder(val):
            log.warning("%s: value %r looks like a placeholder", spec.header, val)
        cols.append((col, val))

    extra = [Col(0, h, SPEC_BY_HEADER[norm_header(h)], catalog.find(SPEC_BY_HEADER[norm_header(h)]))
             for h in (START_HDR, END_HDR)]
    fids = [c.finfo.id for c, _ in cols if c.finfo] + [c.finfo.id for c in extra if c.finfo]
    issue = fetch_issues([key], fids).get(key)
    if not issue:
        raise UsageError(f"{key} not found in Jira (or no permission)")

    # cross-check the dates using the values the issue will have after the update
    dates = {c.spec.header: norm_jira(c, issue["fields"].get(c.finfo.id)) for c in extra if c.finfo}
    for c, v in cols:
        if c.spec.header in dates:
            dates[c.spec.header] = v
    if dates.get(START_HDR) and dates.get(END_HDR) and dates[START_HDR] > dates[END_HDR]:
        raise UsageError(f"Resulting {START_HDR} {dates[START_HDR]} would be after {END_HDR} {dates[END_HDR]}")

    users = UserResolver()
    fields: Dict[str, Any] = {}
    status_target: Optional[Tuple[Col, str]] = None
    for c, v in cols:
        cur = norm_jira(c, issue["fields"].get(c.finfo.id))
        if values_same(c, v, issue["fields"].get(c.finfo.id), cur, users):
            log.info("%s: '%s' already '%s' - no change", key, c.header, cur)
            continue
        log.info("%s: '%s' '%s' -> '%s'", key, c.header, cur, v or "<clear>")
        if c.kind == "status":
            status_target = (c, v)
            continue
        try:
            fields[c.finfo.id] = payload_value(c, v, users)
        except ValueError as exc:
            raise UsageError(f"{c.header}: {exc}")

    failed = False
    if args.dry_run:
        if fields:
            log.info("DRY-RUN: would PUT %s", jdump(fields))
        if status_target:
            log.info("DRY-RUN: would try to set status '%s'", status_target[1])
        if fields or status_target:
            post_comment(args, key)
    else:
        if fields:                                   # one call for all plain fields
            ok, err = jira_put(key, fields)
            if ok:
                log.info("%s: updated %d field(s) in one call", key, len(fields))
            else:
                log.error("%s: update failed: %s", key, err)
                return 1
        if status_target:
            set_status(key, status_target[1], status_target[0])   # best effort
        if fields or status_target:
            failed = not post_comment(args, key)
        elif args.comment is not None:
            log.info("%s: nothing changed, so the comment was not added", key)

    if out is not None:
        fresh = None if args.dry_run else fetch_issues([key], [c.finfo.id for c, _ in cols] +
                                                       [x.finfo.id for x in extra if x.finfo]).get(key)
        otbl = out.table()
        rn = tbl.find_row(key)
        if rn is None:
            log.warning("%s not found in sheet '%s'; Jira was updated, the sheet was not changed",
                        key, args.input_sheet)
        else:
            for c, v in cols:
                oc = otbl.by_spec.get(c.spec.header)
                if oc is None:
                    log.warning("Sheet has no column '%s'; not written", c.header)
                    continue
                log.info("Sheet row %d: %s%d = '%s'", rn, oc.letter, rn, v)
                if not args.dry_run:
                    otbl.set(rn, oc, to_cell(c, v, otbl.raw(rn, oc)))
                    out.touch()
            if fresh is not None:
                for hdr in ("Updated date", "Roster Status"):
                    oc = otbl.by_spec.get(hdr)
                    fc = Col(0, hdr, SPEC_BY_HEADER[norm_header(hdr)], catalog.find(SPEC_BY_HEADER[norm_header(hdr)]))
                    if oc and fc.finfo:
                        nv = norm_jira(fc, fresh["fields"].get(fc.finfo.id))
                        otbl.set(rn, oc, to_cell(fc, nv, otbl.raw(rn, oc)))
                        out.touch()
        out.save()
    return 1 if failed else 0


# --------------------------------------------------------------------------------------
# Commands: list-fields, check-sheet
# --------------------------------------------------------------------------------------
def cmd_list_fields(args: argparse.Namespace) -> int:
    catalog = None
    if args.resolve:
        api.log_connection(api.load_config_or_exit())
        catalog = Catalog.load()
    rows = [("Header", "Role", "Kind", "Req.create", "Jira field" if catalog else "Jira name(s)", "Notes")]
    for s in SPECS:
        if catalog:
            fi = catalog.find(s) if s.role != KEY else None
            jf = "key" if s.role == KEY else (f"{fi.id} ({fi.schema_type or '?'})" if fi else "NOT FOUND")
        else:
            jf = ", ".join(dict.fromkeys((s.header,) + s.jira)) if s.role != KEY else "key"
        rows.append((s.header, s.role, s.kind or "(schema)", "yes" if s.required_create else "", jf, s.note))
    widths = [max(len(r[i]) for r in rows) for i in range(6)]
    for i, r in enumerate(rows):
        print("  ".join(r[j].ljust(widths[j]) for j in range(6)).rstrip())
        if i == 0:
            print("  ".join("-" * w for w in widths))
    return 0


def cmd_check_sheet(args: argparse.Namespace) -> int:
    wb, tbl = open_workbook(args, report_unknown=False)
    catalog = None
    if args.resolve:
        api.log_connection(api.load_config_or_exit())
        catalog = Catalog.load()
        tbl.bind(catalog)
    bad = 0
    print(f"Sheet '{args.input_sheet}': {len(tbl.cols)} header(s) in row {HEADER_ROW}, "
          f"{len(tbl.data_rows())} data row(s) from row {FIRST_DATA_ROW}")
    for c in tbl.cols:
        if c.spec is None:
            state = "UNKNOWN (ignored)"
            bad += 1 if args.strict else 0
        else:
            state = c.spec.role
            if catalog and c.spec.role != KEY:
                state += f" -> {c.finfo.id} ({c.finfo.schema_type})" if c.finfo else " -> NOT FOUND IN JIRA"
                bad += 0 if c.finfo else (1 if args.strict else 0)
        print(f"  {c.letter:>3}  {c.header:<34} {state}")
    required = [s.header for s in SPECS if s.role == KEY or s.required_create]
    for s in SPECS:
        if s.header not in tbl.by_spec:
            req = s.header in required
            print(f"  ---  {s.header:<34} MISSING{' (required)' if req else ''}")
            bad += 1 if req else 0
    print("Result:", "OK" if not bad else f"{bad} problem(s)")
    return 1 if bad else 0


# --------------------------------------------------------------------------------------
# Argument parsing
# --------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    fmt = argparse.RawDescriptionHelpFormatter
    p = argparse.ArgumentParser(
        prog="manageOnCallRosterData.py", formatter_class=fmt,
        description="Create / update / read / clone ROSTER on-call data between Jira and an Excel sheet.",
        epilog=(
            "Sheet rules: headers in row 2, data from row 3, columns found by header text.\n"
            "Run 'list-fields' to see every known column and its role.\n"
            "-ops (output sheet) is mandatory whenever the workbook is changed; -ops == -ips edits in place,\n"
            "a different -ops gets a copy of -ips (fails if it exists unless --force).\n"
            "Note: the workbook is rewritten with openpyxl, so charts/images in it are not preserved.\n\n"
            "Connection: JIRA_SERVER_NAME, JIRA_ACC_TOKEN (+ JIRA_USER_EMAIL for Jira Cloud).\n"
            "Exit codes: 0 ok, 1 some operations failed, 2 usage/validation error.\n\n"
            "Examples:\n"
            "  manageOnCallRosterData.py sync  -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2 --dry-run\n"
            "  manageOnCallRosterData.py pull  -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet1\n"
            "  manageOnCallRosterData.py clone ROSTER-867 --oc-sdate 2027-04-01 --oc-edate 2027-06-30 \\\n"
            "        -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet1\n"
            "  manageOnCallRosterData.py update-field ROSTER-867 --field 'On Call End Date' --value 2027-06-30\n"
        ))
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("-v", "--verbose", action="store_true", help="also print DEBUG lines")
        sp.add_argument("--log-file", metavar="PATH", help="also write the log to this file")
        sp.add_argument("--project", default=DEFAULT_PROJECT, metavar="KEY",
                        help=f"Jira project key (default {DEFAULT_PROJECT})")
        sp.add_argument("--strict", action="store_true",
                        help="treat unknown / unmapped columns as errors instead of warnings")

    def excel(sp: argparse.ArgumentParser, required: bool, writes: bool = True) -> None:
        sp.add_argument("-f", "--file", required=required, metavar="XLSX", help="Excel workbook (.xlsx)")
        sp.add_argument("-ips", "--input-sheet", required=required, metavar="SHEET",
                        help="sheet to read (headers in row 2, data from row 3)")
        sp.add_argument("-ops", "--output-sheet", metavar="SHEET",
                        help="sheet to write; mandatory when the workbook is changed. Same as -ips = in place; "
                             "different = copy of -ips")
        sp.add_argument("--force", action="store_true", help="overwrite -ops if that sheet already exists")

    s = sub.add_parser("sync", formatter_class=fmt, help="Excel -> Jira: create rows without key, update changed fields",
                       description="Excel -> Jira.\n"
                                   "  * key empty and row has data -> create the issue, write the key back (needs -ops)\n"
                                   "  * key present                -> update only the fields that differ\n"
                                   "Read-only columns (Roster Status, Reporter, Created/Updated date) are never sent.\n"
                                   "Blank cells do not clear Jira values unless --clear-blanks is given.",
                       epilog="Example:\n  manageOnCallRosterData.py sync -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2 --dry-run")
    common(s)
    excel(s, True)
    s.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    s.add_argument("--clear-blanks", action="store_true", help="a blank cell clears the Jira value (default: warn only)")
    s.add_argument("--comment", metavar="TEXT", help="optional: add this comment to every issue created or updated by this run")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("pull", formatter_class=fmt, help="Jira -> Excel: refresh the sheet from Jira",
                       description="Jira -> Excel. Every known column of every row with a key is compared with Jira;\n"
                                   "cells that differ are overwritten. -ops is mandatory.",
                       epilog="Example:\n  manageOnCallRosterData.py pull -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2")
    common(s)
    excel(s, True)
    s.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    s.set_defaults(func=cmd_pull)

    s = sub.add_parser("clone", formatter_class=fmt, help="clone a ROSTER issue for a new on-call window",
                       description="Create a new issue from an existing one with new On Call Start/End dates.\n"
                                   "Values come from the sheet row of the source key (-ips) when it has one, otherwise\n"
                                   "from Jira. The new row is appended after the last data row of -ops\n"
                                   "(-ops == -ips: same sheet; otherwise -ops is a full copy of -ips plus the new row).\n"
                                   "The source status is applied to the clone on a best-effort basis (failure is logged).",
                       epilog="Example:\n  manageOnCallRosterData.py clone ROSTER-867 --oc-sdate 2027-04-01 "
                              "--oc-edate 2027-06-30 -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet1")
    common(s)
    s.add_argument("key", help="ROSTER key to clone, e.g. ROSTER-867")
    s.add_argument("--oc-sdate", required=True, metavar="YYYY-MM-DD", help="new On Call Start Date")
    s.add_argument("--oc-edate", required=True, metavar="YYYY-MM-DD", help="new On Call End Date")
    excel(s, True)
    s.add_argument("--dry-run", action="store_true", help="show what would be created; write nothing")
    s.add_argument("--comment", metavar="TEXT", help="optional: add this comment to the new (cloned) issue")
    s.set_defaults(func=cmd_clone)

    s = sub.add_parser("update-field", formatter_class=fmt, help="set one or more fields of one issue",
                       description="Update fields of one existing issue. --field/--value are paired and repeatable;\n"
                                   "all plain fields go to Jira in ONE call. Field names are the sheet headers\n"
                                   "(see list-fields). Roster Status is applied as a transition (best effort).\n"
                                   "With -f the matching sheet row is updated too (-ips and -ops then required);\n"
                                   "if the key is not in the sheet a warning is logged and Jira is still updated.",
                       epilog="Examples:\n"
                              "  manageOnCallRosterData.py update-field ROSTER-867 --field 'On Call End Date' --value 2027-06-30\n"
                              "  manageOnCallRosterData.py update-field ROSTER-867 --field 'US Engr Name' --value 'Jane Doe' \\\n"
                              "        --field 'US Engr Phone' --value +1-555-0100 -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2")
    common(s)
    s.add_argument("key", help="ROSTER key, e.g. ROSTER-867")
    s.add_argument("--field", action="append", metavar="NAME", help="field (sheet header) to set; repeatable")
    s.add_argument("--value", action="append", metavar="VALUE", help="new value for the preceding --field")
    excel(s, False)
    s.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    s.add_argument("--clear-blanks", action="store_true", help="allow an empty --value to clear a field")
    s.add_argument("--comment", metavar="TEXT", help="optional: add this comment to the issue, only if something was changed")
    s.set_defaults(func=cmd_update_field)

    s = sub.add_parser("list-fields", formatter_class=fmt, help="list the fields/columns this tool knows",
                       description="Print every known column with its role and type. No workbook needed.\n"
                                   "With --resolve, also look each one up in Jira (needs credentials).")
    s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--log-file", metavar="PATH")
    s.add_argument("--resolve", action="store_true", help="resolve each field against Jira")
    s.set_defaults(func=cmd_list_fields)

    s = sub.add_parser("check-sheet", formatter_class=fmt, help="check a sheet's header row",
                       description="Show which headers of row 2 are known, unknown or missing. Exit 1 when a\n"
                                   "required header is missing (or, with --strict, a header is unknown/unmapped).",
                       epilog="Example:\n  manageOnCallRosterData.py check-sheet -f OnCallRosters.xlsx -ips Sheet1 --resolve")
    s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--log-file", metavar="PATH")
    s.add_argument("--strict", action="store_true")
    s.add_argument("--resolve", action="store_true", help="also resolve each column against Jira")
    s.add_argument("-f", "--file", required=True, metavar="XLSX")
    s.add_argument("-ips", "--input-sheet", required=True, metavar="SHEET")
    s.set_defaults(func=cmd_check_sheet)
    return p


def validate_args(args: argparse.Namespace) -> None:
    cmd = args.command
    if cmd in ("sync", "pull", "clone"):
        if cmd in ("pull", "clone") and not args.output_sheet:
            raise UsageError(f"'{cmd}' changes the workbook, so -ops/--output-sheet is mandatory")
    if cmd == "update-field":
        if args.file:
            if not args.input_sheet or not args.output_sheet:
                raise UsageError("With -f, both -ips and -ops are required (the sheet will be updated)")
        elif args.input_sheet or args.output_sheet or args.force:
            raise UsageError("-ips/-ops/--force need -f XLSX")
    if getattr(args, "comment", None) is not None:
        if not args.comment.strip():
            raise UsageError("--comment must not be empty")
        if len(args.comment) > MAX_COMMENT_LEN:
            raise UsageError(f"--comment is {len(args.comment)} characters; Jira allows at most {MAX_COMMENT_LEN}")
    if getattr(args, "output_sheet", None) and not getattr(args, "file", None):
        raise UsageError("-ops needs -f XLSX")
    if getattr(args, "output_sheet", None) is not None and not str(args.output_sheet).strip():
        raise UsageError("-ops must not be empty")
    if getattr(args, "output_sheet", None) and len(args.output_sheet) > 31:
        raise UsageError("Excel sheet names are limited to 31 characters")
    if getattr(args, "output_sheet", None) and re.search(r"[\\/*?:\[\]]", args.output_sheet):
        raise UsageError("Sheet name must not contain any of  \\ / * ? : [ ]")


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(getattr(args, "verbose", False), getattr(args, "log_file", None))
    log.info("[CMD] %s", " ".join(sys.argv if argv is None else ["manageOnCallRosterData.py"] + list(argv)))
    try:
        validate_args(args)
        return args.func(args)
    except UsageError as exc:
        log.error("%s", exc)
        return 2
    except (JiraError, RuntimeError) as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.error("Interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
