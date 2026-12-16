# Real-Time E-Commerce Data Warehouse

CDC pipeline serving sub-second queries on fresh data and full-history analytics
from a single ingestion path. PostgreSQL WAL → Debezium → Kafka (Avro) → Spark
Structured Streaming → Pinot (hot) + Iceberg (cold), unified by Trino views.

Runs on Docker Compose on one host.
Setup, endpoints and runbook: **[`docs/OPERATIONS.md`](docs/OPERATIONS.md)**

## Stack

| Layer | Component | Version |
|---|---|---|
| Source | PostgreSQL (`wal_level=logical`) | latest |
| CDC | Debezium Connect (`pgoutput`) | 2.7.3.Final |
| Transport | Kafka (KRaft; ZooKeeper retained for Pinot only) | cp-kafka 7.4.0 |
| Schemas | Confluent Schema Registry | 7.4.0 |
| Processing | Spark Structured Streaming (PySpark + Scala port) | 3.1.3 |
| Object store | MinIO (S3A) | latest |
| Hot store | Apache Pinot (REALTIME, `FULL` upsert) | latest |
| Lakehouse | Apache Iceberg + REST catalog | 1.10.1 / iceberg-spark-runtime 1.3.1 |
| Query | Trino | 483 |
| BI | Superset | 4.1.1 |
| Metrics | Prometheus / Grafana / Alertmanager / Pushgateway | 3.5.0 / 11.6.1 / 0.28.1 / 1.11.1 |

Entities: `users`, `products`, `payments`, `transactions`, `shippings` — five
tables, one code path, 3 streaming queries each.

---

## Architecture

