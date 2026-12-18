# Data Pipeline Scripts

## Responsibilities

The orchestrator and target adapters have separate responsibilities:

- `run_ingest_pipeline.py` owns stage ordering, retries, run state, stage logs,
  and the collection behavior itself. It runs inside the ingestion container
  against the persistent `/app/data` workspace.
- `scripts/ingest/ingest.sh` owns target selection and Docker lifecycle for
  `local` and `remote` collection, including workspace mounts, detached runs,
  status, logs, and verified artifact export.
- The `fly` target delegates to `scripts/ingest/fly_ingest.sh`, which retains
  Fly Machine lifecycle, maintenance, secrets, and compatibility operations.

Adapters select where the unchanged orchestrator runs; they do not reimplement
stage behavior or move Phase 2 processing into the collection container.

See [`scripts/ingest/README.md`](../ingest/README.md) for the common target
interface and target-specific options.

## `run_ingest_pipeline.py`
- What it does:
  - Orchestrates staged ingest execution:
    - `get_ranks`
    - `get_game_data` (fresh on a new run; resumes on retries)
    - `get_ratings` (incremental refresh of stale games, unless `--skip-ratings`)
    - `get_user_collections` (optional; only with `--include-user-collections`)
  - Persists stage/run state to JSON for resume.
  - Retries failed stages up to max attempts.
  - Sends optional email notification on failure/completion.
- State file:
  - default: `/app/data/ingest/run_state.json`
  - override: `--state-path` or `INGEST_RUN_STATE_PATH`
- Log file:
  - default directory: `/app/data/logs/ingest`
  - filename: `run_ingest_pipeline_<timestamp>.log`
  - override directory: `--log-dir` or `INGEST_LOG_DIR`
- Failure behavior:
  - On max-attempt failure, the runner marks the stage `failed`, sends an alert,
    exits, and resets the attempt counter to `0`. A later invocation can retry
    the failed stage.
- Run lifecycle:
  - A completed state starts a new run on the next invocation.
  - A new full run stores one numeric UTC run ID in `run_state.json`; stage
    retries and `run resume` keep that ID. The run owner record stores it as
    `pipeline_run_id` alongside the invocation-level `run_id`.
  - A standalone `--only-stage` rerun after a completed run gets a new pipeline
    run ID. It refreshes only that stage's artifact, so it does not form a
    complete same-ID artifact set for the Phase 2 workflow.
  - A new run fetches fresh ranks and creates a fresh game-data DuckDB by
    default. `run fresh --continue-from-last` fetches fresh ranks while
    continuing from the latest game-data DuckDB.
  - A failed or incomplete state resumes from the first incomplete stage, including the new game-data DuckDB.
  - Ratings continue from the existing ratings DuckDB and refresh only stale games.
  - Game IDs missing from an otherwise valid BGG response are logged and skipped; the stage fails at 100 skipped IDs.
  - Blank optional numeric XML values are treated as missing. Polls with
    incomplete vote counts and versions without width are skipped; nonblank
    invalid numeric values raise an error with game and field context.
  - After the game-data stage succeeds, superseded ranks CSVs, game-data DuckDB files, and orphaned WAL files are removed before ratings begins; the latest ranks and game-data files are retained.
  - Successful ranks and game-data stages promote their `.inprogress` files to
    run-ID filenames. Ratings keep the rolling incremental DuckDB and rename
    it to the current run ID after the stage succeeds. If ratings fail, the
    database may contain partial inserts but remains under its previous name;
    the incomplete stage status and retry use that same rolling store.
  - `--reset-state` remains available to force a new run manually.

For a stage-only invocation, use `--only-stage` directly or use the Fly
operator commands documented below:

```bash
poetry run python scripts/data_pipeline/run_ingest_pipeline.py --only-stage get_ranks
poetry run python scripts/data_pipeline/run_ingest_pipeline.py --only-stage get_game_data
poetry run python scripts/data_pipeline/run_ingest_pipeline.py --only-stage get_ratings
poetry run python scripts/data_pipeline/run_ingest_pipeline.py \
  --include-user-collections --only-stage get_user_collections
```

