# Real-Time E-Commerce Data Warehouse

A local, end-to-end streaming data platform: row-level changes in PostgreSQL are
captured with Debezium, streamed through Kafka, transformed by Spark Structured
Streaming, and served from a **hot** real-time store (Apache Pinot) alongside a
**cold** lakehouse (Apache Iceberg) — unified behind a single set of Trino views
and visualised in Superset, with the whole stack instrumented by
Prometheus/Grafana/Alertmanager.

Everything runs on Docker Compose on one machine.

---

## Architecture

```mermaid
flowchart LR
    GEN["src/main.py<br/>Faker generator<br/>INSERT · UPDATE · DELETE"]
    PG[("PostgreSQL<br/>transactions_db<br/>wal_level=logical")]
    DBZ["Debezium<br/>Kafka Connect<br/>pgoutput"]
    SR["Schema Registry<br/>Avro value schemas"]
    CDCT[["Kafka — CDC topics<br/>transactions_streaming.public.*<br/>Avro envelope"]]
    SPK["Spark Structured Streaming<br/>apps/extract_data.py<br/>decode · split · fan out<br/>3 queries × 5 entities"]
    CLEAN[["Kafka — clean topics<br/>streaming_*<br/>JSON, keyed by PK"]]
    STG[("MinIO · s3a://staging/*<br/>Parquet, partitioned by date<br/>all ops, incl. DELETE")]
    DLQ[("MinIO · s3a://dlq/*<br/>undecodable / null-PK rows")]
    CKPT[("MinIO · s3a://checkpoints/*")]
    MERGE["Nightly MERGE<br/>apps/merge_to_iceberg.py<br/>latest change per key"]
    PINOT[("Apache Pinot<br/>REALTIME tables<br/>FULL upsert · 2-day retention")]
    ICE[("Iceberg lakehouse<br/>s3://lakehouse/warehouse<br/>REST catalog")]
    TRINO["Trino<br/>iceberg.serving.*<br/>hot ∪ cold views"]
    BI["Superset<br/>E-commerce overview"]

    GEN --> PG
    PG -- "logical replication slot" --> DBZ
    DBZ <-. "register / resolve" .-> SR
    DBZ -- "Avro" --> CDCT
    CDCT --> SPK
    SR -. "schema fetched<br/>once at startup" .-> SPK
    SPK -. "offsets" .-> CKPT

    SPK -- "valid rows" --> CLEAN
    SPK -- "raw change archive" --> STG
    SPK -- "bad rows" --> DLQ

    CLEAN --> PINOT
    STG --> MERGE
    MERGE --> ICE

    PINOT -- "recent keys<br/>(hot)" --> TRINO
    ICE -- "everything else<br/>(cold)" --> TRINO
    TRINO --> BI
```

### How data moves

1. **Generate** — `src/main.py` seeds PostgreSQL with synthetic users, products,
   payments, transactions and shippings via Faker, then (with `--continuous`)
   keeps issuing a weighted mix of INSERT/UPDATE/DELETE so CDC never goes idle.
2. **Capture** — PostgreSQL runs with `wal_level=logical` and
   `REPLICA IDENTITY FULL` on every table, so Debezium sees complete before- and
   after-images. Change events are serialised as **Avro** against the Schema
   Registry and published to `transactions_streaming.public.<table>`.
3. **Transform** — the Spark job starts **three streaming queries per entity**
   (15 in total), each entity supervised independently so a decode failure on one
   topic cannot take down the other four:
   - **clean topic** — the Debezium `after` image, flattened, with a derived
     `date` column, keyed by primary key, written as JSON to `streaming_<entity>`.
   - **staging archive** — every change flattened with `cdc_op`, `cdc_ts_ms` and
     `kafka_offset`, including DELETEs (whose row image comes from `before`),
     written as Parquet partitioned by *processing* date.
   - **dead-letter queue** — rows that decoded but carry a null primary key,
     base64-encoded so the JSON sink can write them.
4. **Serve hot** — Pinot consumes the clean topics into REALTIME tables with
   `FULL` upsert mode, so UPDATEs and DELETEs are reflected in query results.
   Retention is 2 days.
5. **Serve cold** — a scheduler container submits `merge_to_iceberg.py` once a
   day. It reduces staging to the latest change per key and `MERGE`s it into
   Iceberg — deleting on `cdc_op = 'd'`, and only ever applying a change whose
   `cdc_ts_ms` is at least as new as the stored one, which makes re-runs
   idempotent. The last merged date is kept as a table property.
