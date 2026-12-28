# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""A DUMMY node that holds one number. It controls nothing real."""

from controlled_entity import CommandOutcome, ControlledEntity, NodeRunner, node


@node(name="GuardedActionDummyNode")
class GuardedActionDummyNode(ControlledEntity):
    available_measurements = ["level"]
    available_controls = ["SET_LEVEL"]
    measurement_interval = 0.5
    level = 0

    @property
    def command_acknowledgments(self):
        return self.config.get("acknowledge") == "yes"

    def poll_measurements(self):
        return {"level": self.level}

    def handle_command(self, payload):
        self.level = payload["level"]
        return CommandOutcome(True, details={"level": self.level})


if __name__ == "__main__":
    NodeRunner().run()
