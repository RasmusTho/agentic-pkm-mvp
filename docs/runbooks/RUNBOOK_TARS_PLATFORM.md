# TARS Platform Runbook

State: Active runbook for keeping the TARS host, its guests and the DEV→TEST chain stable. Dated observations are from 2026-12-10 and are not a live status.
Doc role: Runbook (operational platform)
Authority: Operating procedure and root-cause record. It grants no approval to deploy, reboot or delete. Deployment policy stays in `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md`; observed inventory stays in `yggdrasil-infra/CURRENT_STATUS.md`.
Owner: Yggdrasil Platform and Operations System
Temporal class: operational
Review cadence: after every platform incident, and when an Issue linked below closes
Source of truth: live reads of the named component
Last reviewed: 2026-12-31

## System-level root cause (2026-12-10)

Between 2026-12-03 and 2026-12-10 the DEV→TEST chain stopped repeatedly. Each stop had its own trigger and was fixed on its own. Four shared weaknesses turned those triggers into long outages:

| Weakness | What it caused | Owner |
| --- | --- | --- |
| **Failures do not return to a working state.** A refused supervisor upgrade restores the files but leaves the supervisor stopped. A rebooted guest did not start its channel (repaired on DEV and TEST 2026-12-17). | Repeated manual repair of DEV; DEV down after the reboot | #6784 (boot), #6785 (upgrade) |
| **Monitoring does not tell the truth.** A monitor that is already red hides new failures; a full storage pool and a crashed kernel raised no alert. | PROD backups failed for 40 days unseen; storage filled and paused every guest; a kernel crash went unseen for hours | #6786 (backups), #6736 (storage), #6787 (kernel) |
| **Shared assumptions change without checking who depends on them.** The Mac's network address changed, but the SSH key is accepted only from listed addresses. | PROD backups and the UI links stopped on 2026-11-01 | repaired 2026-12-10; rule in [Network access](#network-access) |
| **The live host is the first real test.** No test performs a supervisor upgrade against a freshly started process. | Three upgrade defects (#6755, #6778, #6782) were found one at a time on DEV | #6785 |

Not established: why the DEV kernel crashed. TARS reported no disk, memory or I/O errors.

## Order of repair

1. #6784, boot recovery: proven on DEV and TEST 2026-12-17. Since #6843 the boot start also covers PROD, from PROD's first committed deploy from such a source. It is not yet proven by a real PROD reboot.
2. #6785 and #6786.
3. #6736: storage alert, trim and capacity policy, and automatic image cleanup. See [Storage](#storage).
4. #6787, only after #6784: automatic reboots are unsafe before the channels can start by themselves.

## Triage: a channel or the chain has stopped

Check from the bottom up. A fault low in the list explains everything above it.

| Step | Check | Healthy |
| --- | --- | --- |
| 1. Storage | On TARS: `lvs pve/data` | Data below 80 % |
| 2. Guests | On TARS: `qm status <id> --verbose` | `qmpstatus: running`. `io-error` means the pool is full, not that the guest lacks memory |
| 3. Guest kernel | In the guest: `journalctl -k -p err` | No `BUG`, `oops` or hung task. If present, reboot; restarting Docker does not help |
| 4. Channel | `docker ps -a` and the `yggdrasil-bws-deploy@<channel>` unit | Services healthy, supervisor active |
| 5. Chain | Controller log on the control Mac | Latest candidate progressing |

`candidate_not_superseded` and `native_absence_evidence_refused` in the controller log mean that the previous DEV operation has no final outcome yet. Find out what that operation is waiting for; do not pause the controller or replay the operation.

## After a reboot

- **DEV, TEST and PROD** start their last committed deployment through `yggdrasil-channel-boot-<channel>.service`. It asks the deploy supervisor to restore the database password under `/run` and start the existing containers. It never pulls, migrates or selects an image. The first committed deploy from a source that contains it installs the unit; until then the next ordinary deploy must start the channel.
- The start is **refused, with an alert**, when the deploy journal is pending, or the containers do not all run the image of the last committed deployment. After a failed deployment the last committed one is started only if every failure since then is proven to have ended before migration; otherwise the reason is `failed_deployment_reached_migration` or `failed_deployment_stage_unproven`. Failures recorded before this rule existed have no stage, so they count as unproven. So does a deployment with an unknown outcome, until a later one is committed. A held channel lock, an unhealthy service or an unexpected error is retried for 15 minutes first. An unexpected error names its phase: `reservation_failed`, `journal_failed`, `census_failed`, `secret_read_failed`, `password_write_failed`, `container_start_failed` or `health_failed`. Read the reason with `journalctl -t yggdrasil-channel-boot`; resolve the deployment, not the symptom. Do not create the password file by hand.
- A boot start that gets **no answer from the supervisor** is retried every 10 seconds for 3 minutes, each time in a fresh process (#7141). If that does not help, the reason is `start_not_admitted`: one journal line, and one alert that the supervisor pushes even while the reservation is refused. The line `boot alert could not be requested` means that the supervisor was unreachable too, so **no alert was sent** from this path; on PROD the separate host probe still reports the outage. A supervisor restart also reruns the boot unit, so this alert can arrive while the channel is running: check the containers first. Hosts get this behavior with their next source installation. Do not begin a source installation while `systemctl is-active yggdrasil-channel-boot-<channel>` answers `activating`: the installer refuses while the boot client is running.
- The first real reboot of DEV (2026-12-14) did **not** start the channel: its last deployment had failed, and the reservation hid that reason as `start_failed`. After the repair, real reboots on 2026-12-17 of DEV and then TEST proved the start: every service was healthy within 41 and 60 seconds, in the same containers and with no deploy (#6784). The refusal and its alert are proven only by tests, not by a real reboot.
- **TEST** is also not set to start with the host (`onboot: 0`).
- **DEV remote MCP** does not start at boot. Restore it by hand: a deploy only carries over remote services that are already running.
- **PROD** gets `yggdrasil-channel-boot-prod.service` with its first committed deploy from a source that contains it (#6843), under the same rules. Until then PROD runs its old source with `restart: unless-stopped` and no boot unit. The BWS overlay sets `restart: 'no'`, so after the promotion the boot unit is the only thing that brings PROD back. Plan one real PROD reboot after the promotion, with the owner's go-ahead, and check that the unit ended `active (exited)` and that every service is healthy. Unlike DEV and TEST, no new main candidate reaches PROD by itself: a refused PROD start stays down until someone deploys.
- If the boot start is refused, or the installed supervisor has no channel boot, the channel stays down until a **new** main candidate is deployed; the controller does not replay a failed one. Before a planned reboot, check that such a candidate is ready.

## Guest capacity

TARS has 12 cores. On 2026-12-11 the owner approved raising DEV (VM 100) from 2 to 4 cores, the same as PROD; TEST (VM 104) has 2. The reason: the database tests that follow a DEV deploy did not pass on 2 cores. A rerun hit the 120-second limit per test, and the timed-out test passes when it gets more time. The log of the deploy's own run is not kept, so lack of CPU is the likely cause, not a proven one.

A change of cores takes effect only after a full stop and start of the guest, not after a reboot from inside it.

## Storage

All guests share one thin pool, `pve/data`. If it fills, **every** guest pauses, PROD included. That happened on 2026-12-08 (#6736).

**Capacity policy**

- The virtual disks add up to about 410 GiB on a pool of 365 GiB, and the volume group has no free space. This overcommit is accepted while the pool stays below 80 %. On 2026-12-31 it was at 62 %.
- Do not create or enlarge a virtual disk while the sum exceeds the pool, unless capacity is added first. Changing disk sizes or adding capacity is the owner's decision.
- Delete a snapshot when the change it protected is verified, and within 14 days at the latest. A snapshot keeps old blocks, so the pool grows with every write. On 2026-12-31 no guest had one.
- Keep no unused application images. Automatic DEV and TEST deploys delete them themselves; see `docs/deployment/DEPLOYMENT_AND_ENVIRONMENTS.md :: Image cleanup after a DEV or TEST deploy`. After a manual or PROD deploy, delete them by hand.

**Trim**

Freed blocks return to the pool only if the disk passes discard through and the guest trims. Every guest disk has `discard=on`, and each guest runs `fstrim.timer` weekly. A new guest needs both. Checked 2026-12-31: active timers on DEV (100), PROD (101), bob-1 (102), 103, TEST (104) and 105, with completed runs on 2026-12-28 on 100, 101, 102 and 104. VM 106 has no guest agent, so its timer could not be read from TARS; it uses about 11 % of its 40 GiB.

**When the storage alert comes**

1. On TARS, `lvs pve` shows which disk has grown, and `qm listsnapshot <id>` shows old snapshots.
2. Delete unused images in the guest, then run `fstrim -a` there. The pool falls only after the trim.
3. Deleting a snapshot is permanent and needs the owner's yes.
4. If guests are already paused with `io-error`, free space first, then resume PROD before the others.

## Network access

The channel SSH key is accepted only from listed source addresses. Reach every guest through its alias (`ygg-dev`, `ygg-test`, `ygg-prod`), which uses the tailnet. Do not hardcode local-network addresses: the control Mac's address is assigned and can change.

When an alias changes, check every consumer: the nightly PROD backup, the UI tunnels and the deploy controller. `Permission denied (publickey)` from a script that used to work usually means that it is using a local-network route.

The UI tunnels store their route when installed. After an alias change, disable and reinstall them with `yggdrasil-infra/client/ui-tunnel.py`.

## Backups

TARS has no VM backup job. The nightly job on the control Mac (`local.prod-pgdump`, 03:30 local time) copies PROD to the external disk `/Volumes/T7`. Each night it first dumps the database, then copies the vault and the instance state. If either step fails, the night's status is `FAIL`, and the backup watcher alerts. The job and its watcher are described in `docs/OPERATIONS.md :: Prod backup watcher (stale or failed nightly dump)`.

Inventory of PROD data (2026-12-17):

| Data on PROD | Size | Covered by | Can it be rebuilt? |
| --- | --- | --- | --- |
| Vault (`/srv/ygg-prod/vault`) | 117 files, 3.5 MB | Nightly archive in `T7/prod-vault-backups`, checked against a SHA-256 manifest from PROD; newest 14 kept | No. This is the user's own data. |
| Database (`pkm-prod-db-1`) | 44 rows | Nightly dump in `T7/prod-db-backups`; newest 14 kept | Partly. Rows are derived or operational, but restore from the dump. |
| Instance state (volume `pkm-prod_instance-state`) | 6 files (vault registry) | Same nightly archive as the vault, under `instance-state/` | Yes, by a new deploy, but the archive saves the step. |
| Application checkout and venv (`/srv/ygg-prod/app`, `/srv/ygg-prod/venv`) | — | Not copied | Yes, from git and a deploy. |
| Deployment state and credentials (`/srv/ygg-prod/state`, `/srv/ygg-prod/credentials`) | about 50 small files | Not copied | Assumed to be re-issued by a deploy; not tested. They hold secrets and should not sit on an unencrypted external disk. |

Limits: there is one copy, on one unencrypted disk beside the control Mac. It is not off-site. A fire or theft that takes the Mac takes the backups too.

Restore proof: on 2026-12-16 a nightly dump was restored into a throwaway database with every table and the live schema revision (#6786). To restore the vault, extract an archive and check it with `shasum -a 256 -c` against the manifest beside it.

After an outage, confirm that the status file says `OK` and that the newest dump lists its tables with `pg_restore -l`.

## Alerts

| Condition | Alerted today |
| --- | --- |
| PROD unhealthy | Yes, by the host probe on PROD |
| PROD backup stale or failed, database or vault | Yes, by the backup watcher on the control Mac; a standing failure repeats daily |
| Storage pool filling | Yes, by an hourly probe on the control Mac (`com.yggdrasil.tars-pool-probe`): warning at 80 %, critical at 90 %, for data or metadata. It also alerts when the pool could not be read three times in a row, and repeats daily |
| Guest kernel crash or overdue reboot | No (#6787) |
| DEV→TEST chain stopped | GitHub Issue #6238 only |

The storage probe is `ops/host-setup/mac-mini/tars_pool_probe.py`. It only reads `lvs` over SSH, installs nothing on TARS and alerts through the same notification topic as the PROD probes. Install or update it with `TARS_SSH_HOST=<ssh alias> ops/host-setup/mac-mini/install_tars_pool_probe.sh`. To test the alert, run the installed `~/bin/tars_pool_probe.py` once with `TARS_POOL_WARN_PERCENT=1` and its own `TARS_POOL_PROBE_STATE_FILE`.

## After every incident

Fixing the trigger is not enough to close an incident. Also answer, in the incident's Issue:

1. Which shared weakness above let it become an outage? Add a row if it is a new one.
2. What should have alerted, and did it?
3. What else depends on the thing that changed?

## Native channel host configuration

The BWS supervisor uses the root-owned `/etc/yggdrasil/bws-deploy/<channel>.json`
configuration. Set `runtime_env_file` to the absolute, regular generated channel runtime
environment file. The worker binds `WATCHER_RUNTIME_ENV_FILE` to this file and supplies
credential-free `DATABASE_URL` and `DB_DSN`; the database password remains in the
separate BWS file-credential path. If the runtime file sets its own
`WATCHER_RUNTIME_ENV_FILE`, write an absolute path without variables. PROD admission
refuses a relative value (`watcher_runtime_env_invalid`), because the owner inventory
would resolve it against the tooling root, not the checkout it was written for. Every
file in that chain must exist. `scripts/export_runtime_env.sh` writes the absolute path
even for a relative `RUNTIME_ENV_PATH`. Remove password-bearing connection strings and
libpq credential overrides from both the runtime file and channel pin.

For PROD, configure `INSTANCE_OWNERSHIP_HOST_STATE_DIR` in the channel service's
systemd drop-in to the established host-global ownership directory. Use the existing
runtime UID/GID and private directory and files. If the override is absent, the
worker derives the existing canonical directory from the configured runtime UID and
XDG state root. Admission requires the existing ledger and key and refuses a missing
or unsafe path before binding a deployment operation. Never initialize a replacement
ledger to resolve this refusal. Restore the original authority through the governed
host recovery procedure.

Install the supervisor runtime with `scripts/install_bws_deploy_runtime.sh`. Its
`requirements-bws-deploy.txt` pins jsonschema, referencing, httpx and requests.
The installer checks the installed versions and imports before publishing the launcher;
the worker repeats the check before deployment effects. A unit test fails when code on
the companion smoke path, including fixture setup, imports a distribution that this
file does not pin. Provision the channel config
and service drop-in through the authorized host configuration process. Restart the
supervisor only in an authorized window with no deployment in flight.

A new tooling root must retain the channel's current and previous deploy pins,
any migration-pending marker, and the latest deployment receipt from the original
root. Preserve their bytes and permissions using the authorized host transfer
procedure. The PROD worker refuses a missing or inconsistent current pin and receipt. An interrupted
deploy may retain an advanced current pin. A same-target retry requires the previous pin
to match the last-good receipt and any pending migration marker to match that lineage.
Never substitute the repository's initial pin or fabricate a receipt. A refusal is
reported in the native journal with a bounded reason and no connection values.

### Adopting the shared PROD source installer

**Live qualification and adoption are pending.** The #7061 rehearsals cover the
protected #7059 launcher and admission reader, a subsequent upgrade on the common
generation, and interrupted operations. They use temporary files, synthetic release
evidence and simulated processes, systemd, Docker and transport. They establish no
host identity, installed version, live recovery capability or release permission.
The separate tooling procedure used for #7049 does not qualify this installer.

Before requesting an installation, complete these checks in a separately authorized
host qualification window. Stop on any missing or changed proof.

1. Identify the host, PROD configuration, registered interpreter, fixed launcher
   and running unit. Verify the pair of launcher and admission reader against the
   accepted #7032, #7059 or #7087 generation, or verify the common generation against
   the approved candidate. Check the startup reservation and no-write stop hook.
   An older or mixed bootstrap needs independent qualification. Do not patch it
   in place to pass admission.
2. Prove the existing ownership directory, ledger and key under the runtime
   UID/GID. With an explicit override, require the same absolute path in the
   installer environment, loaded service and protected PROD instance drop-in.
   Check the [retained service profile](../deployment/DEPLOYMENT_AND_ENVIRONMENTS.md#native-source-preflight-and-recovery)
   including PATH, file identities and pending reload state. Preserve the unit,
   credentials, database inputs and runtime files. Check the pinned dependencies
   and the credential-free database selectors above.
3. Match the terminal journal and bound request to the channel. Verify the
   current pin against the last-good receipt and, for a committed deployment,
   the journal revision and digest. Preserve the previous pin and any pending
   marker. Resolve an advanced pin through deployment recovery first. Check
   writer and container identities, no active installation or deploy, and a
   maintenance window excluding other administrators and manager reloads.
4. Verify a clean exact candidate checkout C and already cached immutable image
   D whose OCI revision is C. Verify [production release approval](../RELEASE_CHANNELS/README.md#repository-promotion-support-and-live-acceptance)
   independently, including green TEST for C/D, signed functional PASS, the
   approved plan, migration decisions and its protected stable merge. A missing
   image stops this procedure. The installer cannot pull it.
5. Check backup space, access and the recovery procedure before authorizing a
   stop. Obtain an explicit installation decision for this host, window, C/D,
   new operation UUID and unused bundle name. Use the private
   `prod.source-qualification.json` and `prod.source-installation.json` records
   specified by the deployment owner. Release approval alone cannot authorize
   service replacement. Installation does not deploy the application.

Only in the approved installation window, use the fixed interpreter and the exact
candidate's `scripts/postgres_deploy_service.py rpc prod`. Supply the action
`source-installation`, `operation_id`, `candidate_sha`, `image_digest` and
`bundle_name` on standard input. The transaction saves each affected original
and mode in a private bundle under `/var/lib/yggdrasil/bws-deploy-convergence`
before staging the launcher and stopping the old supervisor. It changes only
the approved source targets, including the base and PROD Compose files. It
preserves the other overlays, runtime settings, authority and deployment pins.

### Reading the result and recovering

Verify the private operation receipt against the original request and owner.
Where a backup was created, match the manifest digest to the receipt and verify
the original bytes and modes against the manifest. Report only the operation
identifier, status and finite refusal reason. Keep paths, configuration,
credentials, records and raw outputs private.

- **Installed** requires `installed`, a matching final service profile and
  generation, unchanged writers and retained inputs, archived owner and retired
  deployment lock. Verify launcher and deploy entrypoint mode 0755, readers and
  Compose files 0644 and original root ownership. Deployment still needs its own
  release checks and authorization.
- **Refused** before backup or stop means no service transition was accepted.
  Verify the original generation and any staged launcher restoration. Investigate
  the [finite refusal](../OPERATIONS.md#bws-source-installation-refusal-diagnostics)
  and require a fresh decision for any new attempt.
- **Interrupted replacement** permits rollback only through the original live
  file handle and verified backup. A verified common-generation restart can
  yield `compensated_restored`. A different restored PROD launcher stays
  stopped. For `compensated_stopped`, `unknown`, unresolved ownership or
  inconsistent evidence, retain the locks and bundle, keep the service stopped
  if stopped and escalate to separately authorized host recovery. Never delete
  an owner, initialize a new ledger, copy files over drift or force a restart.
- **Lost response** requires `source-installation-reconcile` from the exact
  candidate with all four original identifiers unchanged. This may finish
  retiring a proven terminal owner. It cannot repeat replacement or startup.
  A missing receipt or uncertain stop remains unresolved. Preserve all evidence
  and stop. Never replay the original request.
