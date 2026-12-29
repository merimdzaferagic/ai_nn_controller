# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""DUMMY nodes that hold a few numbers. The node ID says which ones. They control nothing real."""

from controlled_entity import CommandOutcome, ControlledEntity, NodeRunner, node

VALUES = {94: {"gain": 60, "queue": 7}, 95: {"gain": 55, "queue": 4}, 96: {"warmth": 21}}


@node(name="ContextDummyNode")
class ContextDummyNode(ControlledEntity):
    available_measurements = ["gain", "queue", "warmth"]
    available_controls = ["SET_GAIN"]
    measurement_interval = 0.5
    changed = None

    @property
    def command_acknowledgments(self):
        return self.config.get("acknowledge") == "yes"

    def poll_measurements(self):
        found = dict(VALUES[int(self.config["node_id"])])
        return found if self.changed is None else {**found, "gain": self.changed}

    def handle_command(self, payload):
        self.changed = payload["gain"]
        return CommandOutcome(True, details={"gain": self.changed})


if __name__ == "__main__":
    NodeRunner().run()
