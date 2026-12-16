# Real-Time E-Commerce Data Warehouse

A change-data-capture pipeline that answers two kinds of question from one
source of truth: *"what happened in the last ten seconds"* and *"what happened
over all of history"* — without maintaining two pipelines to do it.

Row-level changes in PostgreSQL are captured by Debezium, streamed through
Kafka, transformed by Spark Structured Streaming, and served from Apache Pinot
(seconds-fresh, two days deep) alongside an Apache Iceberg lakehouse (complete,
merged nightly). A single set of Trino views makes the seam between them
invisible to whoever is querying.

Everything runs on Docker Compose on one machine.
**[Setup, endpoints and operational commands → `docs/OPERATIONS.md`](docs/OPERATIONS.md)**

---

## The problem

An analytics store wants two things that pull in opposite directions. Real-time
dashboards need the newest row within seconds, which means a store optimised for
ingestion and point lookups. Historical analysis needs every row ever written,
which means cheap columnar storage and no retention limit. One system does one
of these well.

The usual answer is two pipelines — a streaming one and a batch one — which
means two codebases, two definitions of every metric, and a standing question
about why they disagree. This project runs **one** ingestion path and splits
only at the serving layer, where the split is cheap and can be hidden behind a
view.

---

## Architecture

```mermaid
flowchart LR
    GEN["src/main.py<br/>Faker generator<br/>INSERT · UPDATE · DELETE"]
    PG[("PostgreSQL<br/>wal_level=logical<br/>REPLICA IDENTITY FULL")]
    DBZ["Debezium<br/>Kafka Connect"]
    SR["Schema Registry"]
    CDCT[["Kafka — CDC topics<br/>transactions_streaming.public.*<br/>Avro"]]
    SPK["Spark Structured Streaming<br/>decode · split · fan out"]
    CLEAN[["Kafka — clean topics<br/>streaming_*<br/>JSON, keyed by PK"]]
    STG[("MinIO · staging/<br/>Parquet change archive<br/>every op, incl. DELETE")]
    DLQ[("MinIO · dlq/")]
    MERGE["Nightly MERGE<br/>latest change per key"]
    PINOT[("Apache Pinot<br/>FULL upsert · 2 days")]
    ICE[("Iceberg lakehouse<br/>full history")]
    TRINO["Trino<br/>iceberg.serving.*"]
    BI["Superset"]

    GEN --> PG
    PG -- "replication slot" --> DBZ
    DBZ <-. "schemas" .-> SR
    DBZ --> CDCT
    CDCT --> SPK
    SR -. "fetched at startup" .-> SPK

    SPK -- "valid rows" --> CLEAN
    SPK -- "all changes" --> STG
    SPK -- "bad rows" --> DLQ

    CLEAN --> PINOT
    STG --> MERGE
    MERGE --> ICE

    PINOT -- "recent keys" --> TRINO
    ICE -- "everything else" --> TRINO
    TRINO --> BI
```

Five entities — users, products, payments, transactions, shippings — flow
through identically. The Spark job runs three streaming queries per entity, 15
in all.

---

## Design decisions

### Capture the write-ahead log, not the application

Dual-writing from application code drifts the moment one write succeeds and the
other fails, and polling a `last_modified` column misses deletes entirely. The
WAL is the only record that cannot disagree with the database, because it *is*
the database. Tables run with `REPLICA IDENTITY FULL` so Debezium emits a
complete before-image, which is what makes a DELETE carry enough information to
be replayed rather than just announced.

### One read of the stream, three sinks

The Spark job reads each CDC topic once and fans out to three destinations with
different jobs:

| Sink | Contents | Purpose |
|---|---|---|
| `streaming_*` Kafka topics | `after` image, flattened, keyed by PK | feeds Pinot |
| `staging/` Parquet | every change + `cdc_op`, `cdc_ts_ms`, `kafka_offset` | replay and merge source |
| `dlq/` JSON | rows that decoded but have a null PK | inspection |

Kafka retention is three days, which bounds only how far a consumer can rewind.
The Parquet archive is what makes replay possible past that window without
re-snapshotting Postgres — and because it keeps DELETEs (whose row image comes
from `before`, since Debezium nulls `after`), it can reconstruct state, not just
describe change.

### Serve hot and cold behind one view — unioned by key, not by date

Pinot answers in milliseconds but holds two days. Iceberg holds everything but
is as stale as the last merge. The `iceberg.serving.*` views return every Pinot
row plus the Iceberg rows whose key Pinot doesn't have, tagged with a
`served_from` column.

Splitting on a date boundary would have been the obvious implementation and
would have been wrong: Pinot's `date` comes from the generator's local clock
while staging partitions use Spark's UTC clock, so rows near the boundary would
be double-counted or dropped depending on which way the clocks sat. An
anti-join on the primary key is correct regardless of either clock, and
degrades safely — if the merge stops running, the views keep serving rather
than developing a hole.

### A merge that is safe to run twice

