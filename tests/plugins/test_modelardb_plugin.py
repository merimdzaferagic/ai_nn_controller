# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

import sys
import types
from datetime import date, datetime, time
from decimal import Decimal


from plugin_loader import load_plugin


def load_plugin_module():
    return load_plugin("modelardb_plugin", "ModelarDB")


def test_sql_literal_escapes_strings_and_primitives():
    plugin = load_plugin_module().ModelarDBPlugin

    assert plugin.sql_literal(None) == "NULL"
    assert plugin.sql_literal(True) == "TRUE"
    assert plugin.sql_literal(12.5) == "12.5"
    assert plugin.sql_literal(Decimal("12.50")) == "12.50"
    assert plugin.sql_literal(datetime(2026, 1, 2, 3, 4, 5)) == "'2026-01-02T03:04:05'"
    assert plugin.sql_literal(date(2026, 1, 2)) == "'2026-01-02'"
    assert plugin.sql_literal(time(3, 4, 5)) == "'03:04:05'"
    assert plugin.sql_literal("cell's rsrp") == "'cell''s rsrp'"


def test_sql_literal_rejects_unsupported_or_non_finite_values():
    plugin = load_plugin_module().ModelarDBPlugin

    for value in (float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity")):
        try:
            plugin.sql_literal(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected {value!r} to raise ValueError")

    try:
        plugin.sql_literal(b"abc")
    except TypeError:
        pass
    else:
        raise AssertionError("expected bytes to raise TypeError")


def test_quote_identifier_escapes_embedded_quotes():
    plugin = load_plugin_module().ModelarDBPlugin

    assert plugin.quote_identifier("measurements") == '"measurements"'
    assert plugin.quote_identifier('node"metric') == '"node""metric"'


def test_insert_rows_builds_single_statement(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    executed = []

    def record(sql, *, target):
        executed.append((sql, target))

    monkeypatch.setattr(plugin, "execute", record)
    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "local")

    result = plugin.insert_rows(
        "measurements",
        [
            {"node_id": 3, "metric": "rsrp", "value": -91.5},
            {"node_id": 4, "metric": "rsrq", "value": -12.0},
        ],
        target="local",
    )

    assert result == {"target": "local", "rows_inserted": 2, "chunks": 1}
    assert executed == [(
        'INSERT INTO "measurements" ("node_id", "metric", "value") VALUES '
        "(3, 'rsrp', -91.5), (4, 'rsrq', -12.0)",
        "local",
    )]


def test_insert_rows_rejects_mismatched_columns():
    plugin = load_plugin_module().ModelarDBPlugin
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": object()}

    try:
        plugin.insert_rows("measurements", [{"a": 1}, {"b": 2}], target="local")
    except ValueError as exc:
        assert "same columns" in str(exc)
        assert "row 0 has ['a']" in str(exc)
        assert "row 1 has ['b']" in str(exc)
    else:
        raise AssertionError("expected mismatched rows to raise ValueError")


def test_list_tables_reads_flight_catalog(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin

    class _Descriptor:
        def __init__(self, path):
            self.path = path

    class _Info:
        def __init__(self, path):
            self.descriptor = _Descriptor(path)

    class _Client:
        def list_flights(self):
            return [_Info([b"sine_wave_obvious_lc"]), _Info([b"metrics"])]

    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": _Client()}

    assert plugin.list_tables(target="local") == ["metrics", "sine_wave_obvious_lc"]


def test_storage_contract_methods_use_default_target(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    writes = []
    reads = []

    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "archive")
    monkeypatch.setattr(
        plugin,
        "write_table",
        lambda table, rows, target=None: writes.append((table, rows, target)) or {
            "target": target,
            "rows_inserted": len(rows),
            "chunks": 1,
        },
    )
    monkeypatch.setattr(
        plugin,
        "query",
        lambda sql, target=None: reads.append((sql, target)) or [{"ok": 1}],
    )

    assert plugin.write("measurements", {"value": 1}) == {
        "target": "archive",
        "rows_inserted": 1,
        "chunks": 1,
    }
    assert plugin.read("SELECT 1") == [{"ok": 1}]
    assert writes == [("measurements", [{"value": 1}], "archive")]
    assert reads == [("SELECT 1", "archive")]


def test_write_measurement_wraps_single_row(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    writes = []

    monkeypatch.setattr(
        plugin,
        "write_table",
        lambda table, rows, target=None: writes.append((table, rows, target)) or {
            "target": target or "local",
            "rows_inserted": len(rows),
            "chunks": 1,
        },
    )

    result = plugin.write_measurement("measurements", {"value": 1}, target="local")

    assert result == {"target": "local", "rows_inserted": 1, "chunks": 1}
    assert writes == [("measurements", [{"value": 1}], "local")]


def test_ensure_time_series_table_creates_and_returns_schema(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    created = []
    schema = {
        "target": "local",
        "table": "measurements",
        "columns": [{"name": "value", "type": "float"}],
    }

    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "local")
    monkeypatch.setattr(
        plugin,
        "create_time_series_table",
        lambda table, columns, *, target=None: created.append((table, columns, target)),
    )
    monkeypatch.setattr(plugin, "describe_table", lambda table, *, target=None: schema)

    result = plugin.ensure_time_series_table(
        "measurements",
        {"ts": "TIMESTAMP", "source": "TAG", "value": "FIELD"},
    )

    assert created == [(
        "measurements",
        {"ts": "TIMESTAMP", "source": "TAG", "value": "FIELD"},
        "local",
    )]
    assert result == {
        "target": "local",
        "table": "measurements",
        "created": True,
        "verified": True,
        "schema": schema,
    }


def test_ensure_time_series_table_reuses_existing_table(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    schema = {"target": "local", "table": "measurements", "columns": []}

    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "local")

    def already_exists(table, columns, *, target=None):
        raise RuntimeError("table already exists")

    monkeypatch.setattr(plugin, "create_time_series_table", already_exists)
    monkeypatch.setattr(plugin, "describe_table", lambda table, *, target=None: schema)

    result = plugin.ensure_time_series_table(
        "measurements",
        {"ts": "TIMESTAMP", "source": "TAG", "value": "FIELD"},
        target="local",
    )

    assert result == {
        "target": "local",
        "table": "measurements",
        "created": False,
        "verified": True,
        "schema": schema,
    }


def test_ensure_time_series_table_retries_transient_not_found(monkeypatch):
    module = load_plugin_module()
    plugin = module.ModelarDBPlugin
    schema = {"target": "local", "table": "measurements", "columns": []}
    calls = []

    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "local")
    monkeypatch.setattr(plugin, "create_time_series_table", lambda *args, **kwargs: None)
    monkeypatch.setattr(module.time, "sleep", lambda delay: None)

    def describe(table, *, target=None):
        calls.append((table, target))
        if len(calls) == 1:
            raise RuntimeError("table 'measurements' not found")
        return schema

    monkeypatch.setattr(plugin, "describe_table", describe)

    result = plugin.ensure_time_series_table(
        "measurements",
        {"ts": "TIMESTAMP", "source": "TAG", "value": "FIELD"},
        target="local",
    )

    assert result["verified"] is True
    assert result["schema"] == schema
    assert len(calls) == 2


def test_ensure_time_series_table_can_skip_verification(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    described = []

    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "local")
    monkeypatch.setattr(plugin, "create_time_series_table", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin, "describe_table", lambda *args, **kwargs: described.append(args))

    result = plugin.ensure_time_series_table(
        "measurements",
        {"ts": "TIMESTAMP", "source": "TAG", "value": "FIELD"},
        verify=False,
    )

    assert result == {
        "target": "local",
        "table": "measurements",
        "created": True,
        "verified": False,
        "schema": None,
    }
    assert described == []


def test_describe_table_maps_arrow_schema(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin

    class _Field:
        def __init__(self, name, type_name, metadata=None):
            self.name = name
            self.type = type(type_name, (), {})()
            self.metadata = metadata

        def __str__(self):
            return self.type.__name__

    class _Schema:
        def __iter__(self):
            yield _Field("ts", "timestamp[us]")
            yield _Field("value", "float", {b"Error Bound": b"3%"})

    class _Table:
        schema = _Schema()

    monkeypatch.setattr(plugin, "query_arrow", lambda sql, *, target: _Table())

    description = plugin.describe_table("sine_wave_obvious_lc", target="local")
    assert description["table"] == "sine_wave_obvious_lc"
    assert description["columns"][1]["error_bound"] == "3%"


def test_flush_records_transfer_stats(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    plugin._last_transfer_stats = {}

    class _Action:
        def __init__(self, action_type, body):
            self.type = action_type
            self.body = body

    class _Flight:
        Action = _Action

    class _Client:
        def do_action(self, action):
            return []

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": _Client()}
    monkeypatch.setenv("MODELARDBD_TRANSFER_BATCH_SIZE_IN_BYTES", "1048576")

    stats = plugin.flush(target="local", transfer=True)
    assert stats["action"] == "FlushNode"
    assert stats["duration_ms"] >= 0
    assert "configured" not in stats
    transfer_stats = plugin.transfer_stats(target="local")
    assert transfer_stats["action"] == "FlushNode"
    assert "configured" not in transfer_stats


def test_target_config_from_modelardb_targets(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    created = {}

    class _Flight:
        class FlightClient:
            def __init__(self, uri):
                created[uri] = self

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    monkeypatch.setenv(
        "MODELARDB_TARGETS",
        "local=grpc://local:9999,archive=grpc://archive:9999",
    )
    monkeypatch.setenv("MODELARDB_DEFAULT_TARGET", "archive")

    plugin.connect()

    assert plugin.targets() == {
        "local": "grpc://local:9999",
        "archive": "grpc://archive:9999",
    }
    assert plugin.default_target() == "archive"
    assert set(created) == {"grpc://local:9999", "grpc://archive:9999"}


def test_single_uri_config_uses_neutral_default_target(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin

    class _Flight:
        class FlightClient:
            def __init__(self, uri):
                self.uri = uri

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    monkeypatch.delenv("MODELARDB_TARGETS", raising=False)
    monkeypatch.delenv("MODELARDB_LOCAL_URI", raising=False)
    monkeypatch.delenv("MODELARDB_REMOTE_URI", raising=False)
    monkeypatch.setenv("MODELARDB_URI", "grpc://custom:9999")

    plugin.connect()

    assert plugin.targets() == {"default": "grpc://custom:9999"}
    assert plugin.default_target() == "default"


def test_single_target_configuration_requires_uri(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    monkeypatch.delenv("MODELARDB_TARGETS", raising=False)
    monkeypatch.delenv("MODELARDB_URI", raising=False)
    try:
        plugin._configured_uris()
    except ValueError as exc:
        assert "MODELARDB_URI is required" in str(exc)
    else:
        raise AssertionError("expected required URI failure")


def test_is_healthy_checks_requested_or_configured_targets(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    plugin._uris = {"local": "grpc://local", "archive": "grpc://archive"}
    plugin._default_target = "local"
    plugin._clients = {"local": object(), "archive": object()}
    calls = []

    def record(sql, *, target=None):
        calls.append((sql, target))
        return [{"ok": 1}]

    monkeypatch.setattr(plugin, "query", record)

    assert plugin.is_healthy(target="archive") is True
    assert calls == [("SELECT 1", "archive")]
    calls.clear()

    assert plugin.is_healthy() is True
    assert calls == [("SELECT 1", "local"), ("SELECT 1", "archive")]


def test_query_arrow_uses_call_timeout(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    seen = {}

    class _Ticket:
        def __init__(self, sql):
            self.sql = sql

    class _Options:
        def __init__(self, timeout=None):
            self.timeout = timeout

    class _Flight:
        Ticket = _Ticket
        FlightCallOptions = _Options

    class _Reader:
        def read_all(self):
            return types.SimpleNamespace(to_pylist=lambda: [{"ok": 1}])

    class _Client:
        def do_get(self, ticket, options=None):
            seen["sql"] = ticket.sql
            seen["timeout"] = options.timeout
            return _Reader()

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    monkeypatch.setenv("MODELARDB_CALL_TIMEOUT_SECONDS", "7.5")
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": _Client()}

    assert plugin.query("SELECT 1", target="local") == [{"ok": 1}]
    assert seen == {"sql": "SELECT 1", "timeout": 7.5}


def test_query_retries_and_reconnects_target(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin

    class _Ticket:
        def __init__(self, sql):
            self.sql = sql

    class _Flight:
        Ticket = _Ticket

    class _Reader:
        def read_all(self):
            return types.SimpleNamespace(to_pylist=lambda: [{"ok": 1}])

    class _FailingClient:
        def do_get(self, ticket):
            raise RuntimeError("temporary failure")

    class _WorkingClient:
        def do_get(self, ticket):
            return _Reader()

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    monkeypatch.setenv("MODELARDB_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("MODELARDB_RETRY_BACKOFF_SECONDS", "0")
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": _FailingClient()}
    monkeypatch.setattr(plugin, "_new_client", lambda uri: _WorkingClient())

    assert plugin.query("SELECT 1", target="local") == [{"ok": 1}]


def test_query_retries_when_stream_consumption_fails(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin

    class _Ticket:
        def __init__(self, sql):
            self.sql = sql

    class _Flight:
        Ticket = _Ticket

    class _FailingReader:
        def read_all(self):
            raise RuntimeError("stream interrupted")

    class _WorkingReader:
        def read_all(self):
            return types.SimpleNamespace(to_pylist=lambda: [{"ok": 1}])

    class _FailingClient:
        def do_get(self, ticket):
            return _FailingReader()

    class _WorkingClient:
        def do_get(self, ticket):
            return _WorkingReader()

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    monkeypatch.setenv("MODELARDB_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("MODELARDB_RETRY_BACKOFF_SECONDS", "0")
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": _FailingClient()}
    monkeypatch.setattr(plugin, "_new_client", lambda uri: _WorkingClient())

    assert plugin.query("SELECT 1", target="local") == [{"ok": 1}]


def test_insert_rows_chunks_batches(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    executed = []

    def record(sql, *, target=None):
        executed.append((sql, target))

    monkeypatch.setattr(plugin, "execute", record)
    monkeypatch.setattr(plugin, "_resolve_target", lambda target=None: target or "local")
    monkeypatch.setenv("MODELARDB_INSERT_CHUNK_SIZE", "2")

    result = plugin.insert_rows(
        "measurements",
        [{"value": 1}, {"value": 2}, {"value": 3}],
        target="local",
    )

    assert result == {"target": "local", "rows_inserted": 3, "chunks": 2}
    assert len(executed) == 2
    assert executed[0][0].endswith("VALUES (1), (2)")
    assert executed[1][0].endswith("VALUES (3)")


def test_schema_type_validation(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    executed = []

    def record(sql, *, target):
        executed.append((sql, target))

    monkeypatch.setattr(plugin, "execute", record)

    plugin.create_time_series_table(
        "measurements",
        {
            "ts": "timestamp",
            "source": "tag",
            "value": "field(60.0%)",
        },
        target="local",
    )
    assert executed[-1] == (
        'CREATE TIME SERIES TABLE "measurements" ("ts" TIMESTAMP, "source" TAG, "value" FIELD(60.0%))',
        "local",
    )

    plugin.create_time_series_table(
        "absolute_error_measurements",
        {"ts": "TIMESTAMP", "value": "FIELD(1.0)"},
        target="local",
    )
    assert executed[-1] == (
        'CREATE TIME SERIES TABLE "absolute_error_measurements" ("ts" TIMESTAMP, "value" FIELD(1.0))',
        "local",
    )

    plugin.create_table(
        "metadata",
        {
            "name": "string",
            "enabled": "boolean",
        },
        target="local",
    )
    assert executed[-1] == (
        'CREATE TABLE "metadata" ("name" STRING, "enabled" BOOLEAN)',
        "local",
    )

    try:
        plugin.create_time_series_table("bad", {"value": "DOUBLE"}, target="local")
    except ValueError as exc:
        assert "time-series" in str(exc)
        assert "FIELD(5.0%)" in str(exc)
    else:
        raise AssertionError("expected invalid time-series type to raise ValueError")

    try:
        plugin.create_table("bad", {"value": "FIELD(1.0%)"}, target="local")
    except ValueError as exc:
        assert "table column type" in str(exc)
        assert "STRING" in str(exc)
    else:
        raise AssertionError("expected invalid regular table type to raise ValueError")


def test_unknown_target_error_lists_configured_targets():
    plugin = load_plugin_module().ModelarDBPlugin
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": object()}

    try:
        plugin.read("SELECT 1", target="remote")
    except ValueError as exc:
        message = str(exc)
        assert "unknown ModelarDB target 'remote'" in message
        assert "configured targets: local" in message
        assert "MODELARDB_TARGETS" in message
    else:
        raise AssertionError("expected unknown target to raise ValueError")


def _flight_env(monkeypatch, plugin, client):
    """Wire a fake pyarrow.flight and a single 'local' target onto the plugin."""
    class _Ticket:
        def __init__(self, sql):
            self.sql = sql

    class _Flight:
        Ticket = _Ticket

    monkeypatch.setitem(sys.modules, "pyarrow", types.SimpleNamespace(flight=_Flight))
    monkeypatch.setenv("MODELARDB_RETRY_ATTEMPTS", "3")
    monkeypatch.setenv("MODELARDB_RETRY_BACKOFF_SECONDS", "0")
    plugin._uris = {"local": "grpc://local"}
    plugin._default_target = "local"
    plugin._clients = {"local": client}
    monkeypatch.setattr(plugin, "_new_client", lambda uri: client)


class _AlwaysFailingClient:
    def __init__(self):
        self.calls = []

    def do_get(self, ticket):
        self.calls.append(ticket.sql)
        raise RuntimeError("Deadline Exceeded")


def test_writes_are_not_retried_by_default(monkeypatch):
    """A deadline can expire after the server applied an INSERT.

    Replaying it would duplicate rows, so execute() gets a single attempt
    unless the caller says the statement is safe to repeat.
    """
    plugin = load_plugin_module().ModelarDBPlugin
    client = _AlwaysFailingClient()
    _flight_env(monkeypatch, plugin, client)

    try:
        plugin.insert_rows("readings", [{"ts": 1, "value": 2.0}], target="local")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the insert to fail")

    assert len(client.calls) == 1, f"insert was retried: {client.calls}"


def test_reads_are_still_retried(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    client = _AlwaysFailingClient()
    _flight_env(monkeypatch, plugin, client)

    try:
        plugin.query("SELECT 1", target="local")
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the query to fail")

    assert len(client.calls) == 3, f"expected 3 attempts, got {len(client.calls)}"


def test_writes_can_opt_in_to_retries(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    client = _AlwaysFailingClient()
    _flight_env(monkeypatch, plugin, client)

    try:
        plugin.execute("DELETE FROM readings WHERE ts < 0", target="local", idempotent=True)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the statement to fail")

    assert len(client.calls) == 3


def test_already_exists_detection_ignores_incidental_wording():
    plugin = load_plugin_module().ModelarDBPlugin

    assert plugin._is_already_exists_error(RuntimeError("Table 'x' already exists"))
    assert plugin._is_already_exists_error(RuntimeError("duplicate table x"))

    # Previously swallowed as success because the text contains "exists"
    # or "already": a real failure would have been reported as a ready table.
    assert not plugin._is_already_exists_error(RuntimeError("table x does not exist"))
    assert not plugin._is_already_exists_error(
        RuntimeError("permission denied: quota already reached for tenant")
    )
    assert not plugin._is_already_exists_error(RuntimeError("no such column exists"))


def test_ensure_table_verifies_when_the_create_was_swallowed(monkeypatch):
    """The 'already exists' path trusts an error string, so it must confirm."""
    plugin = load_plugin_module().ModelarDBPlugin
    monkeypatch.setattr(plugin, "_resolve_target", lambda target: "local")

    def _create(*args, **kwargs):
        raise RuntimeError("Table 'sine' already exists")

    described = []

    def _describe(table, *, target, **kwargs):
        described.append(table)
        return {"table": table, "target": target, "columns": []}

    monkeypatch.setattr(plugin, "create_time_series_table", _create)
    monkeypatch.setattr(plugin, "_describe_table_with_retry", _describe)

    # verify=False is what the demo passes; it must not skip the check here.
    result = plugin.ensure_time_series_table(
        "sine", {"ts": "TIMESTAMP", "value": "FIELD"}, target="local", verify=False
    )

    assert described == ["sine"]
    assert result["created"] is False
    assert result["verified"] is True


def test_ensure_table_reports_a_table_that_is_not_really_there(monkeypatch):
    plugin = load_plugin_module().ModelarDBPlugin
    monkeypatch.setattr(plugin, "_resolve_target", lambda target: "local")

    def _create(*args, **kwargs):
        raise RuntimeError("Table 'sine' already exists")

    def _describe(table, *, target, **kwargs):
        raise RuntimeError("table sine does not exist")

    monkeypatch.setattr(plugin, "create_time_series_table", _create)
    monkeypatch.setattr(plugin, "_describe_table_with_retry", _describe)

    try:
        plugin.ensure_time_series_table(
            "sine", {"ts": "TIMESTAMP", "value": "FIELD"}, target="local", verify=False
        )
    except RuntimeError as exc:
        assert "not queryable" in str(exc)
    else:
        raise AssertionError("expected the unverifiable table to raise")


def test_configuration_failure_is_visible_through_last_error(monkeypatch):
    """A misconfigured plugin used to report last_error() == None."""
    plugin = load_plugin_module().ModelarDBPlugin
    monkeypatch.delenv("MODELARDB_URI", raising=False)
    monkeypatch.delenv("MODELARDB_TARGETS", raising=False)
    plugin._clients = {}
    plugin._last_error = None

    try:
        plugin.connect()
    except ValueError:
        pass
    else:
        raise AssertionError("expected connect() to reject the missing URI")

    assert plugin.last_error() is not None
    assert "MODELARDB_URI" in plugin.last_error()


def test_disconnect_closes_flight_clients():
    plugin = load_plugin_module().ModelarDBPlugin

    class _Client:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    client = _Client()
    plugin._uris = {"local": "grpc://local"}
    plugin._clients = {"local": client}

    plugin.disconnect()

    assert client.closed, "gRPC channels were left to the garbage collector"
    assert plugin._clients == {}


def test_concurrent_first_use_builds_one_client_set(monkeypatch):
    """connect() was a check-then-set, so racing threads could each build one."""
    import threading

    plugin = load_plugin_module().ModelarDBPlugin
    monkeypatch.setenv("MODELARDB_URI", "grpc://local")
    monkeypatch.delenv("MODELARDB_TARGETS", raising=False)
    plugin._clients = {}
    plugin._uris = {}

    built = []
    ready = threading.Barrier(8)

    def _new_client(uri):
        built.append(uri)
        return object()

    monkeypatch.setattr(plugin, "_new_client", _new_client)

    def _worker():
        ready.wait()
        plugin._ensure_connection()

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(built) == 1, f"connect() ran {len(built)} times concurrently"
