# TC-Backend Database Migrations

TC-Backend uses two deliberately separate schema-management paths during the
transition to explicit migrations.

## Ownership boundary

- `app/common/schema_sync.py` continues to manage legacy Table, Column, and
  Index objects that have no explicit owner marker.
- A Table, Column, or Index marked with
  `info=migration_managed_schema_info()` is owned by Alembic.
- A migration-managed Table passes ownership to its child Columns and Indexes.
- A bootstrap-owned Table remains bootstrap-creatable when it has
  migration-managed child Columns or Indexes. Startup uses an independent
  bootstrap projection that omits those children from `CREATE TABLE` DDL.
- A missing migration-managed Table remains excluded from startup DDL.
- Constraints are not covered by the current marker policy. New generated
  expressions, CHECK constraints, and PostgreSQL-specific DDL must therefore be
  written and reviewed manually in a migration revision. Bootstrap fails closed
  when a bootstrap constraint or unmarked index targets an omitted
  migration-managed Column.

Do not change ownership of an existing object without an explicit revision and
a reviewed deployment plan. Alembic must not generate drops or alterations for
bootstrap-managed legacy schema.

## Startup separation

Alembic never runs from FastAPI startup or from any worker. The existing
`initialize_database()` path remains limited to bootstrap-managed legacy
schema.

Online Alembic execution without a connection supplied by
`scripts/db_migrate.py` fails closed. Operators must not use raw online
`alembic upgrade` or `alembic stamp` commands.

## Baseline

The current graph is:

```text
base
  -> 20260831_0001 (baseline)
  -> 20260901_0002 (capture-date nullable expand)
  -> 20260901_0003 (MemoryKeeper fast Gallery index)
  -> 20260906_0004 (Plate Solve WCS JSONB)
  -> 20260909_0005 (AstroJournal master data)
  -> 20260910_0006 (multi-night framing reference)
  -> 20260914_0007 (MemoryKeeper photo category)
  -> 20260925_0008 (MemoryKeeper YEAR-only capture-date expand)
  -> 20261012_0009 (Astro Gallery general information)
  -> 20261021_0010 (Astro catalog favorites)
  -> 20261028_0011 (Equipment capture capability JSONB)
  -> 20261125_0012 (AstroJournal durable file cleanup requests)
  -> 20261125_0013 (AstroJournal Reset incoming cleanup requests)
  -> 20261203_0014 (AstroJournal external filters)
  -> 20261203_0015 (AstroJournal equipment filters)
  -> 20261203_0016 (AstroJournal capture filter snapshots)
  -> 20261205_0017 (KBL data foundation)
  -> 20261205_0018 (KBL standings recent results JSONB)
  -> 20261206_0019 (KBL device installations)
  -> 20261206_0020 (KBL push observation and outbox)
  -> 20261213_0021 (KBL 60-, 30-, and 15-minute reminder types)
  -> 20261214_0022 (BookManager catalog)
  -> 20261215_0023 (BookManager ISBN, tags, and reading records)
  -> 20261215_0024 (BookManager classification catalogs)
  -> 20261216_0025 (BookManager covers and storage cleanup)
  -> 20261217_0026 (BookManager country and KDC 6 seeds)
  -> 20261223_0027 (BookManager profile recommendations, head)
```

The baseline `upgrade()` and `downgrade()` are both no-ops. It does not create,
drop, or alter application schema. The guarded CLI classifies a database before
it permits any baseline or upgrade operation:

- `EMPTY`: the `public` schema contains no tables. Use `bootstrap-empty`,
  which also checks for existing relations in every user schema.
- `LEGACY_UNVERSIONED`: TC-Backend application tables exist,
  `public.alembic_version` does not exist, and the complete baseline
  fingerprint matches.
- `VERSIONED`: `public.alembic_version` has the expected structure and exactly
  one known revision, and the application fingerprint still matches.
- `INVALID_AMBIGUOUS`: partial/unrecognized schema, malformed version table,
  zero or multiple revision rows, unknown revision, or any fingerprint
  mismatch. Mutating migration commands fail closed in this state.

Extra columns and unrelated indexes do not by themselves invalidate a
fingerprint. This permits expand-first evolution and avoids rejecting a known
schema because of an index-name difference. The fingerprint instead requires:

- the complete snapshot of application table names registered at the baseline;
- canonical identity, service-link, upload, metadata, and change-event columns;
- MemoryKeeper file-state identity;
- AstroJournal observation and persistent Plate Solve job identity;
- stable primary keys, critical uniqueness rules, column type/length,
  nullability, timezone semantics, and service-to-FileAsset foreign keys.

