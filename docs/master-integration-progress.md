# Dynamic provisioning and EM1 integration progress

## Current phase

Consolidated implementation complete where safe; DEV001/DEV002 provisioning
and authenticated main-database WinForms acceptance remain blocked by the
preserved LEGACY exposure and the separate owner cleanup decision.

## Recovery baseline

- DEV-PROV-03.1 API, provisioning services, migration, and tests are present as
  uncommitted backend work. Its last reported verification was 324 passed,
  39 skipped, plus a passing disposable PostgreSQL migration/concurrency test.
- The desktop has uncommitted partial EmergencyService, models, realtime, and
  Emergency Control changes. Device Management still has no provisioning UI.
- Normal development simulation still requires the fixed private manifest and
  validates simulator state against the whole manifest digest. The interactive
  node simulator still starts with room 101/102 hardcoded status nodes.
- No changes to the main database, existing development manifest, or desktop
  were made during this recovery inspection.

## Completed tasks in this execution

- Read the master task and inspected both Git worktrees and core backend,
  simulator, and desktop integration points.
- Completed DEV-PROV-03.2: an explicitly enabled dynamic development mode now
  discovers simulated enrollments from the existing database, authenticates a
  loopback simulator agent, and returns routing plus private secret references.
  The runtime reads the shared private store locally. The Bridge receives only
  active HTTP credentials and routing; SimulatedNode receives radio keys.
- Dynamic Bridge polling, status workers, and Gateway routing accept incremental
  additions and credential refresh. The simulator retains one state file per
  device, with stable database pairing and no whole-manifest digest. Radio key
  versions support staged rotation and late historical authentication.
- A disposable PostgreSQL network test exercised dynamic server startup,
  provisioning proof, incremental addition, heartbeat, occupancy, assistance,
  EM1 ALERT/ACK/STOP, node restart, and rotation. Existing static harness
  paths remain available.
- Completed the DEV-PROV-04 API and desktop integration: new registrations are
  PENDING when provisioning is enabled, optional SIMULATED/PHYSICAL kind is
  stored, ordinary status updates cannot activate PENDING devices, and the
  desktop exposes a dedicated provisioning dialog. The dialog shows missing
  requirements, conflicts, verification, and eligibility; it supports
  enrollment, resume, configuration authorization, activation, rotation,
  cancellation, and revocation without displaying keys. Physical activation
  remains disabled. The legacy registration path remains available when the
  feature gate is off.
- Applied only the additive provisioning migration to the main development
  database after a verified private backup. No enrollment, key version, or
  credential rows were created on main. DEV001/DEV002 remain unprovisioned.
- Prepared `docs/development-legacy-cleanup-proposal.md` with the exact five
  broadcasts, 15 blockers/targets, ten activity rows, and three notifications.
  No historical cleanup or lifecycle reconciliation was performed.
- Completed the one-time local dynamic configuration in the existing `.env`.
  Normal server initialization confirms explicit dynamic mode, Flask TESTING
  false, and authenticated simulator discovery. Operational publication and
  physical serial transport remain disabled.
- Desktop EM1 history now uses backend pagination; active ineligible rooms
  show backend reasons. Uncertain mutation outcomes retain the original
  request and idempotency key for deliberate retry. Background REST failures
  display a stale-data warning. Realtime hints refresh eligibility as well as
  history, and full ineligibility reasons appear on recipient tooltips.
- Launched the actual Debug WinForms executable and observed its login window,
  then closed it. No administrator credentials were supplied in this execution,
  so no signed-in WinForms emergency action was exercised.
- Kept the static isolated harness independent of local dynamic provisioning
  flags; the networked HTTP/Socket.IO harness and the current-migration-head
  EM1 PostgreSQL suite now pass against disposable databases.

## Modified files in this execution

- Backend: `simulation/dynamic.py`, `simulation/dynamic_runtime.py`,
  `simulation/development.py`, `simulation/emergency.py`,
  `api/gateway/em1_bridge.py`, `node_simulator.py`,
  `tests/test_dynamic_simulator.py`,
  `tests/test_dynamic_development_postgres.py`,
  `api/device_management/routes.py`, `services/device/device.py`,
  `services/device/provisioning.py`, `tests/test_device_provisioning_api.py`,
  `tools/review_development_database.py`,
  `tools/review_legacy_cleanup.py`,
  `tools/backup_development_database.py`,
  `tools/apply_development_provisioning_migration.py`,
  `tools/enable_dynamic_development.py`,
  `tools/check_dynamic_development.py`,
  `tests/conftest.py`, `tests/test_em1_development_provisioning.py`,
  `.env.example`, `docs/development-legacy-cleanup-proposal.md`,
  `docs/dynamic-development-simulation.md`,
  `docs/development-daily-workflow.md`,
  `simulation/console.py`, `tests/test_emergency_command_postgres.py`,
  `tools/run_disposable_emergency_tests.py`, and this document.
