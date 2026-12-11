Observability
=============

Every ``@aic_app`` and ``@aic_plugin`` class automatically receives ``cls.obs``.
Use its logger for individual events, metrics for counts and values, and
``observe()`` for the duration and outcome of an operation. No console plugin
or external monitoring service is needed. Do not define your own ``obs`` class
attribute: that name is reserved by the decorators.

Logging: What Happened
---------------------

.. code-block:: python

   cls.obs.log.info("command_queued", node_id=8, target_gain=10)
   cls.obs.log.debug("measurement_received", node_id=8, data=latest)
   cls.obs.log.warning("service_unavailable", service="model_registry")
   cls.obs.log.error("model_load_failed", model="candidate")

``BoundLogger`` emits JSON records to stdout with the app or plugin identity,
timestamp, level, event name, and supplied fields. Prefer stable event names
and separate fields over embedding changing values in the event name.
INFO and higher levels are enabled by default. Controller ``verbose=True``
enables DEBUG; the example application's ``--verbose`` flag sets that option.

Conventional credential keys and ``Secret`` objects are redacted in mappings,
lists, and tuples. Arbitrary objects, including dataclasses, are serialized
using their string representation; their attributes are not recursively
redacted. Log a command result's individual fields rather than the whole object.
Redaction cannot recognize an arbitrary secret embedded in a message or
revealed string; avoid passing credentials in free text.

Metrics: How Often and How Much
------------------------------

.. code-block:: python

   cls.obs.metrics.increment("cache_hits_total")
   cls.obs.metrics.gauge("measurement_batch_size", len(measurements))
   cls.obs.metrics.timing("service_duration_seconds", elapsed_seconds)

``BoundMetrics`` adds the app or plugin identity to each metric series:

* ``increment(name, value=1, **labels)`` increases a counter by a nonnegative
  amount; use it for event totals.
* ``gauge(name, value, **labels)`` replaces a current value; use it for queue
  lengths, latest measurements, or other values that can rise and fall.
* ``timing(name, seconds, **labels)`` records nonnegative durations as a summary
  with count, total, minimum, maximum, and latest value.

Values must be finite numbers. Labels must be scalar values. Use labels with
a small set of values, such as a node ID or outcome; keep command IDs, job IDs,
timestamps, and arbitrary request text in logs. Each distinct name/type/label
combination consumes a series. The default registry allows 1,000 series;
new series beyond that limit are dropped and update ``dropped_series``.
Metric writes return ``False`` when a new series is dropped.

With the API enabled, ``GET /metrics`` returns a JSON snapshot. Exact-match
filters are ``name``, ``app``, and ``plugin``; for example,
``/metrics?app=NetworkApp1&name=aic_operations_total``. Metrics live in the
controller process and reset on process exit. There is no metrics MCP tool.

Prometheus
~~~~~~~~~~

The same metrics are available in the Prometheus text format (version 0.0.4):

* ``GET /metrics/prometheus`` on the API port, when the API is enabled.
* ``GET /metrics`` on a separate, metrics-only port, when ``AIC_METRICS_PORT``
  is set (or ``AicController(metrics_port=...)``). ``AIC_METRICS_HOST`` sets its
  address (default ``0.0.0.0``). It also runs without the API.

Prefer the separate port when Prometheus runs on another machine. The API port
also serves the REST control endpoints and MCP, which have no authentication;
the metrics port serves nothing else, so it can be exposed on its own:

.. code-block:: yaml

   aic_server:
     environment:
       - AIC_METRICS_PORT=9000
     ports:
       - "127.0.0.1:8000:8000"   # REST and MCP: local only
       - "9000:9000"             # metrics: for Prometheus

.. code-block:: yaml

   # prometheus.yml
   scrape_configs:
     - job_name: aic
       static_configs:
         - targets: ["aic-host:9000"]

