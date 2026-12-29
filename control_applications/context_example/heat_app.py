# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""A DUMMY app about heat. It only reads one node."""

from ai_nn_controller import AicApp, AicController
from ai_nn_controller.decorators.aic_app import aic_app


@aic_app(name="HeatDemo")
class HeatDemo(AicApp):
    aic_app_id = 96
    control_loop_update_time = 0.25
    read_measurements = {96: ["warmth"]}
    control_functions = {}

    @classmethod
    def process(cls, measurements):
        """Do nothing."""


if __name__ == "__main__":
    AicController(with_api=True, api_port=8004).run()
