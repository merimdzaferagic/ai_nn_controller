# prometheus_plugin

`PrometheusPlugin` is a monitoring plugin that serves the controller's metrics in the
Prometheus text format (version 0.0.4), so Prometheus can scrape them.

It serves the same process-local metrics as the REST API's `GET /metrics` (JSON): the
framework's operation metrics and everything apps and plugins record through
`cls.obs.metrics`. They are served on a port of their own, which has no other routes.
The API port also serves the REST control endpoints and MCP, which have no
authentication. Prometheus can scrape the metrics port without that port being exposed.

The plugin uses only the Python standard library. To use a different metrics backend,
replace this plugin with another one; the controller does not change.

## Install

```bash
pip install plugins/prometheus_plugin/
```

The controller connects every installed plugin at startup, so installing the package
turns the listener on. Apps do not need to list it in `required_plugins`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `PROMETHEUS_METRICS_PORT` | `9000` | Port to listen on; `0` picks a free port |
| `PROMETHEUS_METRICS_HOST` | `0.0.0.0` | Address to bind |

An invalid port, or a port already in use, makes `connect()` fail, so the controller
refuses to start.

## Serving metrics from the controller container

In the control app's `Dockerfile`, after the framework and before the app:

```dockerfile
COPY plugins/prometheus_plugin/ /prometheus_plugin/
RUN pip install --no-cache-dir /prometheus_plugin
```

In `docker-compose.yml`, install it in the startup command and publish its port:

```yaml
aic_server:
  volumes:
    - ./plugins/prometheus_plugin/:/prometheus_plugin
  environment:
    - PROMETHEUS_METRICS_PORT=9000
  ports:
    - "127.0.0.1:8000:8000"   # REST and MCP: local only
    - "9000:9000"             # metrics: for Prometheus
  command: >
    sh -c "sleep 25
    && pip install --no-cache-dir /ai_nn_controller
    && pip install --no-cache-dir /prometheus_plugin
    && pip install --no-cache-dir /app
    && python3 aic_app.py --verbose"
```

```yaml
# prometheus.yml
scrape_configs:
  - job_name: aic
    static_configs:
      - targets: ["aic-host:9000"]
```

## Exposition format

Counters and gauges keep their kind. A timing becomes a summary (`<name>_sum`,
`<name>_count`) plus the gauges `<name>_min`, `<name>_max` and `<name>_latest`.
Each valid plain family name has one owner: counters ending in `_total`, timings
ending in `_seconds`, and gauges otherwise. This keeps names stable when another
kind appears or disappears. Other kinds, invalid names, names beginning with
`aic_encoded_`, `__` or `scrape_`, `up`, generated timing sample names
(`_seconds_sum/count/min/max/latest`), and the diagnostic
`aic_metrics_dropped_series_total` use `aic_encoded_<kind>_<hex>` (with
`_total` appended for counters). Hex encodes the complete original UTF-8 name.
Only the exporter emits the literal diagnostic, which counts registry drops.

Ordinary label keys and values pass through. Invalid keys, keys starting with
`__`, `exported_` or `aic_encoded_`, and `job`, `instance`, `le` and `quantile`
use `aic_encoded_key_<hex>` so all original dimensions survive scraping.
Empty values, values starting with the escape prefix, and values containing
C0 controls other than newline or unpaired surrogates use `aic_encoded_<hex>`
(UTF-8 with surrogate pass-through). Quotes, newlines and backslashes otherwise
use standard exposition escaping. All mappings depend only on the source series.

## API

Apps that list `required_plugins = ["Prometheus"]` can call:

| Method | Description |
|---|---|
| `push_metric(name, value, labels=None)` | Set a gauge with exactly these labels; returns `False` if the cardinality limit dropped it |
| `get_metric(name, labels=None)` | Value of the counter or gauge with exactly these labels, or `None` |
| `render()` | The current metrics as Prometheus text |

Unlike `cls.obs.metrics`, `push_metric` does not add the app's name as a label.