Counters and gauges keep their kind. A timing becomes a summary
(``<name>_sum``, ``<name>_count``) plus gauges ``<name>_min``, ``<name>_max``
and ``<name>_latest``. Characters Prometheus does not allow in names, such as
``.`` and ``-``, become ``_``; a label key that Prometheus would reject gets a
valid form (``1st`` becomes ``_1st``). If one name is used for two kinds, its
family is typed ``untyped``. ``aic_metrics_dropped_series_total`` counts series
refused by the cardinality limit.

Operation Scopes: Duration and Outcome
-------------------------------------

.. code-block:: python

   with cls.obs.observe("load_model", model="candidate"):
       model = cls.plugins["Models"].load_model("candidate")
       cls.obs.log.info("model_loaded")

The scope binds its operation name and fields to logs inside it. On exit it
increments ``aic_operations_total`` and records
``aic_operation_duration_seconds`` with ``operation`` and ``status`` labels.
Success updates metrics silently. Failure records ``status="failure"``, emits
``operation_failed``, and re-raises the exception. It does not recover from
the error. If nested scopes fail, each scope can record its own failure.

Scope fields such as ``model`` appear in contextual logs, but are not
automatically metric labels. Operation metrics use the observer identity,
operation name, and status, keeping their series bounded.

The controller already observes ``process()``, command-result callbacks,
and job-completion callbacks. Agent handlers need an explicit ``observe()``
scope if their operations should be measured. Background workers observe
``job.<method_name>``. Add scopes for meaningful sub-operations, especially slow
plugin calls, rather than wrapping every statement.

Context: Connecting Related Events
----------------------------------

.. code-block:: python

   from ai_nn_controller import bind_context, current_context

   with bind_context(correlation_id="batch-42"):
       cls.obs.log.info("batch_started")
       context_fields = current_context()

``bind_context`` temporarily adds fields and restores the previous context on
exit. ``current_context`` returns a copy. Logs include this context;
``BoundMetrics`` does not automatically copy it into labels. REST requests
accept and echo ``X-Correlation-ID``, replacing missing or invalid values with
a UUID. This does not promise that every subsequent control-loop callback
inherits the HTTP request context. Background jobs explicitly copy the context
present when submitted.

Public Helpers and When to Use Them
----------------------------------

Most application and plugin authors only need ``cls.obs``. The package
``ai_nn_controller.observability`` also exports these building blocks:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Export
     - Purpose and intended caller
   * - ``Observer``
     - Combines logger, metrics, and operation scopes. Construct directly for a custom integration, optionally with an isolated registry.
   * - ``BoundLogger``
     - Logger with fixed identity fields. Normally obtained as ``cls.obs.log``.
   * - ``BoundMetrics``
     - Metrics facade with fixed identity labels. Normally obtained as ``cls.obs.metrics``.
   * - ``MetricRegistry``
     - Thread-safe metric storage with a series limit. Create a separate instance for isolated integrations or tests.
   * - ``GLOBAL_METRICS``
     - Default process-wide registry shared by framework observers and read by ``GET /metrics``.
   * - ``bind_context`` / ``current_context``
     - Add scoped log fields or inspect them; use when an integration needs explicit correlation.
   * - ``structured_log``
     - Low-level contextual JSON logging for framework code without an attached observer.
   * - ``is_log_enabled``
     - Check whether a level is enabled before constructing expensive diagnostic fields.
   * - ``safe_exception``
     - Format exception type/message and optional frame metadata without source lines or local variables. Messages can still contain sensitive text.
   * - ``observer_for``
     - Create an observer bound to a component and name for framework wiring.
   * - ``attach_observer``
     - Attach the reserved ``obs`` interface to a class. Used by decorators; app/plugin code should not call it again.

ConsolePlugin's Role
-------------------

``ConsolePlugin`` remains a reference for plugin packaging, discovery, dependency
declaration, and lifecycle hooks. Its ``emit()`` method uses the same framework
logger, with the plugin's identity. Ordinary app logging uses ``cls.obs.log``
directly. See :doc:`../examples/plugin_example` to explicitly install and use
the reference plugin, and :doc:`developing_plugins` for service adapters.
