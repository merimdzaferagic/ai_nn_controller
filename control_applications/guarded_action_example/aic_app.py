# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""An app with one operation that runs approved actions. It works with DUMMY nodes 92 and 93.

For your own equipment, copy this app. Change the nodes, the limits and the command. The
adapter of your node needs no change.
"""

from ai_nn_controller import AicApp, AicController
from ai_nn_controller.decorators.agent_controlled import agent_controlled
from ai_nn_controller.decorators.aic_app import aic_app

import commands  # noqa: F401 - registers SET_LEVEL before the decorator creates the API
from one_shot import OneShot

ACTIONS = OneShot(nodes={92, 93}, parameters={"level": {"low": 0, "high": 10}})


@aic_app(name="GuardedActionDemo")
class GuardedActionDemo(AicApp):
    aic_app_id = 92
    control_loop_update_time = 0.25
    command_acknowledgments = True
    read_measurements = {92: ["level"], 93: ["level"]}
    control_functions = {92: ["SET_LEVEL"], 93: ["SET_LEVEL"]}

    @classmethod
    def process(cls, measurements):
        """Do nothing on its own. Commands come only from approved actions."""

    @classmethod
    @agent_controlled(
        name="set_level_once",  # not the name of a command, whose tool would replace this one
        description="Run one approved action. Every action ID works once",
        schema={
            "properties": {
                "action": {"type": "string", "description": "ID of the approved action"},
                "expires_at": {"type": "number", "description": "Unix time in seconds"},
                "node_id": {"type": "integer", "enum": [92, 93]},
                "level": {"type": "number", "minimum": 0, "maximum": 10},
            },
            "required": ["action", "expires_at", "node_id", "level"],
        },
    )
    def set_level_once(cls, arguments, measurements):
        return ACTIONS.run(arguments, lambda node_id, parameters: cls.add_command(
            ("SET_LEVEL", {"node_id": node_id, "value": parameters})))


if __name__ == "__main__":
    AicController(with_api=True, api_port=8002).run()