```mermaid
flowchart LR
    GEN["Generator<br/>INSERT · UPDATE · DELETE"]
    PG[("PostgreSQL<br/>wal_level=logical<br/>REPLICA IDENTITY FULL")]
    DBZ["Debezium<br/>Kafka Connect"]
    SR["Schema Registry"]
    CDCT[["Kafka — CDC topics<br/>Avro envelope"]]
    SPK["Spark Structured Streaming<br/>decode · split · fan out"]
    CLEAN[["Kafka — clean topics<br/>JSON, keyed by PK"]]
    STG[("Object store · staging<br/>Parquet change log<br/>every op, incl. DELETE")]
    DLQ[("Object store · DLQ")]
    MERGE["Nightly MERGE<br/>latest change per key"]
    PINOT[("Apache Pinot<br/>FULL upsert · 2 days")]
    ICE[("Iceberg lakehouse<br/>full history")]
    TRINO["Trino<br/>unified serving views"]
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

| Stage | Input | Output | Latency |
|---|---|---|---|
| Capture | WAL records | Avro change events on per-table topics | sub-second |
| Process | Avro envelope | keyed JSON + Parquet change log + DLQ | seconds |
| Hot load | keyed JSON | queryable upserted rows | seconds |
| Consolidate | Parquet change log | Iceberg table state | nightly |
| Serve | both stores | single logical table | query time |

---

## Ingestion

Capture is log-based, not query-based. Debezium reads the write-ahead log
through a logical replication slot, so every committed mutation is observed
exactly once in commit order, including deletes — which a `last_modified`
polling strategy cannot see and a dual-write strategy cannot guarantee.

Tables are configured to emit full before-images, so an UPDATE carries both row
versions and a DELETE carries the row it removed rather than only its key. This
is what makes change events replayable into state rather than merely
descriptive.

Change events are Avro-encoded against the Schema Registry. Each event is an
envelope: previous row image, new row image, operation type (create, update,
delete, snapshot-read), and source metadata including the commit timestamp. The
commit timestamp — not the Kafka ingest time — is the ordering authority
everywhere downstream.

Topics are pre-created with explicit retention and broker-side auto-creation is
disabled, so topic configuration is deliberate rather than inherited from
defaults on first write.

---

## Stream processing

One Spark Structured Streaming application consumes every CDC topic and fans
each out to three sinks with distinct contracts:

| Sink | Contents | Serves |
|---|---|---|
| **Clean topic** | new row image, flattened, keyed by primary key, JSON | hot store ingestion |
| **Change log** | every operation with its type, commit timestamp and stream offset, partitioned by processing date | consolidation and replay |
| **Dead-letter** | records that decoded but carry no primary key | inspection |

The clean stream drops deletes — the hot store applies them through its keyed
upsert — while the change log retains them, which is what makes it a complete
and independently replayable history.

Decoding is strict. A record that cannot be decoded against the registered
schema fails its entity rather than being coerced to nulls or diverted to the
dead-letter queue: an undecodable record indicates a pipeline defect, whereas a
decodable record with a missing key indicates a data defect, and only the second
is worth quarantining.

**Failure isolation.** Queries are grouped per entity and supervised
independently. If one query of an entity fails, that entity's remaining queries
are stopped so it fails as a consistent unit, while the other four entities
continue. A single malformed topic degrades one table, not the warehouse.

---

## Hot serving

The hot store consumes the clean topics directly into real-time tables with
full upsert semantics keyed on the primary key, so update and delete events
mutate query results rather than accumulating as additional rows. Routing is
constrained so all replicas of a partition are selected together, which upsert
correctness requires.

Because upsert resolves row versions *within* a partition, messages are keyed by
primary key upstream. Unkeyed records distribute round-robin, which would place
two versions of the same row in different partitions and let both be served.

Tables are sorted on the event timestamp, with inverted indexes on the common
filter columns and bloom filters on the identifier columns. Segments flush on a
time or size threshold; retention is two days.

---

## Cold consolidation

A scheduled batch job folds the change log into the lakehouse once per day:

1. Read only partitions newer than the stored watermark.
2. Exclude the current, still-open partition.
3. Reduce to one row per key — newest commit timestamp wins, stream offset
   breaks ties inside the same millisecond.
4. Merge into the lakehouse table: delete where the operation was a delete,
   otherwise upsert.
5. Advance the watermark, stored as a table property so the job derives its own
   starting point.

The change log is partitioned by **processing** date rather than event date.
A change that arrives after its event date — a restart spanning midnight, a
replay, a backfill — therefore lands in a partition not yet consolidated,
instead of one already finalised.

---

## Unified serving

Hot and cold stores are joined behind one logical table per entity: every row
from the hot store, plus rows from the lakehouse whose key the hot store no
longer holds, each tagged with its origin. Consumers query one name and receive
complete history at the freshest available version.

The boundary is an anti-join on primary key, not a date predicate. The two
stores derive their dates from different clocks — the hot store from the event
timestamp, the change log from the writer's wall clock in UTC — so a date split
would double-count or drop rows under skew. A key-based split is correct under
any skew, and degrades safely: if consolidation stops, the views keep serving
rather than developing a gap.

Because the hot window (two days) exceeds the consolidation interval (one day),
a key leaves the hot store only after it is already in the lakehouse. Staleness
alerting fires inside that margin.

---

## Idempotency

Transport is at-least-once. Correctness comes from making every sink
idempotent and key-addressed rather than from distributed transactions.

| Sink | Guarantee | Duplicate resolution |
|---|---|---|
| Object-store writes | exactly-once — a commit log makes partial batches invisible to readers | n/a |
| Clean topics | at-least-once — no transactional producer | collapsed downstream by keyed upsert |
| Hot store | idempotent per key | newest version per key wins |
| Lakehouse merge | idempotent per key | a change older than the stored one is discarded |

Every merge branch is guarded on the commit timestamp, so re-running a
consolidation is a no-op and an out-of-order change can never overwrite a newer
one already applied. Replaying any window therefore cannot change the served
result — which is what makes recovery routine rather than risky.

---

## Schema management

Schemas are contracts held outside the payload: the producer registers them, the
consumer resolves them, and the wire format carries a schema identifier rather
than the schema itself.

The stream processor resolves the current schema per entity once at startup
rather than per record. The trade is explicit:

| Change | Effect |
|---|---|
| Additive | decodes against the held schema; new field appears after a restart |
| Incompatible | decode fails; the entity stops and alerts |
| Removal | decodes; field reads null |

Per-record schema resolution is the general solution and the right one when
producers deploy independently. Here schemas change only when the source model
changes, so a startup-time fetch is sufficient and avoids a registry lookup on
the hot path.

---

## Replay and recovery

Three tiers, cheapest first:

| Scope | Mechanism | Window |
|---|---|---|
| Reprocess recent stream | discard stream checkpoints and re-consume | broker retention (3 days) |
| Rebuild cold history | re-consolidate from the Parquet change log | full archive |
| Rebuild everything | drop the replication slot and re-snapshot the source | source of truth |

Broker retention bounds only how far a consumer can rewind; the change log is
what permits reconstruction beyond it without touching the source database.

State is durable across restarts by design: source data, topics, consumer and
connector offsets, stream checkpoints, the change log and the lakehouse all sit
on volumes, and the replication slot is retained deliberately — dropping it
forces a full re-snapshot. Only the hot store's cluster metadata is ephemeral,
and it is reconstructed idempotently on startup.

---

## Observability

Streaming failures are quiet. A connector can report healthy while its task has
died, and capture simply stops with no error surface. Instrumentation therefore
targets silence rather than errors:

| Silent failure | Detected by |
|---|---|
| Connector healthy, task dead | running-task count below one |
| Capture falling behind | replication lag beyond five minutes |
| Producer stopped | no offset growth on CDC topics over fifteen minutes |
| Scheduled consolidation stopped running | time since last success beyond 36 hours |
| Consolidation failing | non-zero exit code |
| Memory pressure | heap utilisation above 90% |

Every JVM component exposes metrics for scraping; the batch consolidation has no
long-lived endpoint, so it pushes exit code, duration and last-success timestamp
to a gateway — which is what makes *a job that stopped running* observable at
all. Dashboards cover pipeline health and resource pressure; alerts are
deliberately few, each meaning something is broken rather than that a number
moved.

The stream processor emits structured per-batch records — query name, batch id,
input rows, throughput, batch duration — so per-query behaviour is greppable
without the Spark UI.

---

## Retention

| Layer | Retention | Role |
|---|---|---|
| Source database | unbounded | system of record |
| Kafka topics | 3 days | replay buffer |
| Hot store | 2 days | low-latency serving |
| Parquet change log | unbounded | replay source, consolidation input |
| Lakehouse | unbounded | historical serving |

Each layer holds data only as long as the layer behind it needs to reconstruct
it, with the hot window deliberately wider than the consolidation interval.

---

## Testing

Transformation logic is separated from I/O — functions take and return
DataFrames — so the decode, split, routing, delete-image, date-derivation,
keying and deduplication logic runs against a local Spark session with no broker
or object store. 13 cases in CI, pinned to the same engine version the
containers run, plus a mirrored Scala suite run at build time.

---

## Layout

```
apps/        streaming job, transformations, consolidation job
scala-app/   Scala port of the streaming job
src/         data generator
sql/         replica identity + triggers
pinot/       hot-store schemas and table configs
trino/       catalogs + unified serving views
superset/    BI config and dashboards-as-code
monitoring/  Prometheus, Alertmanager, Grafana, JMX configs
script/      setup, start/stop, operational scripts
tests/       unit tests
docs/        operational reference
```

## License

MIT
