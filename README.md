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
| Transport | Kafka (KRaft, no ZooKeeper for broker metadata) | cp-kafka 7.4.0 |
| Schemas | Confluent Schema Registry | 7.4.0 |
| Processing | Spark Structured Streaming (PySpark + Scala port) | 3.1.3 |
| Object store | MinIO (S3A) | latest |
| Hot store | Apache Pinot (REALTIME, `FULL` upsert) | latest |
| Lakehouse | Apache Iceberg + REST catalog | 1.10.1 / iceberg-spark-runtime 1.3.1 |
| Query | Trino | 483 |
| BI | Superset | 4.1.1 |
| Monitoring | Prometheus / Grafana / Alertmanager / Pushgateway | 3.5.0 / 11.6.1 / 0.28.1 / 1.11.1 |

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

### Sinks

Each CDC topic is read once and fanned out to three sinks:

| Sink | Path / topic | Contents | Consumer |
|---|---|---|---|
| Kafka | `streaming_<entity>` | `after` image, flattened, key = PK, JSON | Pinot |
| Parquet | `s3a://staging/<entity>` | all ops + `cdc_op`, `cdc_ts_ms`, `kafka_offset`, partitioned by `date` | nightly merge |
| JSON | `s3a://dlq/<entity>` | decoded rows with null PK, base64 `raw_value` | manual inspection |

Checkpoints: `s3a://checkpoints/{kafka,staging,dlq}/<entity>`.
Kafka retention: 3 days, all 10 data topics, pre-created with
`auto.create.topics.enable=false` on the broker.

---

## Design decisions

### CDC from the WAL, not dual-writes or polling

`REPLICA IDENTITY FULL` on all five tables, so Debezium emits a full
before-image. DELETEs carry a row image and can be replayed, not just observed.

- Dual-writes drift when one write commits and the other fails.
- Polling `last_modified_ts` cannot see deletes.
- Cost: a replication slot retains WAL while consumers are behind.

### Hot/cold union is an anti-join on PK, not a date predicate

`trino/views.sql` — all Pinot rows, plus Iceberg rows whose key Pinot lacks:

```sql
SELECT transaction_id, ..., 'pinot' AS served_from
FROM pinot.default.transactions
UNION ALL
SELECT c.transaction_id, ..., 'iceberg'
FROM iceberg.cdc.transactions c
WHERE NOT EXISTS (
  SELECT 1 FROM pinot.default.transactions h WHERE h.transaction_id = c.transaction_id
);
```