- Desktop: `Models/DeviceModels.cs`, `Models/DeviceProvisioningModels.cs`,
  `Services/DeviceService.cs`, `Forms/uccDeviceManagement.cs`,
  `Forms/DeviceProvisioningForm.cs`, `Services/EmergencyService.cs`,
  `Forms/ucEmergencyControl.cs`, and `OccupancyMonitor.csproj`.

## Database revision

- The main development `dbrooms` database was verified at revision
  `e5f1a1b2c3d4` before migration. A private pg_dump archive was created at
  `.simulator/backups/dbrooms-pre-provision-20261213T040354Z-b61078e9.dump`
  (SHA-256 `f250a0f196ee577165780c018a01fe8558c155fe09dce0a4c777f255c2323ff7`).
  It was restored to a disposable PostgreSQL database and all 22 existing
  public-table counts and the revision matched. Only the reviewed additive
  migration `d2a7c1e9f405` was then applied to main. All 22 historical table
  counts were unchanged; the four new provisioning tables are empty, and
  Alembic schema drift is absent. DEV001/DEV002 were not provisioned because
  unresolved LEGACY exposure still blocks them.

## Tests executed in this execution

- Dynamic/Bridge/Node/legacy development tests: 34 passed, 1 PostgreSQL
  opt-in skip.
- Disposable PostgreSQL dynamic network test: 1 passed.
- Focused Ruff and Python compilation: passed. Git diff check: passed.
- Device Management and provisioning endpoint tests: 17 passed.
- Desktop Debug build: passed with four pre-existing unused designer-field
  warnings. No actual WinForms interaction has been claimed yet.
- Disposable PostgreSQL migration preservation, drift, concurrency, and
  dynamic network tests: 2 passed. Main-database backup restore validation
  and post-migration preservation/drift checks: passed.
- After enabling local `.env`, the first complete backend suite found six
  configuration-isolation failures (322 passed, 40 skipped). Test defaults
  and development dotenv precedence were corrected; affected tests reran
  with 28 passed, one skipped. Disposable PostgreSQL migration/dynamic tests
  reran with 2 passed, six deprecation warnings. The complete suite still
  needs a final rerun.
- Desktop Debug build after EM1 paging/retry changes: passed, with the same
  four pre-existing unused designer-field warnings.
- Complete backend regression rerun: **328 passed, 40 skipped**. The skipped
  cases require explicit isolated PostgreSQL or are the SQLite-only row-lock
  race. Opt-in PostgreSQL verification then passed: 30 EM1 foundation,
  concurrency, integration and end-to-end tests at migration head; four
  networked desktop harness tests; two dynamic provisioning/migration tests;
  one legacy static provisioning transaction test; four authentication
  row-lock tests. The 66/4/6/2 migration-test warnings concern the existing
  `get_engine` deprecation in Alembic env.py. First opt-in attempts exposed
  stale test fixture gates and a disposable database naming mismatch; both
  were corrected and rerun successfully.
- Normal development startup check: passed with explicit dynamic mode,
  Flask TESTING false, and unauthenticated agent discovery rejected.
- Final focused Ruff, Python compilation, desktop Debug build, and both
  `git diff --check` commands: passed. The WinForms application launched
  successfully to its login screen; authenticated UI testing remains open.

## Remaining tasks and blockers

- DEV001/DEV002 provisioning is blocked by the preserved LEGACY exposure.
  The owner must review an exact cleanup proposal before any historical
  record changes; do not bypass the eligibility guard.
- Preserve the 15 LEGACY blockers; cleanup requires a separate exact approval.
- DEV001/DEV002 remain ineligible on main until separately approved historical
  cleanup. No main enrollment, HTTP credential, or radio key-version records
  have been created. Signed-in WinForms end-to-end acceptance remains open.
- Physical hardware alarm duration, failsafe, firmware button behavior,
  radio provisioning, and physical transport remain unverified and disabled.

## Exact next action

Obtain a separate owner decision on the exact historical test-data deletion
proposal before touching those 15 blockers. After a fresh verified backup and
approved cleanup, provision DEV001/DEV002 through the Device Management flow,
then perform a signed-in WinForms three-process manual acceptance run. Do not
infer successful main-database emergency delivery from the isolated tests.
