FROM python:3.11-slim
WORKDIR /plugin
COPY controller_components/ai_nn_controller/ /ai_nn_controller/
RUN pip install --no-cache-dir /ai_nn_controller
COPY plugins/tmf915_model_registry_plugin/ /plugin/
RUN pip install --no-cache-dir /plugin
RUN python -c "from tmf915_model_registry_plugin import Tmf915ModelRegistryPlugin; assert Tmf915ModelRegistryPlugin.u_name == 'Tmf915ModelRegistry'"