These checks identify the known TC-Backend production contract without trying
to reproduce every column or index. The immutable selection and its rationale
are defined in `migrations/baseline.py`.

`20261215_0023` adds a nullable unique ISBN to the existing BookManager catalog
and creates two migration-owned tables for book tags and per-profile reading
records. Existing books keep NULL ISBNs. No rows are seeded, backfilled, or
deleted. Apply with the normal guarded Alembic upgrade before starting the new
backend. The unique constraint and nullable column are ordinary PostgreSQL DDL;
schedule the upgrade with the normal table-lock precautions. Downgrade refuses
to run if any of the new fields/tables contain data. Once in use, roll forward
instead of dropping the expansion.

`20261215_0024` adds catalog tables, nullable references, and lookup indexes.
The online, transactional backfill groups nonblank legacy category and tag
names by Python `strip().casefold()`; first values in primary-key order supply
the catalog display names. It writes only the new IDs to existing rows; original
category strings, tag names, tag keys, and book associations are not overwritten.
Blank legacy values stay unlinked. A mismatched legacy tag key aborts the
transaction for manual review rather than guessing or deleting a reference.
Original country and KDC codes are not inferred for existing books.

Stop old BookManager writers during the upgrade and switch them to the new
backend before resuming writes; older backend code would bypass catalog linking.
The migration rejects offline SQL generation because the backfill inspects rows.
It does not provide an automatic downgrade that would lose catalog state; use
roll-forward or a reviewed restore.

`20261216_0025` adds `bookmanager_book_covers` and
`bookmanager_book_cover_cleanup` without a backfill. The metadata table holds
one cover per book with a RESTRICT FK. The cleanup table has no book FK so
pending deletes remain recoverable after book deletion. Downgrade refuses
while either table holds data. Apply before starting the updated API.

`20261217_0026` adds the missing rows from 16 default original countries and
the 887 assigned three-digit KDC 6 codes. It contains no schema DDL and
works through both the ordinary upgrade and the fresh DB bootstrap path.
The immutable CSV and source/usage details are in
[migrations/data](../migrations/data/README.md). Existing country IDs,
names, activation states, sort orders, KDC names, activation flags, and book
references are preserved with conflict-ignore inserts. A conflicting
existing KDC parent aborts the migration. The write transaction uses the same
catalog advisory lock as the BookManager API. Downgrade is intentionally
refused because the new rows may be referenced or customized; roll forward
or use a reviewed restore instead. No network requests are made at migration
time.

`20261223_0027` adds the empty migration-owned `bookmanager_book_recommendations`
table. It does not infer recommendations from ratings, reading records or
reviews, and changes no existing table or row. The composite primary key
prevents duplicate recommendations; the book FK cascades only on actual book
deletion, and the profile FK is RESTRICT. Soft removal and profile deactivation
preserve recommendation rows. Downgrade is refused while any recommendation
exists. The normal guarded upgrade (including `bootstrap-empty` on a new DB)
applies the revision; apply it before using the new endpoints. The KBL schema
is unchanged and this revision is included in its compatibility allowlist.

Native local runs default to `./BookManagerData/covers`.
The NAS backend binds `/volume1/Server/BookManager/covers` into the container
at `/data/BookManager/covers`, set by `BOOKMANAGER_COVER_ROOT`. The host
folder must exist and be writable by the backend container before deployment.
The development Compose setup uses `BOOKMANAGER_COVER_HOST_PATH` with the
local directory as its default. Workers do not receive the cover mount.
This is private storage, with no static file serving.

Original bytes go to `original/`. Re-encoded JPEGs with EXIF orientation
applied and other metadata removed go to `thumb/` and `large/`. A reservation
is committed before publishing a new generation. Its deletion and the
new metadata are committed together; a failed or uncertain commit does not
cause blind removal of a potentially live cover. Old files are unlinked only
after the database commits their detachment; failed unlink attempts keep a
durable cleanup task. After verifying the database and mount, operators can
inspect or retry ready tasks using the same runtime configuration:

```text
python -m scripts.cleanup_bookmanager_covers --limit 100
python -m scripts.cleanup_bookmanager_covers --limit 100 --execute
```

Unfinished publication reservations become eligible after 15 minutes.
Normal requests clean their temporary directories. A process crash can leave
private `.staging/` directories; inspect and remove abandoned staging data
only when there are no active cover writes. Include the cover volume with
database backups. For consistent restore, quiesce cover writes and keep the
database and volume at the same recovery point.