6. **Unify** — `iceberg.serving.*` views return every Pinot row plus the Iceberg
   rows whose key Pinot no longer has, tagged with a `served_from` column. The
   split is by key rather than by date, so it stays correct even though Pinot's
   `date` comes from the generator's local clock and staging partitions use
   Spark's UTC clock.

### Kafka topic naming

| Stage | Topic pattern | Format |
|---|---|---|
| Debezium CDC | `transactions_streaming.public.<table>` | Avro (Confluent wire format) |
| Spark output | `streaming_<entity>` | JSON, key = primary key |

All ten data topics are pre-created with an explicit 3-day retention; auto topic
creation is disabled on the broker.

---

## Data model

```mermaid
erDiagram
    users {
        uuid user_id PK
        varchar full_name
        char sex
        varchar address
        varchar phone_number
        varchar birthdate
        varchar email
        varchar job
        varchar last_modified_ts
        varchar status
    }
    products {
        uuid product_id PK
        varchar product_name
        varchar category
        float unit_price
        varchar merchant_name
        float rating
        varchar last_modified_ts
        varchar status
    }
    payments {
        uuid payment_id PK
        varchar payment_method
        varchar currency
        varchar last_modified_ts
        varchar status
    }
    shippings {
        uuid shipping_id PK
        varchar shipping_address
        float shipping_cost
        varchar shipping_status
        varchar last_modified_ts
        varchar status
    }
    transactions {
        uuid transaction_id PK
        uuid user_id FK
        uuid product_id FK
        uuid payment_id FK
        uuid shipping_id FK
        int quantity
        int discount
        varchar last_modified_ts
        varchar status
    }

    users    ||--o{ transactions : places
    products ||--o{ transactions : "ordered in"
    payments ||--o{ transactions : "paid by"
    shippings ||--|| transactions : ships
```

`last_modified_ts` is the time column everywhere — Pinot sorts and ages segments
by it, and Spark parses it with the format `yyyy-MM-dd HH:mm:ss.SSSSSS` to derive
the `date` partition column.

---

## Repository layout

```
apps/                    Spark jobs (mounted into every Spark container)
  extract_data.py        streaming job entrypoint + per-entity supervisor
  helper.py              pure DataFrame transforms + streaming sources/sinks
  schema_registry.py     fetches the Avro value-schema per CDC topic
  merge_to_iceberg.py    nightly staging → Iceberg MERGE
  credential.py          MinIO keys from the environment
scala-app/               Scala port of the streaming job (Maven, ScalaTest)
src/                     Faker data generator (SQLAlchemy models + driver)
sql/                     REPLICA IDENTITY FULL + status triggers
pinot/                   Pinot schemas and REALTIME table definitions
trino/                   catalog properties + the hot∪cold serving views
superset/                Superset config, bootstrap, dashboards-as-code
monitoring/              Prometheus scrape config + rules, Alertmanager
                         template, Grafana provisioning + dashboards, JMX configs
script/                  setup, start/stop, and operational scripts
tests/                   pytest unit tests for the transforms (run in CI)
Dockerfile.spark         the spark-cluster:3.1.3 image
docker-compose.yml       the whole stack
```

---

## Prerequisites

- Docker and Docker Compose
- Python 3.9+ on the host (only to run the data generator)
- Roughly 12–16 GB of RAM available to Docker — every service has an explicit
  `mem_limit` and JVM heap cap, but the full stack is large

---

## Quick start

### 1. Configure secrets

```bash
cp .env.example .env
# then edit: Postgres + MinIO credentials, SMTP settings for email alerts,
# and a Superset secret key:  openssl rand -base64 42
```

The MinIO values in `.env` **must match** `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD`
in `docker-compose.yml`.

### 2. Download JARs and build the Spark image

`jars/` is gitignored and `docker-compose.yml` references `spark-cluster:3.1.3`
as a pre-built tag with no `build:` step — so both steps are manual, and the
image must be rebuilt whenever the JAR set changes:

```bash
bash script/download_jars.sh        # S3A, Kafka, Avro and Iceberg JARs
docker build -t spark-cluster:3.1.3 -f Dockerfile.spark .
```

### 3. Fetch the Avro converter for Debezium

The upstream `debezium/connect` image ships only Debezium's own connectors, not
Confluent's Avro converter:

```bash
bash script/download_debezium_avro_plugin.sh
```

### 4. Bring the stack up

```bash
bash script/start_pipeline.sh
```