Stage-only runs preserve the other stage states. `get_game_data` requires
completed rankings, `get_ratings` requires completed game data, and
`get_user_collections` requires completed ratings plus the explicit
`--include-user-collections` flag. The user collection stage is never selected
by default.

The target-neutral operator interface is `scripts/ingest/ingest.sh --target fly`.
Use `scripts/ingest/fly_ingest.sh` for Fly-specific maintenance, deployment,
secrets, and compatibility operations. It separates machine lifecycle from
ingestion jobs:

```bash
scripts/ingest/fly_ingest.sh maintenance start --for 4h
scripts/ingest/fly_ingest.sh maintenance stop
scripts/ingest/fly_ingest.sh machine status
scripts/ingest/fly_ingest.sh machine shell

scripts/ingest/fly_ingest.sh run ranks
scripts/ingest/fly_ingest.sh run game-data
scripts/ingest/fly_ingest.sh run fresh
scripts/ingest/fly_ingest.sh run resume
scripts/ingest/fly_ingest.sh run ratings

scripts/ingest/fly_ingest.sh deploy
scripts/ingest/fly_ingest.sh secrets sync
scripts/ingest/fly_ingest.sh resize --memory 8192
scripts/ingest/fly_ingest.sh logs
scripts/ingest/fly_ingest.sh artifacts list
```

All run commands start one detached Fly process; the local terminal does not need to remain open. Maintenance is separate and must be started explicitly.
- Maintenance mode:
  - Use `scripts/ingest/fly_ingest.sh maintenance start --for 4h` to keep the machine running for SSH/manual commands without executing pipeline stages. The lease expires automatically after four hours by default.
- Example:
```bash
poetry run python scripts/data_pipeline/run_ingest_pipeline.py
poetry run python scripts/data_pipeline/run_ingest_pipeline.py --skip-ratings
poetry run python scripts/data_pipeline/run_ingest_pipeline.py --max-stage-attempts 5
```

When enabled, user collection selection defaults to 90% of rating rows and
batches 100 users at a time. Override
these values with `--user-collection-coverage-percent`,
`--user-collection-max-users`, `--user-collection-additional-users`, and
`--user-collection-batch-size`. The orchestrator resolves
`--user-collection-additional-users` once into an absolute max-users target so
stage retries are idempotent. Direct stage-module use of `--additional-users`
continues to append the next-ranked users intentionally.

The collection store keeps the complete ranking and reuses it when the
SHA-256 fingerprint of the canonical `(username, rating_count)` input is
unchanged. When the input changes, it rebuilds the ranking and adds only users
whose collection is not already in the queue. Rank changes do not by themselves
trigger downloads. Add `--user-collection-refresh` to re-download completed
collections when rating counts change beyond
`--user-collection-refresh-threshold-percent` (default 10%). That mode also
retries `too_large` and `invalid_user` states on every refresh run; normal runs
leave those terminal states alone.
Collection runs continue the latest collection store by default; the direct
stage module accepts `--start-new` to create a separate artifact.

## `profile_ingest_stage.py`
- What it does:
  - Profiles an ingest-stage command with `time -v`.
  - Writes structured JSON artifacts to `logs/profiling/data_pipeline/`.
- Naming:
  - Output file is named by profiled function and timestamp:
    - `<function>.<timestamp>.json` (example: `get_ranks.20260312T233427Z.json`)
- Output fields include:
  - `target_functions`
  - `profile_generator_function`
  - `command`
  - `started_at_utc`
  - `duration_seconds`
  - `exit_code`
  - `max_rss_kb`
  - `time_verbose_metrics`
  - `stderr_tail`
  - `stdout_tail`
  - `tails_pretty_lines` (human-readable stdout/stderr tail lines)

Example:

```bash
poetry run -- python scripts/data_pipeline/profile_ingest_stage.py \
  --target-functions data_pipeline.src.ingest.get_ranks.main \
  -- poetry run -- python -m data_pipeline.src.ingest.get_ranks
```

## PAX labeling

PAX title/BGG reconciliation is a domain-specific workflow rather than a
general pipeline stage. See [`scripts/pax_labeling/README.md`](../pax_labeling/README.md)
for the workflow, input contracts, and commands.
