FROM python:3.9-slim

COPY controller_components/controlled_entity/ /tmp/controlled_entity/
RUN pip install --no-cache-dir /tmp/controlled_entity && rm -rf /tmp/controlled_entity

WORKDIR /node
COPY control_applications/guarded_action_example/dummy_node/node.py ./
COPY control_applications/guarded_action_example/dummy_node/node.conf control_applications/guarded_action_example/dummy_node/node_93.conf ./

ENV PYTHONUNBUFFERED=1
CMD ["python3", "node.py"]