## Operator CLI

The supported entry point is:

```text
python -m scripts.db_migrate <command>
```

Commands:

- `status`: show script head and applied database heads.
- `current`: show the current database revision through Alembic.
- `heads`: show the revision graph head without connecting to the database.
- `history`: show immutable revision history without connecting to the database.
- `preflight-baseline`: perform a read-only state and production fingerprint
  check. Only `LEGACY_UNVERSIONED` produces `BASELINE_READY`.
- `upgrade [revision]`: upgrade, defaulting to `head`.
- `stamp-baseline`: reacquire the migration lock, rerun the full state and
  fingerprint check, and stamp only `20260831_0001`.
- `bootstrap-empty --confirm-database NAME`: initialize a dedicated, empty
  PostgreSQL database and upgrade it to the local script head.
- `verify`: verify the single head, baseline root, ownership boundary, and
  applied database head and baseline fingerprint.

`upgrade`, `stamp-baseline`, and `bootstrap-empty` are mutating operations. They
acquire the TC-Backend PostgreSQL session advisory lock before invoking Alembic.
Generic `stamp <revision>` is deliberately not supported; arbitrary stamping can hide
missing migrations or falsely adopt an unknown production schema.

`stamp-baseline` never trusts a previously printed preflight result. It repeats
classification and fingerprint checks while holding the advisory lock, then
stamps only if the current state remains `LEGACY_UNVERSIONED`.

`upgrade` accepts only a valid `VERSIONED` database whose applied revision is
known to the local, single-root revision graph. It refuses `EMPTY`,
`LEGACY_UNVERSIONED`, and `INVALID_AMBIGUOUS`, so upgrade cannot implicitly
adopt an unversioned database as the no-op baseline.

Database credentials come from the existing application settings. They are not
stored in `alembic.ini`, and operator-facing errors mask configured passwords
and URL-shaped credentials.

## Advisory lock policy

- The runner uses a fixed TC-Backend BIGINT lock key.
- It calls `pg_try_advisory_lock` and fails immediately if another migration
  session owns the key.
- Alembic receives the same SQLAlchemy connection that owns the session lock.
- Per-revision commits and future AUTOCOMMIT blocks do not release the lock.
- The runner calls `pg_advisory_unlock` in `finally`.
- Closing the connection provides a final PostgreSQL cleanup guarantee.
- Use a direct PostgreSQL connection or a proxy that preserves session
  affinity for the entire command. Do not use transaction or statement pooling.

Migration execution must never be added to Compose service startup,
`initialize_database()`, API startup, or worker startup.

## Transaction and rollback policy

- Use one transaction per ordinary revision.
- Prefer additive, nullable, expand-first changes.
- Prefer roll-forward recovery in production.
- Do not combine a large data backfill with schema DDL in one transaction.
- Keep old application versions compatible with newly expanded schema until
  the read switch is complete.
- Take and verify a backup/PITR recovery point before production migration.

## Backfill policy

Large backfills will use a separate, versioned, resumable runner in a later
phase. They must use short chunks and checkpoints. A backfill must not invoke
high-level application mutation services if doing so increments metadata
revision, writes metadata history, or floods `common_change_events`.

No backfill runner is included in phase 1.

## PostgreSQL concurrent indexes

`CREATE INDEX CONCURRENTLY` must be isolated in its own revision and run
outside a transaction using Alembic's AUTOCOMMIT support. Do not mix it with
other DDL or data updates. A failed run must inspect and recover any invalid
index before retrying.

The current graph uses this pattern in `20260901_0003`.

## Fresh empty database policy

Use a new dedicated database **before** starting the API or workers. Configure
the target through the existing application settings; independently verify the
host and database name before running. This command does not create the
database itself or change settings. Run from the project root:

```text
python -m scripts.db_migrate status
python -m scripts.db_migrate bootstrap-empty --confirm-database NAME
python -m scripts.db_migrate verify
```

Replace `NAME` with the exact configured database name. The command refuses a
different name, system databases, and targets that are not writable PostgreSQL
with `search_path=public`. `LEGACY_UNVERSIONED`, `VERSIONED`, and
`INVALID_AMBIGUOUS` are rejected. An `EMPTY` result from `status` is not by itself
authorization: after taking the lock, bootstrap checks for existing tables,
foreign/partitioned tables, views, materialized views, or sequences in any
non-system schema, even if they are unrelated to TC-Backend.

