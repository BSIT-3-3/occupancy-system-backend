# Final incremental update for the installed Room Occupancy system

This update applies to an existing `C:\RoomOccupancy` installation. It includes the verified launchers, Gateway presence audit optimization, preview-first operational reset tool, current User Management backend, and branded Desktop Release executable. The user archive action and visible-grid selection fix are included. **Applying this update does not reset PostgreSQL, replace private manifests, change credentials, or reprovision Room Nodes.** No internet or development tools are required on the system unit.

## Install once on the school system unit

1. Close the Desktop and stop the existing backend and Gateway using the current Stop System shortcut. Confirm no emergency remains unresolved before stopping.
2. Copy this entire update folder to the system unit and extract it to a local folder.
3. Run `Apply Update.bat` from that folder with Windows administrator rights. The default installation path is `C:\RoomOccupancy`; use `-InstallRoot "D:\YourPath"` if different. It verifies file hashes, refuses to update a running system, backs up the replaced backend files, Desktop executable, and launchers under the installed `logs` folder, and creates two shortcuts on the Public Desktop.
4. Use the new **Start System** shortcut only for authorized, supervised testing. It points to the existing Demo launcher and requires typing `DEMO`; the Gateway console separately asks for an existing administrator login. When multiple USB serial ports exist, select the Arduino Gateway port from the list. Physical emergency transmission remains restricted to supervised testing until operational qualification is completed.

The visible shortcuts are **Start System** and **Stop System**. The installed `C:\RoomOccupancy\launchers\Start System.bat` remains the monitoring-only troubleshooting fallback; it does not have a Desktop shortcut. The supervised launcher remains `Start Demo Mode.bat` internally. Shortcut locations and the installation root are configurable. No administrator password is stored in a script, shortcut, or log.

## Supervised Demo Mode

Stop any status-only fallback first. Prepare the LoRa Gateway firmware with its explicit `TX_READY` gate, check antennas, power, and a safe alarm area. Click **Start System** and type `DEMO` when prompted. The shortcut invokes the existing controlled test launcher: it starts the backend in the explicit controlled test mode, starts the Gateway with `--controlled-em1-test`, waits for its verified `TX_READY` handshake and connected state, then opens the Desktop. The Gateway still requires an existing administrator login and the backend still enforces provisioning, eligibility, signed EM1 frames, ACKs, and STOP confirmation. No emergency is broadcast automatically.

If Gateway readiness fails, the supervised launcher does not open the Desktop as a successful demonstration. Review the Gateway console and installed `logs` folder, then use **Stop System**. The status-only fallback expects firmware `TX_DISABLED`; it may open the Desktop for diagnostics when the Gateway is unavailable.

## Shutdown and diagnostics

Click **Stop System**. It refuses to stop when a reservation or command remains unresolved, closes the Desktop, asks the Gateway to close its serial transport, then stops the launcher-owned backend. It does not stop the shared PostgreSQL service or unrelated processes. If a physical STOP is unconfirmed, resolve it through the Desktop before retrying shutdown.

Logs and the launcher process record are under `C:\RoomOccupancy\logs` by default. The Gateway console remains visible for administrator sign-in and hardware diagnostics. The backend binds to `127.0.0.1:5000` and the launcher verifies its database-paired health endpoint. If PostgreSQL is stopped, Windows may ask for permission to start the service. If an unowned backend uses port 5000, close it normally before using the shortcut.

This bundle has not been run on the school system unit. Verify its PostgreSQL service name, COM detection, Gateway firmware handshake, administrator sign-in, Desktop connection, and safe shutdown there. Physical emergency delivery and termination still require supervised hardware testing.

## Optional clean operational-data reset — separate approval required