The nightly job reduces staging to the newest change per key (by source commit
time, with Kafka offset as the tiebreak inside the same millisecond), then
`MERGE`s into Iceberg under a `cdc_ts_ms >= target.cdc_ts_ms` guard. That guard
is what makes re-running a no-op and stops an older change from overwriting a
newer one already applied. The last fully merged date is stored as an Iceberg
table property, so the job discovers its own starting point instead of being
told.

Staging is partitioned by **processing** date rather than event date. A change
that arrives late — the job was down over midnight — then lands in a partition
that hasn't been merged yet, instead of one already marked complete and never
revisited.

### Fail loudly on schema drift

`from_avro` runs in its default FAILFAST mode, so an incompatible schema change
raises and takes down that entity's queries rather than quietly producing nulls.
The dead-letter queue is deliberately narrow — it catches rows that decoded
successfully but carry a null primary key, which is recoverable and worth
inspecting later. A schema that no longer matches reality is neither, and
absorbing it into the DLQ would turn a loud, fixable problem into a silent,
growing one.

### Fetch Avro schemas once, at startup

Confluent's wire format prefixes every message with the schema ID that wrote it,
so fully correct decoding means resolving each record's own schema. This job
fetches the latest schema per entity once, at startup, and strips the 5-byte
header. The cost is explicit: an additive change decodes fine but won't surface
the new field until restart, and an incompatible one fails the entity. For a
pipeline whose schema changes when someone edits `models.py`, that is the right
trade; a system with independently-deployed producers would need per-record
resolution.

### Isolate failures per entity

The job starts 15 streaming queries. Awaiting all of them together meant any
single query dying took down ingestion for all five entities — one malformed
topic stopping four healthy ones. Each entity is now supervised independently:
if one of its three queries fails, its siblings are stopped so the entity fails
as a consistent unit, and the other four keep running.

Supervision polls `lastProgress` and `exception()` rather than registering a
listener, because PySpark 3.1 has no native `StreamingQueryListener` and the
usual Py4J workaround cannot work either — Spark's listener is a Scala abstract
class, and Py4J can only proxy interfaces. The Scala port, which has the real
callback API, exists partly because of this.

### Key every message by its primary key

Pinot's `FULL` upsert mode resolves row versions within a partition. Unkeyed
messages are distributed round-robin, so two versions of the same row can land
in different partitions and never be reconciled — the table silently serves
both. Keying by primary key is what makes upsert correct the moment a topic has
more than one partition, which is exactly when nobody is watching for it.

---

## What this deliberately doesn't do

Being a single-machine project is a constraint, not an accident, and some of
what follows from it would be wrong in production:

- **Single broker, single Pinot server, replication factor 1.** Every component
  is a single point of failure. The pipeline is designed to *recover* — durable
  volumes, surviving Connect offsets, resumable checkpoints, an idempotent
  merge — not to stay available.
- **Credentials live in `.env`** and are read straight into Spark configs. A real
  deployment needs a secret manager; nothing here is encrypted at rest or in
  transit.
- **Superset's metadata is SQLite** on a volume, with no Celery workers.
- **Freshness in the cold path is ~24 hours** by design. Pinot's two-day window
  covers the gap, which is why the merge being stale for more than 36 hours is
  an alerting condition rather than a correctness one.
- **The Scala port isn't the job in use.** It exists for cluster mode with
  `--supervise`, so Spark restarts a failed driver itself instead of relying on a
  host-side shell loop. It passes its tests and runs, but the PySpark job is
  still the one in routine use — and claiming otherwise would be more flattering
  than true.

---

## Operability

Failures in a streaming pipeline are quiet by default — a connector reports
`RUNNING` while its task is `FAILED`, and CDC simply stops. Prometheus scrapes
Kafka, Debezium, Pinot, Spark, Trino and MinIO; Grafana provisions dashboards
for pipeline health and resource pressure; Alertmanager emails a deliberately
short list of alerts, each of which means something is actually broken rather
than that a number moved. The nightly merge reports its exit code and last
success through Pushgateway, so a merge that silently stops running is itself an
alert.

The pure transformation functions take and return DataFrames with no I/O, which
is what makes them unit-testable against a local SparkSession — CI runs them on
every push, pinned to the same Spark version the containers run.

---

## Repository layout

```
apps/            Spark jobs: streaming entrypoint, transforms, Iceberg merge
scala-app/       Scala port of the streaming job (Maven, ScalaTest)
src/             Faker data generator writing into PostgreSQL
sql/             REPLICA IDENTITY FULL + status triggers
pinot/           Pinot schemas and REALTIME table definitions
trino/           catalog properties + the hot/cold serving views
superset/        Superset config, bootstrap, dashboards-as-code
monitoring/      Prometheus, Alertmanager, Grafana, JMX exporter configs
script/          setup, start/stop and operational scripts
tests/           pytest unit tests for the transforms (run in CI)
docs/            operational reference
```

---

## License

Released under the MIT License.
