# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""The one command of the flow app."""

import json

from ai_nn_controller.registry import register_command


def set_gain(node_id, value):
    return json.dumps({"gain": value["gain"]})


register_command("SET_GAIN", set_gain, {
    "description": "Set the gain of a DUMMY node",
    "properties": {
        "node_id": {"type": "integer"},
        "gain": {"type": "number", "minimum": 0, "maximum": 100},
    },
    "required": ["node_id", "gain"],
})