The reset is **not part of Apply Update**. It clears rooms, devices, enrollments, credentials, manifests, occupancy, status history, assistance, notifications, and live emergency/activity rows. A protected full database and private-file backup retains the old administrative, security, and emergency evidence. User accounts, profiles, roles, password hashes, sessions, schema, and migration history stay in the live database. The backup remains available for protected review and restoration. Existing Arduino EEPROM is not changed; previously provisioned physical nodes require a separately reviewed reset/reconfiguration procedure before fresh Desktop onboarding.

Do not run the reset while any emergency is unresolved, while the system is operating, or before the project owner approves the **school database's own preview and verified backup**. The development database preview is not a substitute. The reset tool refuses unresolved reservations, unsafe commands, missing active administrators, unexpected migration revision, a mismatched database name, nonempty legacy credential mappings, or a backend still listening on port 5000. Historical UNKNOWN ALERT commands are reported; they block only when their target lacks verified final termination evidence or they remain in flight. If physical manifests exist, apply also requires `--confirm-physical-reprovisioning` after an actual EEPROM reconfiguration plan has been approved. There is no automatic EEPROM reset in this update.

From a PowerShell window in `C:\RoomOccupancy\backend`, first preview without changing anything:

```powershell
cd C:\RoomOccupancy\backend
.\.venv\Scripts\python.exe -m tools.final_operational_reset preview --database-name dbrooms
```

Review every count, device ID, private-file mismatch, `blocking_commands`, and `unresolved_targets`. Stop System, ensure the Gateway and Desktop are closed, then create a matched archive on the **same drive but outside the active private stores**. `pg_dump` and `pg_restore` must be on PATH, or supply `--pg-bin` with the installed PostgreSQL `bin` folder. The tool checks the archive and restores it into a randomly named disposable database before declaring the backup verified:

```powershell
.\.venv\Scripts\python.exe -m tools.final_operational_reset backup --database-name dbrooms --backup-root C:\RoomOccupancy\backups --confirm-stopped
```

Keep the printed backup path and confirmation fingerprint. The backup directory is restricted to the Windows account running the tool. Keep a second protected copy offline; do not put `private.zip`, `database.dump`, `.env`, or manifests in the public submission package. **Only after the owner approves this exact backup and preview**, the operator may run:

```powershell
.\.venv\Scripts\python.exe -m tools.final_operational_reset apply --database-name dbrooms --backup "<verified-backup-folder>" --confirm "<printed-fingerprint>" --confirm-stopped --confirm-physical-reprovisioning
.\.venv\Scripts\python.exe -m tools.final_operational_reset verify --database-name dbrooms --backup "<verified-backup-folder>"
```

The apply operation moves old private device files into the backup's restricted quarantine and clears the explicit operational tables in one PostgreSQL transaction, without `CASCADE` or sequence reuse. It leaves one live reset audit record referencing the protected archive. If a transaction fails before commit, the database rolls back and the tool moves staged files back. If post-commit verification fails, **do not resume operation or rerun apply**; restore from the verified archive.

### Recovery from the verified archive

Keep the system stopped. A database administrator should first restore `database.dump` into a **new disposable database** and check its migration revision and user/device counts against `backup.json`. For a rollback of the school installation, rename the cleaned database to a hold name, recreate the original database name, restore the dump with `pg_restore --exit-on-error --no-owner --no-acl`, and only then restore `private.zip` entries to the exact locations recorded in the archived `backend.env` (`DEVICE_PROVISIONING_SECRET_DIR`, `PHYSICAL_GATEWAY_MANIFEST_DIR`, `EM1_DEV_AGENT_PATH`, and `EM1_DEV_STATE_PATH`). Keep the cleaned database as a hold until login, manifest pairing, and Gateway startup are verified. Do not overwrite the installed database with an older development backup. A failed software-file update is restored automatically by Apply Update; its prior files are also saved under `C:\RoomOccupancy\logs\launcher-update-backup-*`.

Run the [acceptance checklist](ACCEPTANCE.md) before the academic demonstration. A database reset does not fix LoRa wiring, radio collisions, antenna, or firmware issues.
