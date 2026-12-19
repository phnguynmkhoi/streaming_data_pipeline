# Real-Time E-Commerce Data Warehouse

CDC pipeline serving sub-second queries on fresh data and full-history analytics
from one ingestion path: PostgreSQL WAL → Debezium → Kafka (Avro) → Spark
Structured Streaming → Pinot (hot) + Iceberg (cold), unified by Trino views.

Five entities — `users`, `products`, `payments`, `transactions`, `shippings` —
share one code path: 3 streaming queries each, 15 concurrent.
Full runbook: **[`docs/OPERATIONS.md`](docs/OPERATIONS.md)**

## Stack

| Layer | Component | Version |
|---|---|---|
| Source | PostgreSQL · `wal_level=logical`, `REPLICA IDENTITY FULL` | latest |
| CDC | Debezium Connect · `pgoutput`, `time.precision.mode=connect` | 2.7.3.Final |
| Transport | Kafka · KRaft (ZooKeeper kept for Pinot only) | cp-kafka 7.4.0 |
| Schemas | Confluent Schema Registry · Avro | 7.4.0 |
| Processing | Spark Structured Streaming · PySpark + Scala port | 3.1.3 |
| Object store | MinIO · S3A | latest |
| Hot store | Apache Pinot · REALTIME, `FULL` upsert | latest |
| Lakehouse | Apache Iceberg · REST catalog | 1.10.1 / spark-runtime 1.3.1 |
| Query | Trino · `pinot` + `iceberg` catalogs | 483 |
| BI | Superset · over Trino | 4.1.1 |
| Metrics | Prometheus / Grafana / Alertmanager / Pushgateway | 3.5.0 / 11.6.1 / 0.28.1 / 1.11.1 |

---

## Architecture

```mermaid
flowchart LR
    GEN["Generator<br/>INSERT · UPDATE · DELETE"]
    PG[("PostgreSQL<br/>wal_level=logical<br/>REPLICA IDENTITY FULL")]
    DBZ["Debezium<br/>Kafka Connect"]
    SR["Schema Registry"]
    CDCT[["Kafka CDC topics<br/>transactions_streaming.public.*<br/>Avro"]]
    SPK["Spark Structured Streaming<br/>decode · split · fan out"]
    CLEAN[["Kafka clean topics<br/>streaming_*<br/>JSON, keyed by PK"]]
    STG[("s3a://staging/*<br/>Parquet change log<br/>every op, incl. DELETE")]
    DLQ[("s3a://dlq/*")]
    MERGE["Nightly MERGE<br/>latest change per key"]
    PINOT[("Pinot<br/>FULL upsert · 2 days")]
    ICE[("Iceberg<br/>full history")]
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

## Pipeline

### Capture

Debezium decodes the WAL through a `pgoutput` replication slot — log-based, so
deletes are captured (polling `last_modified_ts` cannot see them) and ordering is
commit order. `REPLICA IDENTITY FULL` makes UPDATE/DELETE events carry a full
`before` image, not just the key.

Events land on `transactions_streaming.public.<table>`, Avro-encoded in Confluent
wire format: `[0x00][4-byte schema ID][Avro body]`, schema registered as
`<topic>-value`. Envelope: `before`, `after`, `op` (`c`/`u`/`d`/`r`),
`source.ts_ms`, `ts_ms`. `source.ts_ms` (source commit time, not ingest time) is
the ordering authority downstream.

All 10 topics are pre-created with `retention.ms=3d`;
`auto.create.topics.enable=false` on the broker.

### Process

Spark reads each CDC topic with `startingOffsets=earliest`, keeping `value` as
`BinaryType` (a string cast corrupts Avro bytes), strips the 5-byte header and
decodes against the schema fetched at startup. Three sinks per entity:

| Sink | Destination | Contents |
|---|---|---|
| Clean | Kafka `streaming_<entity>` | `after` image flattened, `date` derived from `last_modified_ts`, key = PK, JSON |
| Change log | `s3a://staging/<entity>` | all ops + `cdc_op`, `cdc_ts_ms`, `kafka_offset`; Parquet partitioned by processing `date` |
| DLQ | `s3a://dlq/<entity>` | decoded rows with null PK, `raw_value` base64 |

