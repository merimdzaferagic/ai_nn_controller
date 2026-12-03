# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Minimal controlled entity used by the command ACK/NACK demonstration."""

import time

from controlled_entity import CommandOutcome, ControlledEntity, NodeRunner, node


@node(name="CommandAckDemoNode")
class CommandAckDemoNode(ControlledEntity):
    available_measurements = ["demo_status"]
    available_controls = ["DEMO_APPLY"]
    measurement_interval = 1.0
    command_acknowledgments = True

    def poll_measurements(self):
        return {"demo_status": "ready", "timestamp": time.time()}

    def handle_command(self, payload):
        """ACK ``apply`` and deliberately NACK ``reject`` for the demo."""
        action = payload.get("action")
        if action == "apply":
            return CommandOutcome(True, details={"applied_value": payload.get("value")})
        if action == "reject":
            return CommandOutcome(False, "Demo node rejected the requested action", {"action": action})
        return CommandOutcome(False, "Unknown demo action", {"action": action})


if __name__ == "__main__":
    NodeRunner().run()
