# Operations

Setup, endpoints, day-to-day commands and known sharp edges. For *why* the
pipeline is built this way, see the [README](../README.md).

---

## Prerequisites

- Docker and Docker Compose
- Python 3.9+ on the host (only to run the data generator)
- Roughly 12–16 GB of RAM available to Docker — every service has an explicit
  `mem_limit` and JVM heap cap, but the full stack is large

---

## First-time setup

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

---

## Running

```bash
bash script/start_pipeline.sh                   # terminal 1: the whole stack
bash script/spark_extract_data_script.sh        # terminal 2: streaming job
pip install -r requirements.txt
python src/main.py --continuous                 # terminal 3: data generator
```

`start_pipeline.sh` is idempotent and safe to re-run. It downloads the JMX
exporter, renders the Alertmanager config from `.env`, starts every container,
creates the MinIO buckets (`checkpoints`, `dlq`, `staging`, `lakehouse`), waits
for health checks, registers the Debezium connector if it isn't already
registered, and creates the Pinot schemas and tables if they don't already exist.

The generator seeds once and exits unless given `--continuous`, which keeps
issuing a weighted mix of INSERT/UPDATE/DELETE every `--interval` seconds
(default 5) until Ctrl+C.

### Populate the lakehouse

The merge runs nightly at 01:00, but the first one can be forced:

```bash
bash script/run_iceberg_merge.sh --include-today   # merge now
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
| Spark Worker UI | http://localhost:9093 | worker-b only; worker-a publishes no UI port (see Sharp edges) |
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

**Pinot** — freshest data, last 2 days, via the query UI at <http://localhost:9000>:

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

### Kafka topics

| Stage | Topic pattern | Format |
|---|---|---|
| Debezium CDC | `transactions_streaming.public.<table>` | Avro (Confluent wire format) |
| Spark output | `streaming_<entity>` | JSON, key = primary key |

All ten data topics are pre-created with an explicit 3-day retention; auto topic
creation is disabled on the broker.

---

## Monitoring

Prometheus scrapes Kafka and Debezium (JMX exporter javaagents), all three Pinot
components (their own bundled agent), Spark master/workers/driver (Spark's
`PrometheusServlet`), Trino, MinIO and the Pushgateway. Two Grafana dashboards
are provisioned: **Pipeline health** (CDC throughput, Debezium lag and task
state, Pinot ingestion, Spark streaming rates) and **Resources** (JVM heap,
MinIO capacity, Trino memory and query load).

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

## Common commands

```bash
# connector status (RUNNING connector + RUNNING task are different things)
curl -s localhost:8093/connectors/postgres-transactions-connector/status | python3 -m json.tool

# list topics  — -e KAFKA_OPTS= is required, see "Sharp edges" below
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

---

## The Scala job

`scala-app/` is a feature-equivalent port of the PySpark streaming job, built in
a Maven container so no JVM is needed on the host:

```bash
bash script/build_scala_app.sh                         # builds + runs ScalaTest
bash script/spark_extract_data_scala_script.sh         # client mode
bash script/spark_extract_data_scala_script.sh cluster # cluster mode + --supervise
```

Both versions coexist and the PySpark job is the one in routine use. Known
follow-ups before the Python version can be retired:

- cluster mode moves the driver to a worker, which breaks the `spark-master:4040`
  Prometheus scrape target
- `stop_pipeline.sh` uses `pkill`, which under `--supervise` just triggers a
  restart; it needs `spark-submit --kill <driverId>`
- CI runs pytest only; the Scala suite isn't wired in
- `helper.py` still holds a second copy of the CDC logic

---

## Testing

```bash
pip install -r requirements-test.txt
pytest tests/ -v
```

CI runs the same suite on every push to `main` and every pull request, on Java 11
and Python 3.9 to match the `spark-cluster:3.1.3` runtime.

---

## Sharp edges

- **Port 9000 is contested.** Pinot's controller uses it, and so does MinIO's
  *internal* API. MinIO is therefore published on **10000** (API) and **10001**
  (console) on the host.
- **`spark-worker-a` publishes no web UI port.** It used to map host 9091, which
  Pushgateway also claims; Pushgateway starts earlier in the dependency order, so
  worker-a failed to bind and `docker compose up` aborted for the entire stack,
  leaving Debezium, both Pinot query components and Superset in `Created`.
  Prometheus scrapes the worker at `worker-a:8080` over the compose network, so
  only direct browser access was lost — use the master UI on 9090.
- **`trino` waits on `iceberg-rest` with `condition: service_healthy`, but
  `iceberg-rest` defines no healthcheck.** `start_pipeline.sh` also calls
  `wait_healthy iceberg-rest`, which can only read an empty status.
- **Kafka CLI tools need `-e KAFKA_OPTS=`.** The broker's JMX exporter is
  configured through `KAFKA_OPTS`, which `kafka-topics` and friends inherit — the
  agent then dies trying to bind a port the broker already holds.
- **Checkpoints live in MinIO** under `s3a://checkpoints/`. A restarted job
  resumes from them; delete the path to reprocess from the beginning.
- **Pinot instance IDs are pinned to container hostnames**, so restarts don't
  leave orphaned Helix instances behind.
