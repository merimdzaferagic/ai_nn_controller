FROM python:3.9-slim

COPY controller_components/controlled_entity/ /tmp/controlled_entity/
RUN pip install --no-cache-dir /tmp/controlled_entity && rm -rf /tmp/controlled_entity

WORKDIR /node
COPY --chmod=0444 control_applications/context_example/dummy_node/node.py control_applications/context_example/dummy_node/node.conf ./

ENV PYTHONUNBUFFERED=1
CMD ["python3", "node.py"]
