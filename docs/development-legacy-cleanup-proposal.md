# Proposed cleanup of development LEGACY emergency test data

**Status: completed on the local development database after a restore-verified
backup.** This document records the approved deletion inventory; do not run it
again. Inventory was read from
local `dbrooms` at revision `d2a7c1e9f405` on 2026-12-13.

The five LEGACY broadcasts are IDs **1–5**. Their 15 targets, all still
`PENDING` with no stored dispatch, acknowledgment, failure, or reconciliation
evidence, are:

| Broadcast | Target IDs | Rooms |
|---|---|---|
| 1 | 1, 2, 3 | 101, 102, 104 |
| 2 | 4, 5, 6, 7, 8 | 101, 102, 104, 105, 107 |
| 3 | 9, 10, 11 | 101, 105, 107 |
| 4 | 12, 13, 14 | 101, 102, 105 |
| 5 | 15 | 101 |

Blocker IDs **1–15** each point to the same numbered target. All are `OPEN`.
The eight targets in rooms 101/102 block approved DEV001/DEV002 provisioning;
the others affect rooms 104/105/107. No EM1 command, attempt,
acknowledgment, or operation depends on these targets. Ten activity rows
refer to the broadcasts: **14, 15, 31, 32, 216, 217, 218, 219, 243, 244**.
Three notifications refer to them: **67, 68, 76**. These creation records
show that the broadcasts existed; they do not prove non-delivery. No
`notification_read` rows depend on those three notifications. No delivery
activity was found. Historical absence of dispatch evidence is
**not** proof of `NEVER_SENT`.

## Recommended owner decision

If the owner confirms these five broadcasts are disposable development test
data, approve an exact **test-data deletion**, with the backup retained as the
historical archive. This is a data cleanup, not lifecycle reconciliation:
do not set `NEVER_SENT`, synthesize ACK/STOP evidence, or mark the blockers
`CLEARED`. Keep all rooms, devices, users, occupancy, assistance, and other
activity/notifications untouched.

The exact deletion set would be the 15 blocker rows, 15 target rows, five
broadcast rows, ten linked activity rows, and three linked notification rows
listed above. Before execution, stop legacy gateway and simulator activity,
take and restore-test a fresh private `pg_dump`, and re-read every row and
foreign-key dependency. Abort if IDs, protocol modes, counts, status,
timestamps, device identity, dependent records, or audit references differ
from this reviewed snapshot. Run the delete in one transaction with row locks,
in dependency order (blockers and soft-linked activity/notifications, targets,
broadcasts). Verify the expected row counts inside the transaction, commit
once, then verify unrelated table counts, migration revision, and eligibility.
Use the fresh dump to restore the whole database into a disposable instance
for rollback testing; restoring the main database would require a separate
outage decision because it would also replace later changes.

The expected effect is removal of the historical LEGACY exposure in rooms
101, 102, 104, 105, and 107. DEV001/DEV002 would then be *eligible to start
provisioning* if their current credentials and registration checks still pass.
They would become EM1 publication eligible only after provisioning,
authenticated verification, activation, and the normal eligibility check.

No cleanup command should run until the owner approves this exact deletion
set. If historical records must be retained in the live database, leave the
blockers open and use new clean test devices/rooms or the disposable harness
for EM1 testing.
