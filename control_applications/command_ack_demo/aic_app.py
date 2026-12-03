# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""A small application that exposes command receipts over the generated API."""

from ai_nn_controller import AicApp, AicController
from ai_nn_controller.decorators.aic_app import aic_app

import commands  # Registers DEMO_APPLY before the decorator creates API/MCP tools.


@aic_app(name="CommandAckDemo")
class CommandAckDemo(AicApp):
    aic_app_id = 91
    control_loop_update_time = 0.25
    command_acknowledgments = True
    read_measurements = {91: ["demo_status"]}
    control_functions = {91: ["DEMO_APPLY"]}

    @classmethod
    def process(cls, measurements):
        pass

    @classmethod
    def on_command_result(cls, receipt):
        print(
            "[CommandAckDemo] "
            f"{receipt['command_name']} -> {receipt['status']} "
            f"reason={receipt['reason']!r} details={receipt['details']}"
        )


if __name__ == "__main__":
    AicController(with_api=True, api_port=8001, verbose=True).run()