A date-boundary split is incorrect here: Pinot's `date` is derived from
`last_modified_ts` (generator's local clock), while staging partitions use
`current_date()` on the Spark driver (UTC). Rows near the boundary would be
double-counted or dropped depending on clock skew. The anti-join holds under any
skew, and keeps serving if the merge stops running.

### Idempotent MERGE guarded on `cdc_ts_ms`

Reduce staging to one row per key, then merge (`apps/merge_to_iceberg.py`):

```python
window = Window.partitionBy(pk).orderBy(col("cdc_ts_ms").desc(), col("kafka_offset").desc())
```

```sql
MERGE INTO <target> t USING <staged_changes> s ON t.<pk> = s.<pk>
WHEN MATCHED AND s.cdc_op  = 'd' AND s.cdc_ts_ms >= t.cdc_ts_ms THEN DELETE
WHEN MATCHED AND s.cdc_op != 'd' AND s.cdc_ts_ms >= t.cdc_ts_ms THEN UPDATE SET ...
WHEN NOT MATCHED AND s.cdc_op != 'd' THEN INSERT (...) VALUES (...)
```

- `kafka_offset` breaks ties within the same `ts_ms`.
- The `>=` guard makes re-runs no-ops and blocks older changes from overwriting newer ones.
- Watermark is `cdc.last-merged-date`, an Iceberg table property — the job reads its own start point.
- Staging partitions by **processing** date (`current_date()`), not event date, so late arrivals land in an unmerged partition.

### `from_avro` FAILFAST; DLQ scoped to null-PK rows

Confluent wire format = 1-byte magic + 4-byte schema ID + Avro body:

```python
avro_body = expr(f"substring(value, {CONFLUENT_WIRE_HEADER_BYTES + 1}, length(value))")
return from_avro(avro_body, avro_schema_json)
```

The schema is fetched per entity once at startup from
`/subjects/<topic>-value/versions/latest`, not resolved per record from the
embedded schema ID.

| Change | Behaviour |
|---|---|
| Additive (new field) | decodes against stale schema; field invisible until restart |
| Incompatible | `from_avro` raises → entity's queries fail → logged by supervisor |
| Decoded, null PK | → DLQ |

Per-record schema-ID resolution (e.g. ABRiS) is the correct general solution;
rejected here because schemas change only when `src/models.py` changes.

### Per-entity failure isolation

One `awaitAnyTermination()` over all 15 queries meant one dead query stopped all
five entities. Each entity now runs its own supervisor thread: on failure its
sibling queries are stopped so the entity fails as a unit, other entities keep
running.

Supervision polls `q.lastProgress` / `q.exception()` rather than registering a
listener:

- `pyspark.sql.streaming.StreamingQueryListener` requires Spark ≥ 3.4; this pins 3.1.3.
- The Py4J proxy workaround fails — `StreamingQueryListener` is a Scala abstract
  class, and Py4J proxies interfaces only (`py4j.Py4JException: ... is not an
  interface and cannot be used as a Python Proxy`).
- The Scala port has the real callback API.

### Kafka messages keyed by PK

```python
df.selectExpr(f"CAST({pk} AS STRING) AS key", "to_json(struct(*)) AS value")
```

Pinot `FULL` upsert dedupes within a partition. Unkeyed records round-robin
across partitions, so two versions of one row can land in different partitions
and both be served. Required for correctness as soon as a topic has > 1
partition.

### DELETE row image from `before`

Debezium nulls `after` on delete, so the staging archive takes the row from
`before` (`apps/helper.py`):

```python
row = when(col("e.op") == "d", col("e.before")).otherwise(col("e.after"))
```

The clean/Pinot path drops deletes instead — Pinot's upsert handles them via the
keyed stream. Kafka's 3-day retention bounds replay; the Parquet archive is what
allows replay past it without re-snapshotting Postgres.

---

## Known limitations

| Limitation | Detail |
|---|---|
| No HA | Single broker, single Pinot server, `replication: 1`, RF 1 throughout. Designed to recover (durable volumes, surviving Connect offsets, resumable checkpoints, idempotent merge), not to stay available. |
| Secrets | `.env` → env vars → Spark configs. No secret manager, no TLS, no auth on Kafka/Trino/Pinot. |
| Cold-path freshness | ~24h (nightly merge). Pinot's 2-day window covers the gap; `IcebergMergeStale` fires at 36h. |
| Schema evolution | Startup-time fetch only (see above). |
| Superset metadata | SQLite on a volume, no Celery workers. |
| Scala port | Builds, passes 10 ScalaTest cases, runs in cluster mode with `--supervise`. Not yet the job in routine use; `helper.py` still holds a second copy of the CDC logic. |
| Pinot/ZooKeeper state | No volumes — cluster state rebuilt by `start_pipeline.sh` on each start. |

---

## Monitoring

A `RUNNING` connector with a `FAILED` task stops CDC silently, so alerting
targets task state, not connector state:

```
sum(kafka_connect_task_status{status="running"}) < 1
```

Prometheus scrapes Kafka and Debezium (JMX javaagent), Pinot
controller/broker/server (bundled agent), Spark master/workers/driver
(`PrometheusServlet`), Trino, MinIO, Pushgateway. The nightly merge pushes
`iceberg_merge_last_exit_code` and `iceberg_merge_last_success_timestamp_seconds`
to Pushgateway, so a merge that stops running alerts on staleness.

Grafana dashboards: **Pipeline health**, **Resources**. Alert rules:
`monitoring/prometheus/rules/pipeline.yml`.

---

## Tests

Transform functions in `apps/helper.py` and `apps/merge_to_iceberg.py` are pure
(DataFrame in, DataFrame out, no I/O), so they run against a local SparkSession:

```bash
pip install -r requirements-test.txt && pytest tests/ -v
```

CI: Java 11 + Python 3.9 + `pyspark==3.1.3`, matching the container runtime.
Scala suite runs via `script/build_scala_app.sh`; not wired into CI.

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