The command uses one PostgreSQL session from lock acquisition through final
verification. It creates only the existing bootstrap ownership projection,
checks the resulting public tables and baseline fingerprint, then stamps
`20260831_0001`. Those steps are one transaction: if fingerprint or stamp
verification fails, the DDL and stamp roll back together. The normal guarded
upgrade then creates migration-owned objects through head on the same session,
using the standard per-revision transactions. The command reports success only
after checking the resulting revision and baseline fingerprint. The fingerprint
is not a complete audit of every post-baseline object.

The advisory lock serializes supported migration commands, not arbitrary SQL or
application startup. Keep API, workers, and any other database writers off
this target until verification succeeds. Concurrent guarded commands fail
immediately on lock contention. If an upgrade fails after the baseline was
committed, successful earlier revisions remain applied. Check `status`, diagnose
the failed revision, then use the normal `upgrade head` and `verify` when safe.
Do not re-run `bootstrap-empty` against a partially migrated database. Startup
still does not run Alembic or call this command.

### Bootstrap tests

The unit tests do not connect to PostgreSQL. The integration tests are opt-in
and use the [guarded PostgreSQL 16 suite](DATABASE_MIGRATION_TESTING.md); never
use the application development DB, NAS, or production for this suite. Tests
that require an actually empty database create/drop a uniquely named sibling
from `template0` and need `CREATEDB` on the disposable test server. Without
that privilege only those cases are skipped; refusal tests still use the
normal guarded database.

```text
python -m pytest tests/test_db_migration_framework.py tests/test_db_migration_baseline_safety.py -v
python -m pytest -o "addopts=" -m postgresql_integration tests/integration/postgresql/test_bootstrap_empty.py -v
```

## Baseline operator procedure

For a legacy production database, the future approved procedure is:

```text
preflight-baseline
  -> review BASELINE_READY and every reported check
  -> acquire/verify backup and maintenance approval
  -> stamp-baseline (performs the same checks again under advisory lock)
  -> verify
```

If any fingerprint mismatch is reported, stop. Do not use raw Alembic,
manually insert `alembic_version`, weaken the fingerprint, or stamp an arbitrary
revision merely to continue deployment. Investigate whether the database is
partial, drifted, from a different release, or requires an explicit repair
plan.

## Production preflight checklist

Before a future production migration, the operator must confirm:

1. Correct host, database, user, and PostgreSQL version without printing the
   password or full connection URL.
2. Backup/PITR recovery point and available disk space.
3. Exactly one revision head.
4. Current database revision and pending revisions.
5. `preflight-baseline` reports `LEGACY_UNVERSIONED`, fingerprint `MATCH`, and
   `BASELINE_READY` for a baseline adoption, or the DB is already validly
   `VERSIONED` for an upgrade.
6. No other migration session owns the advisory lock.
7. Expected table locks, statement timeout, and maintenance window.
8. Compatibility of the old API/worker images with the expanded schema.
9. Post-migration verification and roll-forward recovery procedure.

## Current limitations

The MemoryKeeper cleanup-group and capture-date override APIs add no migration.
They reuse the migration-owned capture-date columns introduced by
`20260901_0002`; the existing `memorykeeper_file_states.revision` is exposed as
`date_revision`. Cleanup groups are set-based read projections and therefore
do not own persistent schema objects.

Revision `20260914_0007` additively introduces the migration-owned
`memorykeeper_file_states.photo_category` and
`photo_category_revision` columns. Constant server defaults preserve all
existing rows as `NORMAL` with revision zero; a PostgreSQL CHECK constraint
limits categories to `NORMAL` and `DAILY`. Downgrade drops the two columns and
therefore loses user category choices.

Revision `20260925_0008` additively introduces MemoryKeeper source-year
provenance, capture precision, and the ordinary nullable
`effective_capture_year_v2` projection. It preserves the legacy generated year
during rollout and backfills v2/precision from the existing exact-date
projection. Source-path reconciliation remains a separate data operation. The
revision graph continued from `20260925_0008`.

Revision `20261012_0009` additively introduces nullable Astro ObservationRecord
general-information fields: canonical `equipment_ref_id`, server-owned
`equipment_name_snapshot`, `integration_seconds`, and `address`. It adds an
`ON DELETE SET NULL` Equipment foreign key, a non-negative integration-time
CHECK constraint, and an Equipment-reference index. The legacy free-form
`equipment_id` is retained unchanged and the revision performs no data update,
inference, or backfill.

