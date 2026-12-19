# Final offline server installation — 16 December 2026

This is one Windows x64 package for the existing `C:\RoomOccupancy` installation
or a new server computer. It contains the latest backend source, Desktop Release
build, the verified Phase 8 runtime installers and 63 pinned Python wheels, the
Phase 9 launchers with two visible shortcuts, the User Management archive and grid fixes,
and the operational reset utility. It contains **no database
dump, password, raw device key, private manifest, or backend `.env`**. Transfer a
current, matched backup separately on restricted or encrypted media.

The application is for a supervised academic demonstration. The visible **Start System**
shortcut invokes the existing supervised test launcher, requiring explicit
`DEMO` confirmation and Gateway administrator login. Physical EM1 transmission
remains restricted to authorized, supervised testing until operational qualification.
The status-only `launchers\Start System.bat` remains available by file path for
troubleshooting. No emergency is published at
startup. WinSW is not installed in this package: the current backend/Gateway
mode switch uses process-local gates, Windows Service Control can stop a
backend while emergency work is unresolved, and the service identity's access
to private files has not been tested on the destination. On an unexpected
reboot during Demo Mode, a status-only service would not resume STOP delivery.
Do not install a
service wrapper or turn on physical transmission by editing `.env`.

## 1. Verify the package on either computer

Copy the complete package to a local, restricted folder. In an elevated
PowerShell window in this folder run:

```powershell
powershell -ExecutionPolicy Bypass -File .\install\Verify-Package.ps1
```

It checks the full file inventory and signatures of the four runtime installers.
The original Phase 8 USB folder was verified before copying and was not changed.
This package excludes its dated Phase 7 `private-migration` backup deliberately.

## 2A. Update an existing `C:\RoomOccupancy` installation

Check and resolve any emergency in the Desktop. Use its current **Stop System**
shortcut, then run `update\Apply Update.bat` as administrator. This checks the
incremental update hashes, saves the replaced backend files, Desktop executable, and launchers under
`C:\RoomOccupancy\logs\launcher-update-backup-*`, and creates **Start System**
and **Stop System** Desktop shortcuts. It removes only a previously installed
Start Demo Mode shortcut pointing to this installation. Both underlying launchers
remain. It leaves the live
PostgreSQL database, `.env`, Gateway manifests, and device credentials alone.
Do not run the fresh-install scripts over an existing installation.

If the software update fails, its installer restores the previous files. Keep
the backup directory and review its logs before retrying. The visible Start System
requires supervised testing authorization and a `TX_READY` Gateway. Use
`C:\RoomOccupancy\launchers\Start System.bat` for status-only diagnostics, then
verify login, Gateway status, room/device screens, and notifications.

## 2B. Install on a new Windows server computer

First update the **source school installation** as in 2A. Make a protected,
current backup there without resetting it:

```powershell
cd C:\RoomOccupancy\backend
.\.venv\Scripts\python.exe -m tools.final_operational_reset preview --database-name dbrooms
```

Review the preview. Stop the source system, then run:

```powershell
.\.venv\Scripts\python.exe -m tools.final_operational_reset backup --database-name dbrooms --backup-root C:\RoomOccupancy\backups --confirm-stopped --pg-bin "C:\Program Files\PostgreSQL\18\bin"
```

The tool checks the database and private files, writes `database.dump`,
`private.zip`, and `backup.json` together, and tests a restore in a disposable
database. Copy the **entire verified backup folder** to restricted or encrypted
media. Keep the source installation and its backup until the new server passes
acceptance testing. Do not use the old Phase 7 dump or mix separate backups.

On the new 64-bit Windows computer:

1. Run `install\Verify-Package.ps1`. Run
   `install\01-Install-Runtimes.ps1 -InstallDriver` as administrator. Omit
   `-InstallDriver` if the Gateway COM driver is already present. Install Python
   3.14.0 x64 and PostgreSQL 18 on local port 5432; skip StackBuilder. Restart
   Windows if an installer requests it.
2. Run `install\02-Install-Application.ps1 -PythonExe "<Python 3.14 x64 path>"`.
   It copies the application to `C:\RoomOccupancy`, creates a new virtual
   environment, installs only from this package's wheelhouse, and runs
   `pip check`. Supply `-InstallRoot` if the application path differs.
3. Copy the verified backup folder from the source computer into a restricted
   local location. Run
   `install\03-Configure-Private.ps1 -Backup "<verified backup folder>"`.
   Enter a new PostgreSQL application password when prompted. The script
   verifies backup identity and checksum, installs the private files under
   `C:\ProgramData\RoomOccupancy\private`, writes a restricted backend `.env`,
   and keeps physical transmission disabled. It refuses to overwrite existing
   private files. Save the password in the school's secure record, not a script.
4. In PostgreSQL, create the application login role named by `DB_USER` in the
   newly installed backend `.env`, with that password. Create an **empty**
   `dbrooms` database owned by that role on localhost port 5432. If the role
   is `postgres`, set its password and create only the empty database. Use
   pgAdmin or interactive PostgreSQL tools; do not put the password in a shell
   command.
5. Run `install\04-Restore-Database.ps1 -Backup "<same verified backup folder>"`.
   It refuses a nonempty database, verifies the dump and identity, restores in
   one transaction, and checks migration revision and retained user count.
6. Run `C:\RoomOccupancy\launchers\Install-Shortcuts.ps1` to create the two
   Desktop shortcuts. For initial status-only diagnostics, double-click
   `C:\RoomOccupancy\launchers\Start System.bat` directly. For supervised
   physical testing, use the visible **Start System** shortcut, confirm `DEMO`,
   and sign in at the Gateway console with an **existing administrator** account.
   PostgreSQL is checked and started if needed, the backend is checked on
   `127.0.0.1:5000`, and the Gateway COM port is detected or selected. Run
   `install\05-Verify-Deployment.ps1` while the backend is up.

The same database identity and dynamic agent must be retained for existing
physical Room Nodes. Do not reset their EEPROM, regenerate keys, or reprovision
them as part of server migration. The source backup must have no unresolved
emergency before migration. The installation scripts and launchers do not
start a physical emergency automatically.

## Optional clean operational records

Room/device test records may be reset **only after the project owner reviews
and explicitly confirms the destination database's own preview and matching
verified backup**. Use `tools.final_operational_reset` and the complete procedure
in `update\README.md`. The reset retains accounts, profiles, roles, password
hashes, schema, and migrations; it archives old security, administrative, and
emergency evidence. It does not change physical Room Node EEPROM. With
previously provisioned nodes, plan their supported reconfiguration before a
reset; a database reset cannot repair LoRa reception.

## Updates, rollback, and acceptance

For later software-only updates, stop the launcher-owned processes and use the
checksum-verified `update` installer; it saves prior files automatically.
For a failed new-server migration, keep both systems stopped, preserve the
failed destination for diagnosis, and restore the **same** verified database
and private archive into a fresh empty database/private directory. Never
restore over a populated school database or substitute an older development
backup. `update\README.md` documents the reset rollback procedure.

Run [ACCEPTANCE.md](ACCEPTANCE.md) on the actual server. Software tests and
checksum verification do not prove Gateway COM readiness, Room Node LoRa
telemetry, or physical ALERT/STOP delivery. Windows boot and automatic backend
service startup are **not** provided by this launcher-only package; an
administrator must use the launcher after sign-in. WinSW and an operational
EM1 mode remain deferred until service identity, private-store ACLs, shutdown
behavior, hardware timing, and restart recovery are validated on site.
