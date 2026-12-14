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
Characters that Prometheus does not allow in names, such as `.` and `-`, become `_`.
A label key that Prometheus would reject is given a valid form (`1st` becomes `_1st`).
If one name is used for two kinds, its family is typed `untyped`.
`aic_metrics_dropped_series_total` counts the series that the registry refused because
of its cardinality limit.

## API

Apps that list `required_plugins = ["Prometheus"]` can call:

| Method | Description |
|---|---|
| `push_metric(name, value, labels=None)` | Set a gauge with exactly these labels; returns `False` if the cardinality limit dropped it |
| `get_metric(name, labels=None)` | Value of the counter or gauge with exactly these labels, or `None` |
| `render()` | The current metrics as Prometheus text |

Unlike `cls.obs.metrics`, `push_metric` does not add the app's name as a label.
