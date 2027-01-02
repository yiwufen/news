# Diagnosing a running worker with no progress

Refs #39. A live container previously concealed 54 hours of stalled ingestion. Check **Admin → Dashboard** or **Processing** and the authenticated `GET /api/v1/pipeline/status`. Both pages poll every minute. `offline.running` identifies process liveness. A running worker with `state=tripped`, five consecutive failures and `last_reason=embedding:auth_401` has halted ingestion.

- For 401 or 403, check the affected service's credentials and access. For 429, check quota and rate limits. For malformed embedding responses, check the provider response format, indices and dimensions. Observations are passive and timestamped. A tripped worker cannot verify a rotated key. An opt-in post-rotation probe remains open.
- Repair the dependency before an authorized restart. The breaker never resets on a timer. Confirm a new heartbeat, advancing document success and declining backlog. A successful extraction may yield zero units.
- Backlog counts all articles without a matching successful processing record, including failed, partial and unattempted articles. Oldest pending age uses ingestion time in seconds. Success and ingestion timestamps use UTC. Invalid or future timestamps make the affected measurement unknown. Counts may be cached for up to a minute.
- Critical alerts include three successive backlog increases, three enhancement failures (`PIPELINE_FAIL_FAST_THRESHOLD`), or pending work with six hours since success (`PIPELINE_STALL_HOURS`). With no success history, the age of pending work is used. An empty queue does not trigger a stall. These Admin settings leave the worker's five-failure threshold unchanged.

## Storage and rollout

The continuous worker writes a single versioned SQLite row in `offline_pipeline_health` in the shared news database. It retains at most 12 runs, including halted cycles in average units per run. It publishes at run boundaries, changes and roughly 30-second document boundaries. A newer worker supersedes older writes. One-shot runs do not publish.

Ensure the worker can write both the database and its directory. A failed write attempts to create `<db>.offline-unavailable` until the next successful publication. If neither write succeeds, the last sample may remain visible until expiry. Long calls may also cause stale status after 1,800 seconds (`PIPELINE_STALE_SECONDS`). Inspect storage permissions, SQLite contention, container inspection access and the shared mount when status is unknown.

Older workers have no heartbeat. New Admin shows unknown until a compatible worker reports. Older Admin readers can ignore the extra table and fields. Roll back to matching earlier images if needed and leave the additive table in place. No provider configuration or index migration is required. Coordinate any merge with the host auto-updater and verify actual worker and Admin image revisions independently.