Revision `20261021_0010` adds the shared AstroJournal catalog favorite set.

Revision `20261028_0011` additively introduces nullable JSONB
`astro_equipment.capture_capability`. It has no server default and performs no
backfill or rewrite of existing Equipment rows. The normalized AZ/EQ exposure
tables remain in place for older clients. Generalized capability updates remain
part of the Equipment aggregate revision and existing `Equipment` change feed;
no independent capability resource or migration-owned table is introduced.

Revision `20261125_0012` adds the AstroJournal file cleanup request table.
Downgrade refuses to drop the table while it contains requests. Revision
`20261125_0013` adds the queue for incoming
files whose UploadJob was removed by AstroJournal Reset. That queue must also be
empty before downgrading through its revision.

Revision `20261205_0017` adds the five migration-owned `kbl_*` tables.
It does not populate any rows, change existing tables, or run a provider sync.
Downgrade refuses to drop the KBL tables if any contains data, including sync
history.

Revision `20261205_0018` changes only `kbl_standings.last_record` from Text to
JSONB. Upgrade wraps legacy text as a JSON string without parsing it and keeps
SQL NULL unchanged. Downgrade restores strings without JSON quotes and stores
arrays as JSON-formatted text. Apply through `0018` before enabling the current
KBL reads or running the manual sync.

Revision `20261206_0019` adds only `kbl_device_installations`: UUID primary
key, unique FID, JSONB favorite team codes, notification flag, app version,
and timezone-aware creation, update, and last-seen timestamps. Registration
writes validate the JSONB codes against `kbl_teams.team_code`. Apply `0019`
before enabling device registration. Downgrade drops only the new table and
refuses to proceed if any device registrations exist.

Revision `20261206_0020` adds nullable automatic-observation columns to
`kbl_games` plus `kbl_push_events` and `kbl_push_deliveries`. It does not backfill
old games, alter device registrations, or create any alerts. The event key is
`(glkey, gmkey, event_type, schedule_revision)` and the delivery primary key is
`(event_id, device_id)`. The revision is zero for started/ended events; a
reminder uses a positive schedule revision and stores the verified scheduled
timestamp. A confirmed schedule change supersedes old pending reminders while
preserving accepted and in-flight delivery history.
Neither table stores an FID. Downgrade refuses when observation or delivery
history exists. **Apply `0020` before starting the new Backend, even with both
KBL job flags disabled.** `GET /api/kbl/games` reads the `KblGame` ORM entity,
including the new columns; it cannot use the old `0019` schema.

### NAS rollout for `20261213_0021`

`0021` replaces only the Outbox event-type check constraint. It adds the
60-, 30- and 15-minute reminder types without rewriting or deleting any
existing event, delivery, game, or device data. Downgrade to `0020` restores
the old constraint, but refuses if any new-type event exists, including
superseded and expired events.

Use the deployment procedure below when moving from `0020` to `0021`.
Do not run an older dispatcher against a queue that may contain the newly
allowed event types. Keep the KBL jobs paused on an application rollback;
do not delete history or force a schema downgrade.

### Current NAS deployment procedure

Before deployment, review the pending revisions, DB target, backup/PITR point,
lock impact and compatibility with the still-running Backend and Worker.
In DSM **Control Panel → Task Scheduler**, disable both **KBL Game Watch**
and **KBL Push Dispatcher**, and confirm that already-started runs have exited.
The script cannot inspect or change DSM tasks. The confirmation option is
the operator's acknowledgement, not an automatic check or a pause command.
Do not start KBL jobs manually while deployment is running.

```sh
cd /volume1/Server/Backend
./deploy.sh --check
./deploy.sh --confirm-dsm-kbl-stopped
```

`--check` does not require the acknowledgement and does not run migrations.
For a deployment, an absent acknowledgement aborts before any migration.
After recording existing containers and rollback image tags, the script
fast-forwards source, builds Backend and Upload Worker, and runs both import
checks. It then stops the existing `kbl-automation`, if any, and confirms no
automation container is active before invoking the new Backend image's one-shot
`python -m scripts.db_migrate upgrade head` and `verify`. Verification compares
the applied database revision with that image's single Alembic head. Only
then are Backend and Worker recreated, followed by automation on the new
image in its saved mode (`compare` or `active`) if it was running at the start.
The final health check includes automation when it was recreated.

