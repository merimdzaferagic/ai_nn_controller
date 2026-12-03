#!/usr/bin/env bash
set -euo pipefail

# Requires the repository's standard docker-compose stack to be running.
# It launches only the demo node and app on that stack's network.
root_dir=$(cd "$(dirname "$0")/.." && pwd)
network_name=ai_nn_controller_private_aic_network
node_name=command_ack_demo_node
app_name=command_ack_demo_app

cleanup() {
  docker rm -f "$node_name" "$app_name" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

docker run -d --name "$node_name" --network "$network_name" \
  -v "$root_dir/network_nodes/dummy_nodes/command_ack_demo_node:/node" \
  ai_nn_controller_private-roadm3_node python node.py >/dev/null
sleep 2
docker run -d --name "$app_name" --network "$network_name" -p 8001:8001 \
  -v "$root_dir/control_applications/command_ack_demo:/app" \
  ai_nn_controller_private-aic_server python aic_app.py >/dev/null

for _ in $(seq 1 30); do
  curl -fsS http://localhost:8001/apps/CommandAckDemo/info >/dev/null 2>&1 && break
  sleep 1
done

curl -fsS -X PUT http://localhost:8001/apps/CommandAckDemo/state \
  -H 'content-type: application/json' -d '{"state":"running"}' >/dev/null

send() {
  local action=$1
  local response receipt
  response=$(curl -fsS -X POST http://localhost:8001/apps/CommandAckDemo/control \
    -H 'content-type: application/json' \
    -d "{\"node_id\":91,\"command\":\"DEMO_APPLY\",\"payload\":{\"action\":\"$action\",\"value\":7}}")
  receipt=$(printf '%s' "$response" | sed -n 's/.*"receipt_id":"\([^"]*\)".*/\1/p')
  sleep 1
  curl -fsS "http://localhost:8001/apps/CommandAckDemo/commands/$receipt"
  printf '\n'
}

echo 'ACK:'
send apply
echo 'NACK:'
send reject
