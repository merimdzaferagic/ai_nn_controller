# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""The one command of the example app."""

import json

from ai_nn_controller.registry import register_command


def set_level(node_id, value):
    return json.dumps({"level": value["level"]})


register_command("SET_LEVEL", set_level, {
    "description": "Set the level of a DUMMY node",
    "properties": {
        "node_id": {"type": "integer"},
        "level": {"type": "number", "minimum": 0, "maximum": 10},
    },
    "required": ["node_id", "level"],
})
