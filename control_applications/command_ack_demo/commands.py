# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Command mapping for the ACK/NACK demonstration."""

import json

from ai_nn_controller.registry import register_command


def demo_apply_handler(node_id, value):
    return json.dumps({"action": value["action"], "value": value.get("value")})


register_command(
    "DEMO_APPLY",
    demo_apply_handler,
    {
        "description": "Apply or deliberately reject a demo command",
        "properties": {
            "node_id": {"type": "integer"},
            "action": {"type": "string", "enum": ["apply", "reject"]},
            "value": {"type": "number"},
        },
        "required": ["node_id", "action"],
    },
)
