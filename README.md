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

Entities: `users`, `products`, `payments`, `transactions`, `shippings`.
The streaming job runs 3 queries per entity = **15 concurrent streaming queries**.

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

---

## Data flow

End-to-end path of a single row mutation.

### 1 · Mutation

`src/main.py` writes to PostgreSQL via SQLAlchemy — a weighted mix of INSERT
(0.5), UPDATE (0.4) and DELETE (0.1); deletes are scoped to
`transactions`/`shippings`. Every row carries `last_modified_ts`
(`str(datetime.now())`) and a `status` column. `sql/trigger.sql` installs a
`BEFORE UPDATE` trigger per table forcing `status := 'UPDATED'`.

### 2 · Logical decoding

PostgreSQL runs with `wal_level=logical`. Debezium consumes the WAL through a
`pgoutput` replication slot. All five tables are set `REPLICA IDENTITY FULL`
(`sql/postgres.sql`), so UPDATE and DELETE events carry a fully populated
`before` image rather than only the key.

### 3 · Avro encode and publish

Connector config (`debezium-connector-postgres.json`): `topic.prefix=transactions_streaming`,
`time.precision.mode=connect`, `AvroConverter` for both key and value.

The envelope schema is registered under subject
`transactions_streaming.public.<table>-value` and the event is published to topic
`transactions_streaming.public.<table>`:

```
value = [1 byte magic 0x00][4 bytes schema ID][Avro body]

body: { before: <row|null>, after: <row|null>, op: "c"|"u"|"d"|"r",
        source: { ts_ms, ... }, ts_ms }
```

`op` is `r` for snapshot reads, `c`/`u`/`d` for live changes. `after` is null for
`d`; `before` is null for `c`.

### 4 · Read

`apps/helper.py: read_kafka_stream` — `startingOffsets=earliest`, projecting only
`value` and `offset`. `value` stays `BinaryType`; casting to string corrupts the
Avro bytes.

### 5 · Decode

The value schema is fetched once per entity at job startup from
`/subjects/<subject>/versions/latest`, then the 5-byte wire header is stripped
before decoding:

```python
avro_body = expr(f"substring(value, {CONFLUENT_WIRE_HEADER_BYTES + 1}, length(value))")
from_avro(avro_body, avro_schema_json)
```

### 6 · Split and fan out

The decoded stream feeds three independent sinks per entity:

| Sink | Transform | Destination |
|---|---|---|
| **Clean** | `after` not null → split on `after.<pk>` null → `selectExpr("after.*")` → derive `date` from `last_modified_ts` → `CAST(pk AS STRING) AS key, to_json(struct(*)) AS value` | Kafka `streaming_<entity>` |
| **Staging** | `row = before if op='d' else after` → `select row.*, cdc_op, cdc_ts_ms, kafka_offset` → drop null PK → `date = current_date()` | Parquet `s3a://staging/<entity>`, partitioned by `date` |
| **DLQ** | `after` decoded but `after.<pk>` is null → `base64(raw_value), entity` | JSON `s3a://dlq/<entity>` |

`cdc_ts_ms` is `source.ts_ms` (source commit time, not Kafka ingest time).
Checkpoints: `s3a://checkpoints/{kafka,staging,dlq}/<entity>`.

The clean path drops deletes (`after` is null); Pinot applies them through the
keyed stream. The staging path keeps them, which is what makes it a complete
change log.

### 7 · Hot ingestion

Pinot REALTIME tables consume the clean topics directly —
`consumer.type=lowlevel`, `KafkaJSONMessageDecoder`, `upsertConfig.mode=FULL`,
`primaryKeyColumns=[<pk>]`, `instanceSelectorType=strictReplicaGroup` (required
by upsert). `timeColumnName=last_modified_ts`; segments flush at 24h or 100 MB;
retention 2 days.

Indexing (`transactions`): sorted on `last_modified_ts`, inverted on
`user_id`/`product_id`/`status`, bloom filters on `transaction_id`/`user_id`.

### 8 · Cold consolidation

Nightly at `MERGE_AT` (default 01:00) the scheduler container submits
`apps/merge_to_iceberg.py`:

1. Read `s3a://staging/<entity>`, keep partitions `date > cdc.last-merged-date`.
2. Exclude today's open partition (unless `--include-today`).
3. Reduce to one row per key:
   `Window.partitionBy(pk).orderBy(col("cdc_ts_ms").desc(), col("kafka_offset").desc())`.
4. `MERGE INTO lakehouse.cdc.<entity>` — delete on `cdc_op='d'`, otherwise
   upsert, every branch guarded by `s.cdc_ts_ms >= t.cdc_ts_ms`.
5. Write the new watermark to the `cdc.last-merged-date` table property.

### 9 · Serving

Trino mounts both stores (`pinot.default.*`, `iceberg.cdc.*`) and exposes
`iceberg.serving.*`: all Pinot rows, plus Iceberg rows whose key Pinot no longer
holds, tagged with `served_from`.

