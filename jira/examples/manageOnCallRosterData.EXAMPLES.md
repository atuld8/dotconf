# manageOnCallRosterData.py - examples

`examples/OnCallRosters.sample.xlsx` has the same layout as the real roster workbook, with fake names,
phones and keys (ROSTER-101..116), plus one row without a key (row 19) that `sync` would create.
Row 2 = headers, data from row 3. Use `-ips`/`-ops`; `-ops` is needed whenever the workbook changes.

```
./manageOnCallRosterData.py list-fields                       # all known columns, roles, kinds
./manageOnCallRosterData.py check-sheet -f OnCallRosters.xlsx -ips Sheet1 [--resolve]

# Excel -> Jira (create key-less rows, update changed fields). Always try --dry-run first.
./manageOnCallRosterData.py sync -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2 --dry-run
./manageOnCallRosterData.py sync -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet1          # in place
./manageOnCallRosterData.py sync -f OnCallRosters.xlsx -ips Sheet1 --clear-blanks       # no new keys -> no -ops needed

# Jira -> Excel
./manageOnCallRosterData.py pull -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2 [--force]

# Clone a roster for the next window (new row appended after the last data row)
./manageOnCallRosterData.py clone ROSTER-867 --oc-sdate 2027-04-01 --oc-edate 2027-06-30 \
      -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet1

# Update fields of one issue (pairs are repeatable, sent to Jira in one call)
./manageOnCallRosterData.py update-field ROSTER-867 --field "On Call End Date" --value 2027-06-30
./manageOnCallRosterData.py update-field ROSTER-867 --field "US Engr Name" --value "Jane Doe" \
      --field "US Engr Phone" --value "+1-555-0100" -f OnCallRosters.xlsx -ips Sheet1 -ops Sheet2
```

Where to change behaviour: the column spec (`_build_specs`) in `manageOnCallRosterData.py`
(header, role, kind, Jira name aliases, required-on-create).
Offline tests (fake Jira, no network): `python3 -m unittest -v test_manageOnCallRosterData`.