This is idempotent and safe to re-run. It downloads the JMX exporter, renders the
Alertmanager config from `.env`, starts every container, creates the MinIO
buckets (`checkpoints`, `dlq`, `staging`, `lakehouse`), waits for health checks,
registers the Debezium connector if it isn't already registered, and creates the
Pinot schemas and tables if they don't already exist.

### 5. Start the streaming job and the generator

These two run in the foreground, in their own terminals:

```bash
# terminal 2 — Spark streaming job (restarts itself if it exits)
bash script/spark_extract_data_script.sh

# terminal 3 — seed, then keep emitting changes
pip install -r requirements.txt
python src/main.py --continuous
```

Without `--continuous` the generator seeds once and exits; with it, it keeps
issuing changes every `--interval` seconds (default 5) until Ctrl+C.

### 6. Populate the lakehouse

```bash
bash script/run_iceberg_merge.sh --include-today   # merge now, don't wait for 01:00
bash script/create_trino_views.sh                  # needs the Iceberg tables to exist
```

### Shutting down

```bash
bash script/stop_pipeline.sh
```

Stops the streaming job first so it isn't killed mid-write, then brings the stack
down **without** touching volumes: Postgres data, MinIO objects, Kafka topics,
Connect offsets and the Debezium replication slot all survive, so CDC resumes
instead of re-snapshotting. Zookeeper and Pinot have no volumes, so Pinot's
cluster state is rebuilt on the next `start_pipeline.sh`.

---

## Service endpoints

| Service | URL | Notes |
|---|---|---|
| Pinot Controller + Query UI | http://localhost:9000 | real-time SQL |
| Trino | http://localhost:8088 | `iceberg.serving.*` views |
| Superset | http://localhost:8089 | "E-commerce overview" dashboard |
| Grafana | http://localhost:3000 | `admin` / `admin`, folder "Pipeline" |
| Prometheus | http://localhost:9099/targets | |
| Alertmanager | http://localhost:9094 | |
| Pushgateway | http://localhost:9091 | batch-job results |
| MinIO Console | http://localhost:10001 | API on 10000 |
| Spark Master UI | http://localhost:9090 | drivers on 4040–4060 |
| Spark Worker UIs | http://localhost:9091 · :9093 | |
| Schema Registry | http://localhost:8081 | |
| Debezium Connect REST | http://localhost:8093 | |
| Iceberg REST catalog | http://localhost:8181 | |
| Kafka | `localhost:9092` | internal listener `broker:29092` |
| PostgreSQL | `localhost:5432` | `transactions_db` |

Two extra UIs are opt-in, since they are heavy and not needed to run the pipeline:

```bash
docker compose --profile tools up -d     # Control Center :9021, Debezium UI :8080
```

---

## Querying

**Pinot** — freshest data, last 2 days, via the query UI at
<http://localhost:9000>:

```sql
SELECT status, COUNT(*) FROM transactions GROUP BY status;
```

**Trino** — full history across hot and cold storage:

```bash
docker exec -it trino trino
```

```sql
-- where each row is being served from
SELECT served_from, count(*) FROM iceberg.serving.transactions GROUP BY 1;

-- revenue by category, joining the hot and cold views
SELECT p.category,
       sum(t.quantity * p.unit_price * (1 - t.discount / 100.0)) AS revenue
FROM iceberg.serving.transactions t
JOIN iceberg.serving.products p ON p.product_id = t.product_id
GROUP BY p.category
ORDER BY revenue DESC;
```

**Superset** connects through Trino (not Pinot), so its charts cover full
history. The Trino connection, datasets, charts and dashboard are imported from
`superset/assets` on container start, with fixed UUIDs so re-imports overwrite
in place.

---

## Monitoring and alerting

Prometheus scrapes Kafka and Debezium (JMX exporter javaagents), all three Pinot
components (their own bundled agent), Spark master/workers/driver (Spark's
`PrometheusServlet`), Trino, MinIO and the Pushgateway. Two Grafana dashboards
are provisioned: **Pipeline health** (CDC throughput, Debezium lag and task
state, Pinot ingestion, Spark streaming rates) and **Resources** (JVM heap,
MinIO capacity, Trino memory and query load).

Alert rules are deliberately few — each one should mean something is actually
broken:

| Alert | Fires when |
|---|---|
| `TargetDown` | any target except the Spark driver is unscrapeable for 3m |
| `DebeziumTaskNotRunning` | no RUNNING Connect task — CDC has silently stopped |
| `DebeziumLagging` | more than 5 minutes behind Postgres for 10m |
| `JvmHeapNearlyFull` | heap above 90% for 10m |
| `KafkaCdcTopicStalled` | no new CDC events on a topic for 15m |
| `IcebergMergeFailed` | the nightly merge exited non-zero |
| `IcebergMergeStale` | no successful merge in 36h |