Checkpoints at `s3a://checkpoints/{kafka,staging,dlq}/<entity>`. The clean stream
drops deletes (Pinot applies them via upsert); the change log keeps them, taking
the row image from `before`, which is what makes it independently replayable.

Decode is FAILFAST — an undecodable record fails its entity rather than landing
in the DLQ. The DLQ holds only rows that decoded but carry no PK: a pipeline
defect fails loudly, a data defect is quarantined.

**Failure isolation:** 15 queries run under 5 per-entity supervisors. One
entity's failure stops its own 3 queries; the other 4 entities keep running.

### Hot store

Pinot REALTIME tables consume `streaming_*` directly — `consumer.type=lowlevel`,
`KafkaJSONMessageDecoder`, `upsertConfig.mode=FULL` on `primaryKeyColumns`,
`instanceSelectorType=strictReplicaGroup` (required by upsert).
`timeColumnName=last_modified_ts`, segments flush at 24h/100 MB, retention 2 days.

Upsert dedupes *within* a partition, hence the PK key upstream — unkeyed records
round-robin and both versions of a row get served.

Indexing (`transactions`): sorted on `last_modified_ts`, inverted on `user_id`,
`product_id`, `status`, bloom on `transaction_id`, `user_id`.

### Cold store

Nightly at `MERGE_AT` (01:00) a scheduler container submits the merge:

1. Read `s3a://staging/<entity>` partitions where `date > cdc.last-merged-date`.
2. Exclude today's open partition (`--include-today` overrides).
3. Dedupe per key: `cdc_ts_ms` desc, `kafka_offset` desc as tiebreak.
4. `MERGE INTO lakehouse.cdc.<entity>` — DELETE on `cdc_op='d'`, else upsert,
   every branch guarded by `s.cdc_ts_ms >= t.cdc_ts_ms`.
5. Advance the `cdc.last-merged-date` table property.

Staging partitions by **processing** date, so a change arriving after its event
date (restart over midnight, replay, backfill) lands in an unconsolidated
partition rather than a finalised one.

### Serve

Trino mounts `pinot.default.*` and `iceberg.cdc.*`, exposing `iceberg.serving.*`:
all Pinot rows `UNION ALL` Iceberg rows whose PK is absent from Pinot, tagged
`served_from`.

The boundary is an anti-join on PK, not a date predicate — Pinot's `date` derives
from `last_modified_ts` (generator local clock), staging from `current_date()`
on the driver (UTC), so a date split double-counts or drops rows under skew.
Hot window (2d) > merge interval (1d), so a key leaves Pinot only once it is in
Iceberg.

---

## Measured throughput

One host (WSL2, Docker Compose), single-partition topics, `spark.cores.max=2`
of 4 cores, Scala streaming job in client mode. Seeded with
`--transactions 1000000`; each transaction pairs with a shipping, so
**2,000,180 rows**.

| Stage | Sustained rate | Note |
|---|---|---|
| Postgres insert | **8,056 rows/s** | 2,000,180 rows in 248s — the bottleneck |
| Debezium → CDC topics | ~4,100 events/s per entity | tracked the source within 10–30k rows |
| Spark → clean topics | ~4,000 events/s per entity | no backlog accumulated |
| Pinot ingestion | ~4,000 rows/s per entity | kept pace for the whole run |

`transactions` and `shippings` stream in parallel, so pipeline-wide that is
**~8,000 CDC events/s** end to end.

**End-to-end latency held flat at 3–5s** — Postgres commit to queryable in
Pinot — for the entire load, i.e. the pipeline consumed as fast as the source
produced rather than falling progressively behind.

Counts reconciled exactly at every stage, with no record reaching the DLQ:

| Entity | Postgres | CDC topic | Clean topic | Pinot |
|---|---|---|---|---|
| transactions | 1,000,000 | 1,000,000 | 1,000,000 | 1,000,000 |
| shippings | 1,000,000 | 1,000,000 | 1,000,000 | 1,000,000 |

These are a floor rather than a ceiling: the source was the limiter, every topic
has one partition, and the job held half the cluster's cores. Draining a
pre-existing Kafka backlog with no source contention bounds it better —
**801,118 events in under 98s (≥8,175 events/s)**.

