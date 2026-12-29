FROM python:3.11-slim

COPY controller_components/ai_nn_controller/ /ai_nn_controller/
RUN pip install --no-cache-dir /ai_nn_controller

WORKDIR /app
COPY control_applications/guarded_action_example/one_shot.py ./
COPY control_applications/context_example/flow_app.py control_applications/context_example/heat_app.py control_applications/context_example/commands.py control_applications/context_example/aic_app.conf ./

ENV PYTHONUNBUFFERED=1
CMD ["python3", "flow_app.py"]