| Failure | Recovery and final state |
| --- | --- |
| Existing automation could not be stopped or its stop could not be verified | No migration or service rollout. Verify the saved container is still healthy with the original image and mode; if it is stopped, start that exact container and verify it. If recovery cannot be verified, the script reports that manual recovery is required. |
| `upgrade head` or `verify` fails | The existing Backend and Worker containers are left in place and their image tags are restored. Automation remains stopped. Check the actual database revision with `status` from the approved new image before deciding on a fix or retry; some revisions may already have committed. |
| Backend/Worker rollout, new automation recreation, or final health check fails after migration | Stop any automation that started, then restore Backend and Worker from their saved images. Do not start or recreate the old automation. If any stop or rollback cannot be verified, the script reports that manual recovery is required. |

The script never downgrades the database and never re-enables the DSM tasks.
During the transition to the new automation service, leave the old jobs
disabled even after a successful deployment. If automation had not already
been running, bring it up separately in comparison mode before activation.

### NAS rollout order for `20261206_0020`

This section records the historical manual `0020` rollout and its expected
script head. It is not the current deployment procedure; use the section
above for `deploy.sh` and the current head.

Use only the approved source/image and production migration window. Verify a
backup/PITR point and the expected database identity first. The original
`0020` rollout invoked the following migration commands separately;
the current `deploy.sh` invokes its migration and verification steps after
the import checks and before recreating services.

With the **old Backend still running**, run these commands from the NAS shell
after the reviewed source is in place. The one-shot container uses the newly
built image and the existing NAS Compose configuration, without starting
dependencies or replacing the old Backend:

```sh
cd /volume1/Server/Backend
compose_nas() {
  sudo docker compose --project-directory /volume1/Server/Backend \
    --env-file /volume1/Server/Backend/.env --project-name tc-backend \
    -f /volume1/Server/Backend/docker-compose.nas.yml "$@"
}

# Confirm exactly one running Backend container before saving its image.
backend_id=$(compose_nas ps -q backend) || exit 1
[ "$(printf '%s\n' "$backend_id" | awk 'NF { n++ } END { print n+0 }')" -eq 1 ] || exit 1
old_image=$(sudo docker inspect --type container --format '{{.Image}}' "$backend_id") || exit 1
rollback_tag="tc-backend-backend:rollback-0020-$(date +%Y%m%d-%H%M%S)"
sudo docker tag "$old_image" "$rollback_tag" || exit 1

compose_nas build backend &&
compose_nas run --rm --no-deps -T --entrypoint python backend -c \
  'from app.common.config import settings; print(settings.POSTGRES_HOST, settings.POSTGRES_PORT, settings.POSTGRES_DB)' &&
compose_nas run --rm --no-deps -T --entrypoint python backend -m scripts.db_migrate status
```

Review the non-secret configured DB target and `status`: require the expected
production DB, `VERSIONED`, applied
`20261206_0019`, `baseline_fingerprint=MATCH`, and script head `20261206_0020`.
If already on `0020`, verify rather than reapplying. Once authorized:

```sh
compose_nas run --rm --no-deps -T --entrypoint python backend \
  -m scripts.db_migrate upgrade 20261206_0020 &&
compose_nas run --rm --no-deps -T --entrypoint python backend \
  -m scripts.db_migrate verify
```

If any step fails, stop before recreating Backend. The old container keeps its
original image; keep the rollback tag and inspect the migration status without
automatically downgrading or retrying. Only after `verify` reports
`database_head=20261206_0020`, replace Backend using the verified image:

```sh
compose_nas up -d --no-deps --no-build --force-recreate --wait --wait-timeout 120 backend
```

Confirm Backend health and authenticated `GET /api/kbl/games` first. Keep both
jobs disabled until explicitly approved. If application rollback is required,
retag the saved image as `tc-backend-backend:latest` and recreate `backend` with
the same command; the older code can leave the additive `0020` schema in place.
No change to the upload, Vision, or Plate Solve service is required for these KBL jobs.

- The capture-date nullable expand migration deliberately contains no
  dual-write, backfill, read-path switch, constraint, or index work. Those
  rollout phases remain separate reviewed migrations and application changes.
- The baseline fingerprint was validated on disposable PostgreSQL 16.
  Production preflight and post-stamp verification reported
  `baseline_fingerprint=MATCH`; production is stamped at `20260831_0001`, not
  the capture-date expand revision.
- No backfill runner exists.
- The opt-in PostgreSQL 16 integration suite is documented in
  `docs/DATABASE_MIGRATION_TESTING.md`, but it has not been executed by this
  change.
- Autogenerate is not an operator command. The environment only contains a
  fail-closed ownership filter for future reviewed use.
