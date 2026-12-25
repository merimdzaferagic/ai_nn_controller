FROM python:3.11-slim
COPY controller_components/ai_nn_controller/ /ai_nn_controller/
RUN pip install /ai_nn_controller
COPY plugins/advisory_contracts/ /advisory_contracts/
RUN pip install /advisory_contracts
