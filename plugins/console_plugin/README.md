# console_plugin

A reference plugin for `ai_nn_controller` that emits structured events through the
framework observability API.

This is the **reference implementation** — the minimum required structure for any
plugin in the ecosystem. Real plugins replace `emit` with SDK calls to
InfluxDB, MLflow, Prometheus, ModelRDB, etc.

## Install

```bash
pip install -e plugins/console_plugin/
```

## API

| Method | Description |
|---|---|
| `emit(event, level="INFO", **fields)` | Emit a structured, redacted event |

## Usage in a control app

```python
from ai_nn_controller import AicApp, aic_app

@aic_app(name="MyApp")
class MyApp(AicApp):
    required_plugins = ["ConsolePlugin"]
    read_measurements = {3: ["gain", "power"]}

    @classmethod
    def process(cls, measurements):
        console = cls.plugins["ConsolePlugin"]
        latest = measurements.get(3, [{}])[-1]
        with cls.obs.observe("store_measurement", node_id=3):
            console.emit("measurement_received", node_id=3, data=latest)
```

## Entry-point group

Plugins are discovered via the `ai_nn_controller.plugin_init` entry-point group.
This reference distribution uses a uniquely named one-file module,
`console_plugin.py`, and declares its plugin class directly:

```toml
[project.entry-points."ai_nn_controller.plugin_init"]
console_plugin = "console_plugin:ConsolePlugin"
```

The entry-point name is an opaque bundle name. Legacy colon-form names such as
`"console_plugin:aic_plugin"` are intentionally rejected.

If `console-plugin` is not installed, any control app that declares
`required_plugins = ["ConsolePlugin"]` will raise a `RuntimeError` at controller
startup with a clear message listing what is missing.

## Upgrading from the earlier Console plugin

Upgrade the controller and Console plugin together. In the `ai_nn_controller.plugin_init` entry-point group, use an ordinary bundle name such as `console_plugin` and set its value to `console_plugin:ConsolePlugin`. The old colon-form entry-point name is not supported. Replace uses of `log` or `log_event` with `emit(event, level="INFO", **fields)` and review how your application maps each event field.

The controller core and Console package declare Python 3.9 or later. The ModelarDB, SlicesMRS and TMF915 integration packages declare Python 3.10 or later.
