Plugin Example
================

This example shows how to write a plugin, declare it as a dependency from a
control application, and wire the two together in Docker.

The Plugin
----------

``plugins/console_plugin/console_plugin.py`` is the repository's reference
plugin implementation — it has no external dependencies and emits through the
framework logger, which makes it useful both as documentation
and as a smoke test for the plugin loading mechanism.

.. code-block:: python

   """
   ConsolePlugin — a small structured-event plugin.

   This is the reference implementation showing the minimum required structure
   for an ai_nn_controller plugin. Real plugins would replace emit()
   with SDK calls to InfluxDB, MLflow, Prometheus, etc.
   """

   from ai_nn_controller.plugin_framework import AicPlugin, aic_plugin


   @aic_plugin(name="ConsolePlugin", plugin_type="generic")
   class ConsolePlugin(AicPlugin):
       """Emits structured messages. No external dependencies."""

       @classmethod
       def connect(cls) -> None:
           cls.obs.log.info("plugin_connected")

       @classmethod
       def disconnect(cls) -> None:
           cls.obs.log.info("plugin_disconnected")

       @classmethod
       def is_healthy(cls) -> bool:
           return True

       @classmethod
       def emit(cls, event: str, level: str = "INFO", **fields) -> None:
           """Emit one structured event using the plugin's bound identity."""
           method = {
               "DEBUG": cls.obs.log.debug,
               "INFO": cls.obs.log.info,
               "WARN": cls.obs.log.warning,
               "WARNING": cls.obs.log.warning,
               "ERROR": cls.obs.log.error,
           }.get(str(level).upper(), cls.obs.log.info)
           method(event, **fields)

Its entry point is declared in ``plugins/console_plugin/pyproject.toml``:

.. code-block:: toml

   [project.entry-points."ai_nn_controller.plugin_init"]
   console_plugin = "console_plugin:ConsolePlugin"

The App That Uses It
----------------------

.. code-block:: python

   """
   aic_app.py - A control application that depends on ConsolePlugin
   """

   from ai_nn_controller.decorators.aic_app import aic_app
   from ai_nn_controller.AicApp import AicApp
   from ai_nn_controller.AicController import AicController

   @aic_app(name="PluginDemo")
   class PluginDemo(AicApp):
       """Monitors node 3 and logs every measurement via ConsolePlugin."""

       aic_app_id = 100
       control_loop_update_time = 2

       # Declares a hard dependency on the ConsolePlugin plugin
       required_plugins = ["ConsolePlugin"]

       read_measurements = {
           3: ["amp1_target_gain", "amp1_gain_tilt"]
       }
       control_functions = {}

       @classmethod
       def process(cls, measurements):
           console = cls.plugins["ConsolePlugin"]

           latest = (measurements.get(3) or [{}])[-1]
           if not latest:
               return

           with cls.obs.observe("publish_measurement", node_id=3):
               console.emit("measurement_received", node_id=3, data=latest)

   if __name__ == "__main__":
       AicController(with_api=True, api_port=8000, verbose=True).run()

Because ``required_plugins = ["ConsolePlugin"]`` is set, ``AicController``
checks at startup that a plugin named ``ConsolePlugin`` was registered by an
entry point. If ``console-plugin`` isn't installed in the app's container,
startup fails fast with::

    RuntimeError: App 'PluginDemo' requires plugins ['ConsolePlugin'] which
    are not registered. Available plugins: (none)

Docker: Install Order
------------------------

Plugins run inside the control application's own container/process — install
the framework, then the plugin, then the app itself:

.. code-block:: dockerfile

   FROM python:3.9-slim

   # 1. Framework
   COPY controller_components/ai_nn_controller/ /tmp/ai_nn_controller/
   RUN pip install --no-cache-dir /tmp/ai_nn_controller

   # 2. Plugin
   COPY plugins/console_plugin/ /tmp/console_plugin/
   RUN pip install --no-cache-dir /tmp/console_plugin

   # 3. App (the script's decorator registers it at startup)
   WORKDIR /app
   COPY control_applications/plugin_demo/ ./

   CMD ["python3", "aic_app.py", "--verbose"]

The shipped ``control_applications/control_application_v2_example`` uses
``cls.obs`` directly and has no ConsolePlugin dependency. Built-in logging
does not need a separately installed plugin. ConsolePlugin remains an explicit
teaching example for packaging, discovery, dependency injection, and lifecycle;
the ``PluginDemo`` above shows that pattern. Save the app code as
``control_applications/plugin_demo/aic_app.py`` and the Dockerfile above as
``control_applications/plugin_demo/Dockerfile``. Add ``aic_app.conf`` in the
same directory:

.. code-block:: ini

   ip_address = aic_register
   register_port = 5558

Save this Compose override as
``control_applications/plugin_demo/docker-compose.yml``. Paths below are
relative to the repository-root Compose file, which is passed first:

.. code-block:: yaml

   services:
     plugin_demo:
       build:
         context: ./
         dockerfile: control_applications/plugin_demo/Dockerfile
       ports:
         - "8000:8000"
       networks:
         - aic_network
       depends_on:
         - aic_register
         - node_msg_broker
         - amp1_node
       command: sh -c "sleep 25 && python3 aic_app.py"

Use an available host port if another app already occupies 8000. See
:doc:`../user_guide/developing_apps` for packaging a reusable app and
:doc:`../user_guide/observability` for ordinary app diagnostics.

Running the Example
---------------------

1. Make sure the infrastructure and the amp1 node are running:

   .. code-block:: bash

      docker compose up -d redis aic_register node_msg_broker amp1_node

2. Build and start the app on the same Docker network as the infrastructure:

   .. code-block:: bash

      docker compose -f docker-compose.yml \
        -f control_applications/plugin_demo/docker-compose.yml up -d --build plugin_demo

   The stock register advertises the Docker hostname ``node_msg_broker``;
   these settings therefore assume a container on that network. Running the
   script on the host requires a host-reachable register and advertised broker
   address, with command and result ports exposed as well.

3. Start the app via the API:

   .. code-block:: bash

      curl -X PUT http://localhost:8000/apps/PluginDemo/state \
        -H "Content-Type: application/json" \
        -d '{"state": "running"}'

Expected Output
-----------------

The ConsolePlugin writes JSON records to stdout. For example:

.. code-block:: json

   {"component":"plugin","event":"measurement_received","level":"INFO","node_id":3,"plugin":"ConsolePlugin","data":{"amp1_target_gain":20.5},"ts":1783512000.0}

The timestamp and measurement values depend on the run.

Key Concepts Demonstrated
----------------------------

1. **``@aic_plugin`` decorator**: registers a plugin class with ``PluginManager``
2. **``required_plugins``**: declares a hard dependency from an app onto a plugin
3. **``cls.plugins[name]``**: how a running app accesses a loaded plugin's methods
4. **Fail-fast validation**: the controller refuses to start an app whose plugin dependency is missing
5. **Install ordering**: framework → plugins → app, both in Dockerfiles and compose

Next Steps
-----------

- :doc:`../user_guide/developing_plugins` — full guide to writing your own plugin
- :doc:`../api/plugin_framework` — API reference for ``AicPlugin``, ``PluginManager``, entry points
- :doc:`../api/plugins` — capability-discovery registry
- :doc:`conflict_mitigation` — the shipped multi-app conflict example, which uses built-in observability