```sql
SELECT transaction_id, ..., 'pinot' AS served_from FROM pinot.default.transactions
UNION ALL
SELECT c.transaction_id, ..., 'iceberg' FROM iceberg.cdc.transactions c
WHERE NOT EXISTS (
  SELECT 1 FROM pinot.default.transactions h WHERE h.transaction_id = c.transaction_id
);
```

The boundary is an anti-join on the primary key, not a date predicate: Pinot's
`date` derives from `last_modified_ts` (generator's local clock) while staging
partitions use `current_date()` on the Spark driver (UTC). A date split would
double-count or drop rows under clock skew; the anti-join is correct regardless
and keeps serving if the merge stops.

---

## Data engineering concerns

### Data quality

Validation is positional — each stage enforces what it alone can see.

| Stage | Gate | Failure route |
|---|---|---|
| Debezium → Kafka | Avro schema registered per subject; producer rejects non-conforming records | connector task FAILED |
| Spark decode | `from_avro` FAILFAST | raises → entity's queries stop → `entity_failed` logged |
| Spark split | `after.<pk> IS NOT NULL` | → `s3a://dlq/<entity>` as base64 |
| Staging | `row.<pk> IS NOT NULL` | dropped (already in DLQ) |
| Pinot | typed schema, `primaryKeyColumns` | segment ingestion error |
| Iceberg MERGE | `cdc_ts_ms` monotonicity guard | stale change discarded |

The DLQ is scoped to rows that decoded but carry a null primary key — recoverable
and inspectable. An undecodable record is not absorbed: it fails the entity
loudly, since a schema mismatch is a pipeline defect, not a data defect.

### Schema evolution

One subject per CDC topic. Spark fetches the latest schema per entity at startup
rather than resolving each record's embedded schema ID.

| Change | Behaviour |
|---|---|
| Additive (new nullable field) | decodes against the stale schema; new field invisible until job restart |
| Incompatible (type change, PK rename) | `from_avro` raises → entity fails → alert |
| Column drop | decodes; field reads null |

Per-record schema-ID resolution (e.g. ABRiS) is the general solution; not used
here because schemas change only when `src/models.py` changes.

### Delivery semantics

Transport is at-least-once; correctness comes from idempotent, key-addressed
sinks rather than from transactional writes.

| Sink | Guarantee | Duplicate handling |
|---|---|---|
| Parquet / JSON (FileStreamSink) | exactly-once — `_spark_metadata` commit log makes partial batches invisible | n/a |
| Kafka `streaming_*` | at-least-once — no transactional producer configured | collapsed by Pinot `FULL` upsert on PK |
| Pinot | idempotent per key | newest version per PK wins |
| Iceberg MERGE | idempotent per key | `cdc_ts_ms >=` guard makes re-runs no-ops |

Net effect: a replayed batch cannot change the served result.

### Ordering

Kafka orders within a partition only. Messages are keyed by primary key
(`CAST(pk AS STRING) AS key`), so every version of a row hashes to one partition
and arrives in commit order. Unkeyed records would round-robin and let two
versions of a row be served simultaneously once a topic has more than one
partition.

At merge time, order is reconstructed explicitly: `cdc_ts_ms` descending, with
`kafka_offset` as the tiebreak inside the same millisecond.

### Late and out-of-order data

Staging is partitioned by **processing** date (`current_date()` at write time),
not event date. A change arriving after its event date — job down over midnight,
Kafka rewind, backfill — lands in a partition that has not been merged yet,
rather than one already marked complete.

The merge only finalises partitions strictly before `current_date()`, so the open
partition is never marked merged while writes can still land in it. Combined with
the `cdc_ts_ms` guard, an out-of-order change can never overwrite a newer one
already applied.

### Deletes

Debezium nulls `after` on delete, so the row image is taken from `before`:

```python
row = when(col("e.op") == "d", col("e.before")).otherwise(col("e.after"))
```

This propagates as `cdc_op='d'` into staging, becomes
`WHEN MATCHED AND s.cdc_op = 'd' ... THEN DELETE` in Iceberg, and is reflected in
Pinot through `FULL` upsert on the keyed stream. `REPLICA IDENTITY FULL` is what
makes the deleted row's full image available at all.

### Replay and backfill

Three tiers, cheapest first:

| Scope | Mechanism | Window |
|---|---|---|
| Re-read recent stream | reset consumer / delete `s3a://checkpoints/<sink>/<entity>` | 3 days (Kafka retention) |
| Rebuild cold history | re-merge from `s3a://staging/` | full archive |
| Rebuild everything | drop the replication slot → Debezium re-snapshots | source of truth |

Kafka retention bounds only how far a consumer can rewind. The Parquet archive is
what allows reconstruction past that window without touching Postgres, and the
merge's idempotency is what makes replaying it safe.

### Failure isolation

15 queries run under 5 per-entity supervisors. If one of an entity's three
queries fails, its siblings are stopped so the entity fails as a consistent
unit; the other four entities keep running. A single poison topic therefore
degrades one entity, not the pipeline.

Supervision polls `q.lastProgress` / `q.exception()` rather than registering a
listener: `StreamingQueryListener` requires Spark ≥ 3.4 (this pins 3.1.3), and
the Py4J proxy workaround fails because the listener is a Scala abstract class,
not an interface (`py4j.Py4JException: ... is not an interface and cannot be used
as a Python Proxy`). The Scala port has the real callback API.

### State durability

| State | Survives restart | Backed by |
|---|---|---|
| Source data | yes | `postgres_data` volume |
| Kafka topics + Connect offsets | yes | `kafka-data` volume (KRaft metadata log) |
| Replication slot | yes | retained deliberately; dropping it forces a re-snapshot |
| Stream offsets | yes | `s3a://checkpoints/` |
| Parquet / DLQ / Iceberg | yes | `minio-volume`, `iceberg-catalog` |
| Pinot + ZooKeeper cluster state | **no** | rebuilt idempotently by `start_pipeline.sh` |

### Observability

Streaming failures are silent by default: a Connect connector reports `RUNNING`
while its task is `FAILED`, and CDC simply stops. Instrumentation targets the
silent classes.

| Silent failure | Signal |
|---|---|
| Connector up, task dead | `sum(kafka_connect_task_status{status="running"}) < 1` |
| Debezium falling behind | `debezium_postgres_millisecondsbehindsource > 300000` |
| Producer stopped | `increase(kafka_log_end_offset{topic=~"transactions_streaming.*"}[15m]) == 0` |
| Nightly merge stopped running | `time() - iceberg_merge_last_success_timestamp_seconds > 129600` |
| Merge erroring | `iceberg_merge_last_exit_code != 0` |
| Memory pressure | `jvm_memory_used_bytes{area="heap"} / jvm_memory_max_bytes{area="heap"} > 0.9` |

Scrape targets: Kafka and Debezium (JMX javaagent), Pinot
controller/broker/server (bundled agent), Spark master/workers/driver
(`PrometheusServlet`), Trino, MinIO, Pushgateway. The batch merge has no
scrapeable endpoint, so it pushes exit code, duration and last-success timestamp
to Pushgateway — which is what makes "the job stopped running" observable rather
than invisible.

The streaming job emits structured JSON per batch (`event`, `query`, `batch_id`,
`input_rows`, `rows_per_sec`, `batch_duration_ms`), so per-query throughput is
greppable without the Spark UI.

### Resource governance

Every container has an explicit `mem_limit` and matching JVM heap cap — Trino
alone would otherwise claim 80% of host memory and starve the rest. Streaming
jobs submit with `spark.cores.max=2` so the standalone scheduler leaves cores
free for the merge driver; without it a streaming app holds every core and the
merge never starts.

### Retention tiering

| Layer | Retention | Role |
|---|---|---|
| PostgreSQL | unbounded | source of truth |
| Kafka CDC + clean topics | 3 days | replay buffer |
| Pinot | 2 days | hot serving |
| MinIO staging | unbounded | replay + merge source |
| Iceberg | unbounded | cold serving |

Pinot's 2 days exceeds the merge interval (24h), so a key ages out of Pinot only
after it is already in Iceberg. `IcebergMergeStale` fires at 36h — inside that
margin.

### Testing

Transforms are pure (DataFrame in, DataFrame out, no I/O), so they run against a
local SparkSession with no broker or object store:

```bash
pip install -r requirements-test.txt && pytest tests/ -v
```

13 cases cover: envelope decode, good/bad split, null-PK routing, decode-failure
raise, delete row-image selection from `before`, tombstone/null-key drops, date
derivation (including unparseable timestamps), Kafka key projection,
latest-change-per-key and its same-millisecond offset tiebreak, and the Schema
Registry subject URL. `merge_sql` string construction is not covered.

CI pins Java 11 + Python 3.9 + `pyspark==3.1.3` to match the container runtime.
The Scala suite (10 cases, mirroring the Python scenarios) runs via
`script/build_scala_app.sh` and is not wired into CI.

---

## Layout

```
apps/            Spark jobs: extract_data.py, helper.py, merge_to_iceberg.py
scala-app/       Scala port (Maven, ScalaTest)
src/             Faker generator → PostgreSQL
sql/             REPLICA IDENTITY FULL + status triggers
pinot/           schemas + REALTIME table configs (5 entities)
trino/           catalog properties + hot/cold serving views
superset/        config, bootstrap, dashboards-as-code
monitoring/      Prometheus, Alertmanager, Grafana, JMX configs
script/          setup, start/stop, operational scripts
tests/           pytest unit tests (CI)
docs/            operational reference
```

## License

MIT
