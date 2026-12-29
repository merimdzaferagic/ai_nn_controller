# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""A DUMMY app about flow. It reads two nodes and offers one operation that runs approved actions.

DUMMY_EDITION=2 gives the operation another limit, as an update of an app might.
"""

import os

from ai_nn_controller import AicApp, AicController
from ai_nn_controller.decorators.agent_controlled import agent_controlled
from ai_nn_controller.decorators.aic_app import aic_app

import commands  # noqa: F401 - registers SET_GAIN before the decorator creates the API
from one_shot import OneShot

HIGH = {"1": 100, "2": 90}[os.getenv("DUMMY_EDITION", "1")]
ACTIONS = OneShot(nodes={94, 95}, parameters={"gain": {"low": 0, "high": HIGH}})


@aic_app(name="FlowDemo")
class FlowDemo(AicApp):
    aic_app_id = 94
    control_loop_update_time = 0.25
    command_acknowledgments = True
    read_measurements = {94: ["gain", "queue"], 95: ["gain", "queue"]}
    control_functions = {94: ["SET_GAIN"], 95: ["SET_GAIN"]}

    @classmethod
    def process(cls, measurements):
        """Do nothing on its own. Commands come only from approved actions."""

    @classmethod
    @agent_controlled(
        name="set_gain_once",
        description="Run one approved action. Every action ID works once",
        schema={
            "properties": {
                "action": {"type": "string", "description": "ID of the approved action"},
                "expires_at": {"type": "number", "description": "Unix time in seconds"},
                "node_id": {"type": "integer", "enum": [94, 95]},
                "gain": {"type": "number", "minimum": 0, "maximum": HIGH},
            },
            "required": ["action", "expires_at", "node_id", "gain"],
        },
    )
    def set_gain_once(cls, arguments, measurements):
        return ACTIONS.run(arguments, lambda node_id, parameters: cls.add_command(
            ("SET_GAIN", {"node_id": node_id, "value": parameters})))


if __name__ == "__main__":
    AicController(with_api=True, api_port=8003).run()
