FROM python:3.11-slim

WORKDIR /plugin
COPY controller_components/ai_nn_controller/ /ai_nn_controller/
RUN pip install --no-cache-dir /ai_nn_controller
COPY plugins/prometheus_plugin/ /plugin/
RUN pip install --no-cache-dir /plugin

ENV PYTHONUNBUFFERED=1

# Verify the plugin registers, serves /metrics, and stops cleanly.
CMD ["python3", "-c", "\
import os, urllib.request; \
os.environ['PROMETHEUS_METRICS_PORT'] = '0'; \
from prometheus_plugin import PrometheusPlugin as P; \
P.connect(); \
assert urllib.request.urlopen(f'http://127.0.0.1:{P.server.port}/metrics').status == 200; \
P.disconnect() \
"]