Alertmanager emails them. Its config holds an SMTP password, so it is rendered
from `monitoring/alertmanager/alertmanager.yml.template` by
`script/render_alertmanager_config.sh` and gitignored; without a complete `.env`
the script writes a config that accepts and drops alerts, so the stack still
starts and alerts remain visible in Prometheus.

---

## Operations

```bash
# connector status (RUNNING connector + RUNNING task are different things)
curl -s localhost:8093/connectors/postgres-transactions-connector/status | python3 -m json.tool

# list topics  — -e KAFKA_OPTS= is required, see "Pitfalls" below
docker exec -e KAFKA_OPTS= broker kafka-topics --list --bootstrap-server localhost:29092

# inspect the staging archive and the DLQ
docker exec minio sh -c 'mc alias set m http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null; mc ls --recursive m/staging | tail'

# run the merge manually (idempotent; already-merged days are skipped)
bash script/run_iceberg_merge.sh

# verify the scheduled merge without waiting until 01:00
RUN_ON_START=true docker compose up -d pushgateway iceberg-merge-scheduler
curl -s localhost:9091/metrics | grep iceberg_merge

# tail anything
docker compose logs -f <service>
```

### Scala streaming job

`scala-app/` is a feature-equivalent port of the PySpark job. Its reason to
exist is **cluster mode**: with `--deploy-mode cluster --supervise`, Spark
restarts a failed driver itself, instead of relying on the shell retry loop the
client-mode PySpark job needs. It also uses a real `StreamingQueryListener`,
which PySpark 3.1 does not expose.

```bash
bash script/build_scala_app.sh                         # builds in a Maven container
bash script/spark_extract_data_scala_script.sh         # client mode
bash script/spark_extract_data_scala_script.sh cluster # cluster mode + --supervise
```

Both versions currently coexist; the PySpark job is the one in routine use.
Note that under `--supervise`, `stop_pipeline.sh`'s `pkill` only triggers a
restart — stop the driver with
`spark-submit --master spark://spark-master:7077 --kill <driverId>`.

---

## Testing

The pure transformation functions in `apps/helper.py` and the merge logic in
`apps/merge_to_iceberg.py` take and return DataFrames with no I/O, which makes
them unit-testable against a local SparkSession:

```bash
pip install -r requirements-test.txt
pytest tests/ -v
```

CI runs the same suite on every push to `main` and every pull request, on Java 11
and Python 3.9 to match the `spark-cluster:3.1.3` runtime. The Scala suite
(`mvn test`, run by `build_scala_app.sh`) is not yet wired into CI.

---

## Design notes and pitfalls

- **Port 9000 is contested.** Pinot's controller uses it, and so does MinIO's
  *internal* API. MinIO is therefore published on **10000** (API) and **10001**
  (console) on the host.
- **Host port 9091 is double-booked** between `spark-worker-a`'s UI and the
  Pushgateway; whichever container starts second fails to bind it. Remap one of
  them in `docker-compose.yml` if you need both.
- **Kafka CLI tools need `-e KAFKA_OPTS=`.** The broker's JMX exporter is
  configured through `KAFKA_OPTS`, which `kafka-topics` and friends inherit — the
  agent then dies trying to bind a port the broker already holds.
- **Avro schemas are fetched once, at job startup.** An additive schema change
  still decodes against the stale schema but won't surface the new field until
  the job restarts; an incompatible one makes `from_avro` fail fast, which takes
  down that entity's queries and is logged by the supervisor. That is deliberate
  — hard schema drift should fail loudly rather than be absorbed into the DLQ.
- **Checkpoints live in MinIO** under `s3a://checkpoints/`. A restarted job
  resumes from them; delete the path to reprocess from the beginning.
- **Staging is partitioned by processing date, not event date**, so a change that
  arrives late (for example, the job was down over midnight) lands in a partition
  that hasn't been merged yet rather than one that has.
- **Kafka retention only bounds replay.** Three days is applied uniformly; the
  source of truth is Postgres, and replayability beyond that window comes from
  the raw Parquet staging archive.
- **Pinot instance IDs are pinned to container hostnames**, so restarts don't
  leave orphaned Helix instances behind.
- **Superset's metadata is SQLite** on a named volume — fine for a single-user
  dev stack; a production deployment would use Postgres-backed metadata and
  Celery workers.

---

## License

Released under the MIT License.