### Data volume

Bytes per event, measured on disk after the run (so post-compression, including
Kafka's own index and segment overhead):

| Stage | Format | transactions | shippings |
|---|---|---|---|
| CDC topic | Avro envelope — `before` + `after` + source | 467 B | 374 B |
| Clean topic | JSON — `after` plus derived `date` | 432 B | 312 B |
| Staging | Parquet + snappy | 91 B | 59 B |

Written by the 1M run:

| Sink | Volume | Rate |
|---|---|---|
| CDC topics | 802 MB | 3.23 MB/s |
| Clean topics | 709 MB | 2.86 MB/s |
| **Kafka total** | **1,511 MB** | **6.09 MB/s** |
| Staging Parquet | 144 MB | 0.58 MB/s |

That is **868 B per source row across all sinks**.

Two things worth reading off these numbers. The Avro CDC envelope is *larger*
than the JSON clean payload (467 B vs 432 B) despite binary encoding, because it
carries both row images and source metadata where the clean topic carries only
`after` — the envelope costs more than the encoding saves. And Parquet+snappy is
**4.7× smaller** than the equivalent JSON, which is what makes unbounded
retention on the staging archive affordable.

Total footprint afterwards: Kafka **2.1 GB**, MinIO **329 MB** (staging 202,
lakehouse 50, checkpoints 11, DLQ 9), Postgres volume **1.2 GB**. Pinot is
absent from this table because it has no volume — its segments did not survive
the stack coming down.

---

## Guarantees

Transport is at-least-once; correctness comes from key-addressed idempotent
sinks, not distributed transactions.

| Sink | Guarantee | Duplicates |
|---|---|---|
| Parquet / JSON (FileStreamSink) | exactly-once via `_spark_metadata` commit log | n/a |
| Kafka `streaming_*` | at-least-once (no transactional producer) | collapsed by Pinot upsert on PK |
| Pinot | idempotent per key | newest version wins |
| Iceberg MERGE | idempotent per key | older `cdc_ts_ms` discarded |

Ordering: PK keying puts all versions of a row in one partition; total order per
key is reconstructed at merge from `cdc_ts_ms` + `kafka_offset`.

Schema handling — one subject per topic, resolved once per entity at startup
rather than per record:

| Change | Effect |
|---|---|
| Additive | decodes against held schema; new field appears after restart |
| Incompatible | `from_avro` raises → entity fails → alert |
| Removal | decodes; field reads null |

---

## Replay & retention

| Scope | Mechanism | Window |
|---|---|---|
| Reprocess stream | delete `s3a://checkpoints/<sink>/<entity>` | 3 days (Kafka retention) |
| Rebuild cold history | re-merge from `s3a://staging/` | full archive |
| Rebuild everything | drop replication slot → re-snapshot | source of truth |

| Layer | Retention |
|---|---|
| PostgreSQL | unbounded (system of record) |
| Kafka CDC + clean topics | 3 days |
| Pinot | 2 days |
| `s3a://staging/` change log | unbounded |
| Iceberg | unbounded |

Durable across restart: Postgres data, Kafka topics + Connect offsets, stream
checkpoints, staging, DLQ, Iceberg catalog, and the replication slot (retained
deliberately — dropping it forces a re-snapshot). Ephemeral: Pinot/ZooKeeper
cluster state, rebuilt idempotently by `start_pipeline.sh`.

---

## Observability

A connector reports `RUNNING` while its task is `FAILED` and CDC stops silently,
so alerts target silence, not errors:

| Condition | Rule |
|---|---|
| Connector up, task dead | `sum(kafka_connect_task_status{status="running"}) < 1` |
| Capture lagging | `debezium_postgres_millisecondsbehindsource > 300000` |
| Producer stopped | `increase(kafka_log_end_offset{topic=~"transactions_streaming.*"}[15m]) == 0` |
| Merge stopped running | `time() - iceberg_merge_last_success_timestamp_seconds > 129600` |
| Merge failing | `iceberg_merge_last_exit_code != 0` |
| Memory pressure | `jvm_memory_used_bytes{area="heap"} / jvm_memory_max_bytes{area="heap"} > 0.9` |

Scraped: Kafka + Debezium (JMX javaagent), Pinot controller/broker/server
(bundled agent), Spark master/workers/driver (`PrometheusServlet`), Trino, MinIO.
The batch merge has no scrapeable endpoint, so it pushes exit code, duration and
last-success timestamp to Pushgateway — making "the job stopped running"
detectable. The streaming job logs structured JSON per batch (`query`,
`batch_id`, `input_rows`, `rows_per_sec`, `batch_duration_ms`).

---

## Running

```bash
# 1. one-time setup
cp .env.example .env                                    # Postgres/MinIO creds, SMTP, Superset key
bash script/download_jars.sh                            # S3A, Kafka, Avro, Iceberg JARs (jars/ is gitignored)
docker build -t spark-cluster:3.1.3 -f Dockerfile.spark .   # compose references this tag, has no build step
bash script/download_debezium_avro_plugin.sh            # Avro converter, absent from debezium/connect

# 2. stack up — idempotent: containers, MinIO buckets, Debezium connector, Pinot schemas + tables
bash script/start_pipeline.sh

# 3. streaming job and generator (foreground, separate terminals)
bash script/spark_extract_data_script.sh
pip install -r requirements.txt && python src/main.py --continuous

# 4. first lakehouse load (afterwards runs nightly at 01:00)
bash script/run_iceberg_merge.sh --include-today
bash script/create_trino_views.sh

# teardown — volumes preserved, CDC resumes without re-snapshot
bash script/stop_pipeline.sh
```

Unit tests: `pip install -r requirements-test.txt && pytest tests/ -v` — 13 cases
over the pure transforms (decode, good/bad split, delete row-image, date
derivation, PK keying, dedupe), pinned to `pyspark==3.1.3` in CI. Mirrored Scala
suite runs in `script/build_scala_app.sh`.

---

## Endpoints

| URL | Service | Use for |
|---|---|---|
| http://localhost:9000 | Pinot Controller | real-time SQL (last 2 days); schema/table admin, segment state |
| http://localhost:8088 | Trino | unified hot+cold SQL over `iceberg.serving.*` |
| http://localhost:8089 | Superset | dashboards over Trino ("E-commerce overview") |
| http://localhost:3000 | Grafana | "Pipeline health" + "Resources" dashboards (`admin`/`admin`) |
| http://localhost:9099 | Prometheus | targets, metrics, alert rule state |
| http://localhost:9094 | Alertmanager | firing alerts, silences |
| http://localhost:9091 | Pushgateway | nightly merge exit code / last success |
| http://localhost:10001 | MinIO Console | staging Parquet, DLQ, checkpoints, lakehouse |
| http://localhost:9090 | Spark Master UI | workers, running applications |
| http://localhost:4040 | Spark driver UI | streaming query progress (only while the job runs) |
| http://localhost:8081 | Schema Registry | Avro subjects and versions |
| http://localhost:8093 | Debezium Connect REST | connector **and task** status, restart |
| http://localhost:8181 | Iceberg REST catalog | catalog API |
| `localhost:9092` | Kafka | external listener (internal: `broker:29092`) |
| `localhost:5432` | PostgreSQL | source DB `transactions_db` |
| http://localhost:9021 | Control Center | topic/message inspection — `--profile tools` |
| http://localhost:8080 | Debezium UI | connector config — `--profile tools` |

MinIO's API is on 10000 because Pinot's controller holds 9000. Spark worker-a
publishes no UI port — it collided with Pushgateway on 9091 and aborted
`docker compose up`; Prometheus still scrapes it internally, and the master UI
links to it. Worker-b holds 9093, which is why Alertmanager sits on 9094 and
Prometheus on 9099 (Spark master owns 9090).

---

## Layout

```
apps/        streaming job, transforms, Iceberg merge
scala-app/   Scala port (Maven, ScalaTest)
src/         Faker generator → PostgreSQL
sql/         replica identity + status triggers
pinot/       schemas + REALTIME table configs
trino/       catalogs + serving views
superset/    config, bootstrap, dashboards-as-code
monitoring/  Prometheus, Alertmanager, Grafana, JMX configs
script/      setup, start/stop, operational scripts
tests/       pytest unit tests (CI)
docs/        operational reference
```

## License

MIT
