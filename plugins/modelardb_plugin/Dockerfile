FROM python:3.11-slim

WORKDIR /plugin
COPY controller_components/ai_nn_controller/ /ai_nn_controller/
RUN pip install --no-cache-dir /ai_nn_controller
COPY plugins/modelardb_plugin/ /plugin/
RUN pip install --no-cache-dir /plugin
RUN python -c "from modelardb_plugin import ModelarDBPlugin; assert ModelarDBPlugin.u_name == 'ModelarDB'"
