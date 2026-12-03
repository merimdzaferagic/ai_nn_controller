FROM python:3.11-slim
WORKDIR /plugin
COPY controller_components/ai_nn_controller/ /ai_nn_controller/
RUN pip install --no-cache-dir /ai_nn_controller
COPY plugins/slices_mrs_plugin/ /plugin/
RUN pip install --no-cache-dir /plugin
RUN python -c "from slices_mrs_plugin import SlicesMRSPlugin; assert SlicesMRSPlugin.u_name == 'SlicesMRS'"
