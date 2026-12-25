"""Exercise the controller's per-app queue drain without sockets or clocks."""

from collections import deque
from types import SimpleNamespace

from ai_nn_controller.AicController import AicController
from ai_nn_controller.enums.MeasurementsHandler import MeasurementsHandler


def test_overlapping_subscriptions_preserve_node_order_and_app_isolation():
    nodes = range(3, 9)
    samples = {
        node: [
            {"session_id": node * 10 + seq, "gain": node, "extra": seq}
            for seq in (1, 2)
        ]
        for node in nodes
    }
    controller = AicController.__new__(AicController)
    controller.message_queue = {
        node: {"filtered": deque(batch), "observer": deque(batch)}
        for node, batch in samples.items()
    }
    filtered = SimpleNamespace(
        u_name="filtered",
        cell_ids=nodes,
        read_measurements={node: ["session_id"] for node in nodes},
    )
    observer = SimpleNamespace(
        u_name="observer",
        cell_ids=[3, 8],
        read_measurements={node: [MeasurementsHandler.ALL_MEASUREMENTS] for node in (3, 8)},
    )

    expected = {node: [dict(row) for row in samples[node]] for node in (3, 8)}
    assert controller.collect_measurements(filtered) == {
        node: [{"session_id": node * 10 + 1}, {"session_id": node * 10 + 2}]
        for node in nodes
    }
    assert controller.collect_measurements(filtered) == {node: [] for node in nodes}
    assert controller.collect_measurements(observer) == expected


def test_missing_app_queue_does_not_consume_another_apps_sample():
    controller = AicController.__new__(AicController)
    other = deque([{"session_id": 81}])
    controller.message_queue = {8: {"other": other}}
    app = SimpleNamespace(
        u_name="joining",
        cell_ids=[3, 8],
        read_measurements={3: ["session_id"], 8: ["session_id"]},
    )

    assert controller.collect_measurements(app) == {3: [], 8: []}
    assert list(other) == [{"session_id": 81}]
