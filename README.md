# misp-log-forwarder

A container image for MISP running in **Azure Container Apps**. It reads new rows from MISP's audit log tables
(`logs` and `audit_logs`), prints each one to stdout as a JSON line, and deletes forwarded rows older than a
retention period. Azure collects stdout into the **`ContainerAppConsoleLogs`** table of the Log Analytics
workspace, so MISP's audit trail ends up there, next to the logs of the MISP container itself.

It runs either as a scheduled **Container Apps job** (one pass, then exit) or as a small **Container App** that
polls every few seconds ([continuous mode](#continuous-mode)).

## Why

MISP keeps its audit trail in the database. Its own way of sending entries elsewhere is syslog (`Security.syslog`),
which hands them to a local syslog daemon through the `/dev/log` socket. In a container that is fragile:

- The container must run a syslog daemon, and something must copy its output to the console.
- Recent [misp-docker](https://github.com/MISP/misp-docker) images run as a non-root user. A non-root process
  cannot create `/dev/log`, so syslog messages are silently dropped.
- `Security.syslog_to_stderr` only helps for some processes: PHP-FPM discards worker stderr by default, and
  background jobs run as child processes whose stderr MISP captures. Entries written by jobs (publishing,
  synchronisation, feed fetches, scheduled tasks) never reach the console.

The database, on the other hand, receives every entry, whatever process wrote it. This job reads it there.
It needs no change to the MISP image, its entrypoint or its configuration files, and no volume. It also keeps
the log tables small: rows are deleted after a retention period, but only once they have been printed.

## What it does

Each run, for each configured table (`LOG_TABLES`):

1. Takes a MySQL lock (`GET_LOCK`), so overlapping runs never forward the same rows. A run that finds the lock
   taken logs `already_running` and exits with `0`.
2. Reads its saved position (the highest id it has forwarded) from its own state table.
3. Prints rows that were missing earlier and have appeared since (see [Gaps](#gaps)).
4. Prints every row with a higher id, in id order, in batches of `BATCH_SIZE`, at most `MAX_ROWS_PER_RUN` rows
   per table (the rest follows in the next run).
5. Saves the new position.
6. Deletes rows that **have been printed** (id at or below the position, not an open gap) and are older than
   `RETENTION_MINUTES`, in chunks of 5000.
7. Logs one `summary` line and exits:

| Exit code | Meaning |
|---|---|
| `0` | Success (including "nothing new", and "another run is active") |
| `1` | A table failed (the other table is still processed) |
| `2` | Configuration error, database unreachable, or the state table cannot be created |

With `DRY_RUN=true` it prints no rows, saves no position and deletes nothing: the summary reports how many rows
it would forward and delete.

### Continuous mode

With `POLL_INTERVAL_SECONDS` set (e.g. `5`), the process does not exit: it repeats the steps above every
`POLL_INTERVAL_SECONDS`, so rows reach the console within seconds of being written. Differences from a single run:

- It keeps its connection and the lock between passes. If the lock is held (for example by the previous revision
  while a new one starts), it logs `already_running` once and waits for it.
- Retention deletes run at most once a minute.
- A `summary` line is logged only for a pass that failed; otherwise a `heartbeat` line every 15 minutes reports
  the passes, rows forwarded and rows deleted since the previous one.
- Connection problems are logged (`connection_error`) and retried, waiting `POLL_INTERVAL_SECONDS`, doubling up
  to 60 seconds. After a failed pass it reconnects.
- On SIGTERM (Azure stopping the replica) it finishes the current pass, logs `stopped` and exits with `0`.
- With `HEALTH_PORT` set, it serves a health endpoint for a liveness probe (see [Health endpoint](#health-endpoint)).

### Health endpoint

With `HEALTH_PORT` (continuous mode only), `GET /healthz` on that port answers:

- `200` while the loop makes progress: a pass completed, or another instance holds the lock and this one is
  waiting as a standby;
- `503` once nothing has made progress for `HEALTH_MAX_AGE_SECONDS` (default 300): the database has been
  unreachable that long, every pass fails, or the process hangs.

The body is JSON, e.g. `{"status": "ok", "state": "forwarding", "seconds_since_progress": 1.2}`. Use it for a
**liveness** probe only: a failing liveness probe restarts just this container. Do not use it for a readiness
probe when the forwarder shares a container app with other containers: a failing readiness probe marks the whole
replica unhealthy, so a database problem would take the other containers out of service too.

### Delivery guarantees

- **At least once.** The position is saved after the rows are printed. If a run is killed in between, the next
  run prints those rows again. Each row carries its `id` and `log_table`, so duplicates can be recognised.
- **Never deleted before printed.** The delete only touches ids at or below the saved position.
- **Nothing is lost when the job does not run.** Rows are only deleted by the job itself, after printing, so a
  stopped job only delays them (and the tables grow until it runs again).

### Gaps

MySQL assigns an id when a row is inserted, but the row only becomes visible when its transaction commits. MISP
writes some log entries inside long transactions (for example while updating galaxies or warninglists), so a row
with a lower id can appear after rows with higher ids have been printed. The job remembers such missing ids
("gaps") and prints the rows when they appear, for up to `GAP_TIMEOUT_MINUTES`. Ids that never appear (rolled
back transactions, ids skipped by InnoDB) are dropped after that and logged as `gaps_expired`. Open gaps are never
deleted. At most 10000 gaps are tracked per table (`gap_too_large` otherwise).

### Truncated tables

`TRUNCATE TABLE` restarts the ids at 1, so the saved position would be ahead of every new row. When the highest id
in a table is below the saved position, the job logs `table_reset` and starts again from the beginning of the
table. Rows written between a truncate and the next run can still be missed if their ids already exceed the old
position, so do not truncate the log tables while this job runs. Deleting rows is harmless: it does not
restart the ids.

## Output

Every forwarded row is one JSON object on its own line: `timestamp` and `level`, then MISP's column names and
values, then `log_table`. A row of `logs`:

```json
{"timestamp": "2026-12-08T17:19:41Z", "level": "INFO", "id": 10247, "title": "Event (8): published.", "created": "2026-12-08 17:19:41", "model": "Event", "model_id": 8, "action": "publish", "user_id": 1, "change": "published () => (1)", "email": "admin@example.org", "org": "ORGNAME", "description": "Event (8): published.", "ip": "192.0.2.10", "log_table": "logs"}
```

- `timestamp`: when MISP wrote the entry (`created`, as ISO 8601 UTC). Use it instead of `TimeGenerated`, which
  is when the line was printed: a scheduled job prints everything since its previous run at once, with nearly the
  same `TimeGenerated`.
- `level`: the severity MISP itself uses when it writes the entry to syslog: `ERROR` for the action `error`,
  `WARNING` for `warning`, `login_fail`, `auth_fail`, `change_pw` and `version_warning`, `INFO` for everything
  else.

These are the same fields MISP sends to syslog with `Security.syslog_json_format` (plus `id`, without
`request_is_rest`, which is not stored). Rows of `audit_logs` (written when `MISP.log_new_audit` is on) carry that
table's columns; `ip` is converted from its packed binary form to text and `change` is decoded to a JSON object
(also when MISP compresses it with `MISP.log_new_audit_compress`).

`created` is stored without a time zone, as a wall-clock time in MISP's own time zone (the `TZ` of the misp-core
container; UTC by default). Set `MISP_TIMEZONE` to the same zone: the job uses it to convert `created` to UTC for
`timestamp`, and to compute the retention cutoff. `created` itself is printed unchanged. With a zone that has
daylight saving time, the hour repeated when clocks go back is ambiguous in `created`. The job reads such a time as
the latest of its two possible instants that is not after the run, which is right for rows forwarded within an
hour of being written; a row from the first pass forwarded later (after an outage) gets a `timestamp` an hour late.
Rows from that hour can also be deleted up to an hour early or late (only rows already forwarded are ever deleted).
UTC avoids all of this.

The job's own messages are JSON objects too, with `timestamp`, `level` and `event` (see [Job logs](#job-logs)). A
line with `log_table` is a MISP log row; a line with `event` is a message of the job.

## Requirements

### MISP settings

- `MISP.log_skip_db_logs_completely` must be **off** (the default): with it on, MISP writes nothing to the
  database for this job to read.
- `MISP.log_new_audit` decides which table MISP writes to (`audit_logs` when on, `logs` when off). Forward the one
  in use, or both (the default).
- `Security.syslog` can be turned off: this job replaces it.

### Database user

The job connects to MySQL directly (MISP has no API for deleting log entries). Create a dedicated user with only
these privileges (replace `misp` if your MISP database has another name):

```sql
CREATE DATABASE IF NOT EXISTS misp_log_forwarder;
CREATE USER 'log_forwarder'@'%' IDENTIFIED BY '<a long random password>';
GRANT SELECT, DELETE ON misp.logs TO 'log_forwarder'@'%';
GRANT SELECT, DELETE ON misp.audit_logs TO 'log_forwarder'@'%';
GRANT SELECT, INSERT, UPDATE, CREATE ON misp_log_forwarder.* TO 'log_forwarder'@'%';
```

The job keeps its state (position and open gaps per table) in the table `forwarder_state` of its own schema
(`STATE_DATABASE`, created above; the job creates the table on its first run). MISP's own schema is not changed.
If the state is lost, the next run prints every row still in the tables again.

On Azure Database for MySQL Flexible Server, create the database and user with the server's admin account, for
example from Azure Cloud Shell. TLS is required by default and works with the default `MYSQL_TLS=verify`: the
image trusts the public root certificates the server's certificate chains to.

## Configuration

Environment variables only. All values are validated at startup; any problem exits with code `2` and a
`config_error` log line naming the variable.

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `MYSQL_HOST` | yes | | Server name, e.g. `<server>.mysql.database.azure.com` |
| `MYSQL_USER` | yes | | The job's database user |
| `MYSQL_PASSWORD` | yes | | Its password. Never logged, and masked if it appears in any output line |
| `MYSQL_PORT` | no | `3306` | |
| `MYSQL_DATABASE` | no | `misp` | MISP's database |
| `MYSQL_TLS` | no | `verify` | `verify` (encrypted, certificate and host name checked), `required` (encrypted, not checked) or `disabled`. Anything but `verify` is for testing only |
| `MYSQL_CONNECT_TIMEOUT` | no | `30` | Seconds |
| `STATE_DATABASE` | no | `misp_log_forwarder` | The job's own schema; must differ from `MYSQL_DATABASE` |
| `LOG_TABLES` | no | `logs,audit_logs` | Tables to forward, from these two |
| `RETENTION_MINUTES` | no | `120` | Forwarded rows older than this are deleted. `0`: delete as soon as forwarded |
| `MISP_TIMEZONE` | no | `UTC` | The time zone MISP writes `created` in: the misp-core container's `TZ`, e.g. `America/New_York` (see [Output](#output)) |
| `GAP_TIMEOUT_MINUTES` | no | `60` | How long to wait for a missing id (see [Gaps](#gaps)) |
| `BATCH_SIZE` | no | `1000` | Rows per query (1–10000) |
| `MAX_ROWS_PER_RUN` | no | `100000` | Per table and run; at least `BATCH_SIZE` |
| `DRY_RUN` | no | `false` | `true`: count only, print no rows, change nothing |
| `POLL_INTERVAL_SECONDS` | no | `0` | `0`: one pass, then exit (scheduled job). `1`–`3600`: [continuous mode](#continuous-mode) |
| `HEALTH_PORT` | no | `0` | Continuous mode: serve `GET /healthz` on this port (`0`: off). See [Health endpoint](#health-endpoint) |
| `HEALTH_MAX_AGE_SECONDS` | no | `300` | `/healthz` answers 503 after this long without progress; at least twice `POLL_INTERVAL_SECONDS` |
| `LOG_FORMAT` | no | `json` | Format of the job's own messages: `json` or `text`. Forwarded rows are always JSON |

Booleans accept `true/false`, `1/0`, `yes/no`, `on/off` (any case). An empty variable means the default.

## Job logs

| `event` | Level | Fields |
|---|---|---|
| `start` | INFO | `version` and `revision` (from the image build: the git tag and commit), host, databases, tables, settings (never the password) |
| `connected` | INFO | `mysql_version` |
| `summary` | INFO, or ERROR if exit code ≠ 0 (continuous mode: only for failed passes, as ERROR) | `forwarded`, `deleted`, `dry_run`, `duration_seconds`, and per table: `forwarded`, `gaps_filled`, `gaps_open`, `gaps_expired`, `deleted`, `last_id`, `backlog`, `reset`, `error` |
| `already_running` | WARNING | another run holds the lock |
| `health_endpoint` | INFO | continuous mode with `HEALTH_PORT`: `port`, `path` |
| `heartbeat` | INFO | continuous mode, every 15 minutes: `cycles`, `forwarded`, `deleted`, `failed_cycles`, `last_ids` |
| `stopped` | INFO | continuous mode, on SIGTERM: totals since the last heartbeat |
| `backlog` | WARNING | `MAX_ROWS_PER_RUN` reached for a table |
| `table_reset` | WARNING | `position`, `max_id`: the table was truncated |
| `gap_too_large` | WARNING | `first_id`, `last_id`, `tracked` |
| `gaps_expired` | INFO | `count`, `ids` (first 20) |
| `tls_verification_disabled` | WARNING | `MYSQL_TLS` is not `verify` |
| `config_error`, `connection_error`, `state_error`, `table_failed` | ERROR | `error` |

Example summary:

```json
{"timestamp": "2026-12-08T18:02:01.512Z", "level": "INFO", "event": "summary", "tables": {"logs": {"forwarded": 42, "gaps_filled": 0, "gaps_open": 0, "gaps_expired": 0, "deleted": 37, "last_id": 10291, "backlog": false, "reset": false, "error": null}, "audit_logs": {"forwarded": 0, "gaps_filled": 0, "gaps_open": 0, "gaps_expired": 0, "deleted": 0, "last_id": 0, "backlog": false, "reset": false, "error": null}}, "forwarded": 42, "deleted": 37, "dry_run": false, "duration_seconds": 0.311}
```

## Running locally

```bash
docker run --rm \
  -e MYSQL_HOST=db.example.org \
  -e MYSQL_USER=log_forwarder \
  -e MYSQL_PASSWORD \
  -e DRY_RUN=true \
  ghcr.io/kkawkk/misp-log-forwarder:<tag>
```

`-e MYSQL_PASSWORD` without a value takes the password from your environment, so it does not end up in your shell
history.

## Deploying as a scheduled Container Apps job (portal)

1. **Container App Jobs → Create.**
   - Resource group and region of MISP; **Container Apps environment: the same one as MISP**.
   - Trigger type **Schedule**, cron expression e.g. `* * * * *` (every minute, the shortest interval; Azure
     evaluates cron in UTC). Rows reach the console up to one interval after MISP wrote them; their
     `timestamp` stays exact. For lower latency, use [continuous mode](#deploying-in-continuous-mode-portal).
   - Settings: **replica timeout 600** seconds, **retry limit 0**, **parallelism 1**, **replica completion
     count 1**. No retries: the next scheduled run picks up where the last one stopped.
2. **Container.**
   - Image source *Docker Hub or other registries*; image `ghcr.io/kkawkk/misp-log-forwarder:<pinned tag>`
     (see [Pinning](#pinning)).
   - If the GHCR package is private: registry login server `ghcr.io`, user name your GitHub user, password a
     GitHub token (classic PAT) with only **`read:packages`**. If the package is public, leave this empty.
   - CPU **0.25**, memory **0.5 Gi**. No command or argument override.
3. **Secret.** After creating the job: job → **Settings → Secrets → Add**, e.g. name `mysql-password`, value the
   database user's password (or a Key Vault reference).
4. **Environment variables** (job → Containers → Edit and deploy → the container → Environment variables):
   - `MYSQL_HOST` = `<server>.mysql.database.azure.com`, source *Manual entry*
   - `MYSQL_USER` = `log_forwarder`
   - `MYSQL_PASSWORD`, source **Reference a secret** → `mysql-password`
   - `DRY_RUN` = `true` for the first run; other variables only if you need non-default values.
5. **Network access to the database.** The job's outgoing traffic comes from the Container Apps environment. The
   MySQL server must accept it: with public access, allow the environment's outbound IP address (or Azure
   services) in the server's firewall rules; with private access, the environment must be in a virtual network
   that reaches the server. Otherwise the job exits with `connection_error` (code 2).
6. **Test.** Job → **Run now** with `DRY_RUN=true`. Check **Execution history** (status *Succeeded*) and the
   summary in the console logs. Then set `DRY_RUN=false` and let the schedule run.

## Deploying in continuous mode (portal)

A **Container App** (not a job: a job's execution is stopped at its replica timeout), with one replica and no
ingress:

1. **Container Apps → Create.** Resource group and region of MISP; **Container Apps environment: the same one as
   MISP**.
2. **Container.** Image as for the job (step 2 above), CPU **0.25**, memory **0.5 Gi**, no command override.
   Environment variables as for the job (steps 3 and 4 above), plus `POLL_INTERVAL_SECONDS` = `5` and
   `HEALTH_PORT` = `8642`.
3. **Ingress: disabled.** Nothing outside the app needs to reach it; the probe below works without ingress.
4. **Health probe** (container → **Health probes**):
   - **Liveness**: enabled, transport **HTTP**, path `/healthz`, port `8642`, initial delay `10` s, period
     `30` s, timeout `5` s, failure threshold `3`.
   - **Readiness**: optional while the forwarder is the only container of the app (same settings as liveness).
     Leave it off if the forwarder shares an app with other containers (see [Health endpoint](#health-endpoint)).
   - **Startup**: off (the endpoint answers within a second of the container starting).

   With these values, Azure restarts the container about `HEALTH_MAX_AGE_SECONDS` (300 s) plus up to 3 × 30 s after
   it stops making progress.
5. After creating it: **Application → Scale**: min replicas **1**, max replicas **1**, no scale rules.
   **Revision mode: single.**
6. Network access to the database as for the job (step 5 above).
7. **Test** (see [Testing the probe](#testing-the-probe)).

### Testing the probe

1. **The endpoint answers.** App → **Monitoring → Console** → the forwarder container → `/bin/sh`, then:

   ```sh
   python -c "import urllib.request as u; r = u.urlopen('http://127.0.0.1:8642/healthz'); print(r.status, r.read().decode())"
   ```

   Expected: `200 {"status": "ok", "state": "forwarding", ...}` (`waiting_for_lock` on a standby replica). A
   connection error means `HEALTH_PORT` is not set or differs from the probe's port.
2. **Azure sees it healthy.** App → **Revisions and replicas** → the active revision → **Replicas**: the forwarder
   container is *Running*, its **restart count** stays at `0` over the next minutes, and the replica's events show
   no failed liveness probes. In Log Analytics:

   ```kusto
   ContainerAppSystemLogs
   | where ContainerAppName == "<name>"
   | where Log has_any ("probe", "Probe") or Reason has_any ("Probe", "BackOff", "Restart")
   | project TimeGenerated, Reason, Log
   | order by TimeGenerated desc
   ```

   (or `ContainerAppSystemLogs_CL` with `ContainerAppName_s`, `Reason_s`, `Log_s`).
3. **A broken forwarder is restarted** (optional; on a test app, since changing a variable creates a new
   revision and restarts every container of the app). Deploy a revision with `MYSQL_HOST` set to a name that does
   not resolve and `HEALTH_MAX_AGE_SECONDS` = `60`. The console logs show `connection_error` lines; after about
   1.5 to 3 minutes the restart count of the forwarder container goes up. Restore the variables afterwards.

A **TCP** liveness probe on a port that another container of the same app listens on (for example the ingress
target port) always succeeds, because containers of a replica share the network: it checks the other container,
not the forwarder. Check that the probe's transport is HTTP and its port is `HEALTH_PORT`.

### As an extra container in an existing container app

The forwarder can also run as an additional container in another container app, for example the one running
MISP, with the same environment variables and `POLL_INTERVAL_SECONDS` = `5`. If that app has ingress enabled, the
portal requires a liveness probe on every container. Since probes can only be HTTP or TCP, enable the
[health endpoint](#health-endpoint) and probe it:

- Environment variable `HEALTH_PORT` = a port no other container of the app uses (containers of a replica share
  the network), e.g. `8642`.
- **Liveness probe** as in step 4 above: HTTP, path `/healthz`, port `HEALTH_PORT`. The portal pre-fills the
  ingress target port; change it, otherwise the probe checks the other container (see
  [Testing the probe](#testing-the-probe)).
- **No readiness probe** on this container (see [Health endpoint](#health-endpoint)). If the portal adds one, point
  it at the same endpoint only if you accept that a long database outage also marks the other containers unready.
- Test as in [Testing the probe](#testing-the-probe).

Each replica of the app runs a forwarder; the lock keeps one of them active and the others waiting (and healthy).

### Revisions and restarts

When a new revision starts, the old and new replica run side by side for a moment; the lock keeps the new one
waiting until the old one has stopped. If the process crashes, Azure restarts it, and it continues from its saved
position. In Log Analytics, its lines carry `ContainerAppName` instead of `ContainerJobName`.

## Querying in Log Analytics

Replace `<name>` with the job's or container app's name. Depending on the workspace, the table may be
`ContainerAppConsoleLogs_CL` with the columns `Log_s`, `ContainerJobName_s` and `ContainerAppName_s`.

MISP log rows, by the time MISP wrote them:

```kusto
ContainerAppConsoleLogs
| where ContainerJobName == "<name>" or ContainerAppName == "<name>"
| extend e = parse_json(Log)
| where isnotempty(e.log_table)
| extend Time = todatetime(e.timestamp)
| project Time, level = tostring(e.level), action = tostring(e.action), model = tostring(e.model),
          model_id = toint(e.model_id), title = tostring(e.title), email = tostring(e.email), org = tostring(e.org),
          ip = tostring(e.ip), change = tostring(e.change), id = tolong(e.id), log_table = tostring(e.log_table)
| order by Time asc, id asc
```

Errors and warnings MISP logged (failed logins, failed authentication, errors): add
`| where level in ("WARNING", "ERROR")`. Count them per hour by the time they happened:

```kusto
ContainerAppConsoleLogs
| where ContainerJobName == "<name>" or ContainerAppName == "<name>"
| extend e = parse_json(Log)
| where isnotempty(e.log_table) and e.level in ("WARNING", "ERROR")
| summarize count() by bin(todatetime(e.timestamp), 1h), action = tostring(e.action)
```

Problems of the forwarder itself:

```kusto
ContainerAppConsoleLogs
| where ContainerJobName == "<name>" or ContainerAppName == "<name>"
| extend e = parse_json(Log)
| where isnotempty(e.event) and e.level in ("WARNING", "ERROR")
| project TimeGenerated, event = tostring(e.event), level = tostring(e.level), detail = Log
| order by TimeGenerated desc
```

Alert on forwarder lines with `level == "ERROR"`, and on `summary` (scheduled job) or `heartbeat` (continuous mode)
lines that stop appearing.

## Pinning

Always deploy a **specific SHA or semver tag** (`ghcr.io/kkawkk/misp-log-forwarder:1.0.0` or `:sha-1a2b3c4`),
never `latest`. `latest` follows the main branch: a merged change, or a Dependabot update, would otherwise reach
your database at the next scheduled run, untested. Upgrade by changing the tag on the job.

### Verifying the image

Every pushed image carries a signed build provenance attestation: it names the repository, workflow and commit
that built that digest, and is signed with the workflow's GitHub identity (Sigstore). Before you deploy a new
tag, check it and deploy the digest it reports, so the job runs exactly the image you checked:

```bash
img=ghcr.io/kkawkk/misp-log-forwarder
digest=$(docker buildx imagetools inspect "${img}:1.0.0" --format '{{json .Manifest.Digest}}' | tr -d '"')
gh attestation verify "oci://${img}@${digest}" --repo kkawkk/misp-log-forwarder \
  --signer-workflow kkawkk/misp-log-forwarder/.github/workflows/build.yml
# then set the job's image to ${img}@${digest}
```

The check fails for an image that was not built by this repository's CI, for example one pushed with a leaked
registry token. Container Apps does not verify signatures itself, so this check belongs in your deployment
procedure or pipeline.

## Development

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest
docker build -t misp-log-forwarder:dev .
```

Layout:

```
forwarder/__main__.py    entry point: configuration, connection, lock, exit codes
forwarder/config.py      environment variables and validation
forwarder/runner.py      forward / gap tracking / retention, per table
forwarder/state.py       position and open gaps of a table
forwarder/rows.py        database row -> JSON object (audit_logs ip and change decoding)
forwarder/db.py          MySQL queries (PyMySQL)
forwarder/health.py      optional /healthz endpoint for continuous mode
forwarder/log.py         JSON / text logging to stdout, password masking
tests/                   pytest, the database replaced by a fake (no network)
```

The MISP tables are read as MISP 2.5 defines them (`INSTALL/MYSQL.sql`): `logs` and `audit_logs`, each with an
auto-increment `id` and a `created` datetime. All other columns are passed through as they are, so columns added
by later MISP versions appear in the output without a change to this job.

### CI

The image has no shell, BusyBox tools or `apk`: the Dockerfile removes them, with `apk` itself so that
scanners still see the remaining packages. `docker exec` into the container therefore has nothing to run; use
the job logs, or `docker run --entrypoint python` for a look inside a local build.

- `.github/workflows/build.yml`: ruff and pytest, then build the image, smoke-test it, and scan it with Trivy
  (fails on fixable CRITICAL findings). It pushes to `ghcr.io/kkawkk/misp-log-forwarder` only on `main` and
  `v*` tags, never for pull requests, with an SBOM and a signed provenance attestation (see
  [Verifying the image](#verifying-the-image)). Tags: `sha-<short sha>` always, `latest` on main, `1.2.3` on tag `v1.2.3`.
- `.github/workflows/security-scan.yml`: a weekly Trivy scan of `:latest` (and right after each main build).
  Results go to the repository's Security tab (code scanning; on private repositories this needs GitHub
  Advanced Security).
- `.github/dependabot.yml`: weekly PRs for GitHub Actions (SHA pins), the base image digest and pip pins.

To release: `git tag v1.0.0 && git push origin v1.0.0`. After the image is pushed, the `release` job creates a
GitHub Release with the image tag and digest and the PRs merged since the previous release. Then deploy that tag.
After the first push, the GHCR package is private by default (GitHub → your profile → Packages → the package →
Package settings).

## License

MIT, see [LICENSE](LICENSE).
