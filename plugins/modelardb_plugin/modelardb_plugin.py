# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""
ModelarDBPlugin - storage plugin for ModelarDB over Apache Arrow Flight.

Configuration is read from environment variables:

    MODELARDB_URI            Required ModelarDB URI for the normal single-target setup
    MODELARDB_TARGETS        Advanced comma-separated name=uri target map
    MODELARDB_DEFAULT_TARGET Advanced default target name for MODELARDB_TARGETS
    MODELARDB_HEALTHCHECK_QUERY    Query used by is_healthy(), default SELECT 1

Install:
    pip install -e plugins/modelardb_plugin/

Usage in a control app:
    @aic_app(name="MyApp")
    class MyApp(AicApp):
        required_plugins = ["ModelarDB"]

        @classmethod
        def process(cls, measurements):
            storage = cls.plugins["ModelarDB"]
            latest = measurements.get(20, [{}])[-1]
            storage.ensure_time_series_table("sine_wave", {
                "ts": "TIMESTAMP",
                "source": "TAG",
                "value": "FIELD",
            })
            storage.write_measurement("sine_wave", latest)
            rows = storage.read("SELECT * FROM sine_wave LIMIT 10")
"""

from __future__ import annotations

import datetime as _dt
import math
import os
import re
import threading
import time
from decimal import Decimal
from typing import Any, Callable, Iterable

from ai_nn_controller.plugin_framework import StoragePlugin, aic_plugin


_TIME_SERIES_TYPES = {"TIMESTAMP", "TAG", "FIELD"}
_TIME_SERIES_FIELD_BOUND_RE = re.compile(
    r"^FIELD\(\s*(?:\d+(?:\.\d+)?|\.\d+)%?\s*\)$"
)

# Matched against a failed CREATE. Deliberately narrow: the words "already"
# and "exists" appear in plenty of errors that do not mean the table is there.
_ALREADY_EXISTS_RE = re.compile(
    r"\balready\s+exists\b|\bduplicate\s+(?:table|object|relation)\b",
    re.IGNORECASE,
)
_TABLE_TYPES = {
    "BOOLEAN",
    "DOUBLE",
    "FLOAT",
    "INT",
    "INTEGER",
    "BIGINT",
    "TEXT",
    "STRING",
    "TIMESTAMP",
}


@aic_plugin(name="ModelarDB", plugin_type="storage")
class ModelarDBPlugin(StoragePlugin):
    """ModelarDB storage adapter using Apache Arrow Flight."""

    _clients: dict[str, Any] = {}
    _uris: dict[str, str] = {}
    _default_target: str = "default"
    _last_error: str | None = None
    _last_transfer_stats: dict[str, dict[str, Any]] = {}

    # Guards the client map. The controller injects one plugin class into every
    # app that requires it, and apps drive it from their control loop plus any
    # worker threads, so connect/reconnect must not interleave.
    _lock = threading.RLock()

    @classmethod
    def connect(cls) -> None:
        with cls._lock:
            if cls._clients:
                return

            try:
                cls._uris = cls._configured_uris()
                cls._default_target = cls._configured_default_target(cls._uris)
            except Exception as exc:
                # Configuration errors used to escape before _last_error was
                # ever set, so last_error() reported None on a dead plugin.
                cls._last_error = f"ModelarDB configuration is invalid: {exc}"
                raise

            try:
                cls._clients = {
                    target: cls._new_client(uri)
                    for target, uri in cls._uris.items()
                }
                cls._last_error = None
            except Exception as exc:
                cls._clients = {}
                cls._last_error = f"Could not create ModelarDB Flight clients: {exc}"
                raise RuntimeError(cls._last_error) from exc

    @classmethod
    def disconnect(cls) -> None:
        with cls._lock:
            for client in cls._clients.values():
                close = getattr(client, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        # Shutdown is best-effort; a client that will not close
                        # must not stop the others from closing.
                        pass
            cls._clients = {}
            cls._uris = {}
            cls._default_target = "default"
            cls._last_transfer_stats = {}

    @classmethod
    def targets(cls) -> dict[str, str]:
        """Return configured target names and URIs."""
        cls._ensure_connection()
        return dict(cls._uris)

    @classmethod
    def default_target(cls) -> str:
        """Return the configured default target name."""
        cls._ensure_connection()
        return cls._default_target

    @classmethod
    def list_tables(cls, *, target: str | None = None) -> list[str]:
        """List table names exposed by ModelarDB's Arrow Flight catalog."""
        target = cls._resolve_target(target)
        try:
            def _list_tables(client, options):
                if options is None:
                    return list(client.list_flights())
                try:
                    return list(client.list_flights(options=options))
                except TypeError:
                    return list(client.list_flights())

            tables: list[str] = []
            for info in cls._call_with_retries(target, "list_tables", _list_tables):
                path = list(info.descriptor.path or [])
                if not path:
                    continue
                name = path[0]
                tables.append(name.decode() if isinstance(name, bytes) else str(name))
            cls._last_error = None
            return sorted(set(tables))
        except Exception as exc:
            cls._last_error = f"ModelarDB list_tables failed on {target}: {exc}"
            raise

    @classmethod
    def describe_table(cls, table: str, *, target: str | None = None) -> dict[str, Any]:
        """Return column names, Arrow types, and FIELD metadata for a table."""
        if not isinstance(table, str) or not table:
            raise ValueError("table must be a non-empty string")

        arrow_table = cls.query_arrow(
            f"SELECT * FROM {cls.quote_identifier(table)} LIMIT 0",
            target=target,
        )
        description = cls._schema_to_description(table, arrow_table.schema, target=target)
        cls._last_error = None
        return description

    @classmethod
    def transfer_stats(cls, *, target: str | None = None) -> dict[str, Any]:
        """Return the most recent plugin-observed flush/transfer metrics."""
        target = cls._resolve_target(target)
        stats = dict(cls._last_transfer_stats.get(target, {}))
        stats.setdefault("target", target)
        stats["uri"] = cls._uris.get(target)
        return stats

    @classmethod
    def is_healthy(cls, target: str | None = None) -> bool:
        try:
            query = os.getenv("MODELARDB_HEALTHCHECK_QUERY", "SELECT 1")
            targets = [cls._resolve_target(target)] if target else list(cls.targets())
            for configured_target in targets:
                cls.query(query, target=configured_target)
            return True
        except Exception as exc:
            cls._last_error = str(exc)
            return False

    @classmethod
    def last_error(cls) -> str | None:
        """Return the most recent connection or query error, if any."""
        return cls._last_error

    @classmethod
    def write(
        cls,
        key: str,
        value: Any,
        tags: dict | None = None,
        *,
        target: str | None = None,
    ) -> dict[str, Any]:
        """
        Write one row to a ModelarDB table.

        ``key`` is the table name. If ``value`` is a dict, its keys become
        columns. For scalar values, a ``value`` column is used. ``tags`` are
        merged into the row, which is convenient for node_id, app, or metric
        labels.
        """
        row = dict(tags or {})
        if isinstance(value, dict):
            row.update(value)
        else:
            row["value"] = value
        return cls.write_table(key, [row], target=cls._resolve_target(target))

    @classmethod
    def read(cls, query: str, target: str | None = None) -> list:
        """Primary read API. Run a SQL query and return dictionary rows.

        Do not expose arbitrary SQL from this or the raw SQL APIs directly as
        MCP tools; keep MCP operations constrained to application-owned queries.
        """
        return cls.query(query, target=cls._resolve_target(target))

    @classmethod
    def execute(cls, sql: str, *, target: str | None = None, idempotent: bool = False) -> None:
        """Advanced API: execute trusted DDL/DML SQL. Never bind raw SQL to MCP.

        Not retried by default: a timeout on an INSERT does not tell you
        whether the server applied it. Pass ``idempotent=True`` only for
        statements that are safe to run twice.
        """
        cls.query_arrow(sql, target=target, idempotent=idempotent)

    @classmethod
    def query(cls, sql: str, *, target: str | None = None) -> list[dict[str, Any]]:
        """Advanced API: run trusted SQL and return dictionaries; never bind raw SQL to MCP."""
        table = cls.query_arrow(sql, target=target)
        return table.to_pylist()

    @classmethod
    def query_arrow(cls, sql: str, *, target: str | None = None, idempotent: bool = True):
        """Advanced API: run trusted SQL and return a PyArrow Table; never bind raw SQL to MCP.

        ``idempotent`` defaults to True because this is the read path. Writes
        reach it through :meth:`execute`, which flips it off.
        """
        target = cls._resolve_target(target)
        try:
            from pyarrow import flight

            def _query(client, options):
                ticket = flight.Ticket(sql)
                if options is None:
                    reader = client.do_get(ticket)
                    return reader.read_all()
                try:
                    reader = client.do_get(ticket, options=options)
                except TypeError:
                    reader = client.do_get(ticket)
                return reader.read_all()

            table = cls._call_with_retries(target, "query", _query, idempotent=idempotent)
            cls._last_error = None
            return table
        except Exception as exc:
            cls._last_error = f"ModelarDB query failed on {target}: {exc}"
            raise

    @classmethod
    def create_time_series_table(
        cls,
        table: str,
        columns: dict[str, str],
        *,
        target: str | None = None,
    ) -> None:
        """
        Create a ModelarDB time series table.

        Column definitions must use ModelarDB types such as ``TIMESTAMP``,
        ``TAG``, ``FIELD``, or ``FIELD(1.0%)``.
        """
        if not columns:
            raise ValueError(
                "columns must contain at least one column definition, "
                "for example {'ts': 'TIMESTAMP', 'source': 'TAG', 'value': 'FIELD'}"
            )

        column_sql = ", ".join(
            f"{cls.quote_identifier(name)} {cls._validate_time_series_type(sql_type)}"
            for name, sql_type in columns.items()
        )
        cls.execute(f"CREATE TIME SERIES TABLE {cls.quote_identifier(table)} ({column_sql})", target=target)

    @classmethod
    def ensure_time_series_table(
        cls,
        table: str,
        columns: dict[str, str],
        *,
        target: str | None = None,
        verify: bool = True,
    ) -> dict[str, Any]:
        """
        Create a time-series table if needed and optionally verify it is queryable.

        This is the preferred setup helper for AIC apps. It handles the common
        "already exists" path and returns table metadata useful for status pages.
        """
        target = cls._resolve_target(target)
        if not table:
            raise ValueError("table must be a non-empty string")
        if not columns:
            raise ValueError(
                "columns must contain at least one column definition, "
                "for example {'ts': 'TIMESTAMP', 'source': 'TAG', 'value': 'FIELD'}"
            )

        for sql_type in columns.values():
            cls._validate_time_series_type(sql_type)

        created = False
        try:
            cls.create_time_series_table(table, columns, target=target)
            created = True
        except Exception as exc:
            if not cls._is_already_exists_error(exc):
                cls._last_error = f"Could not ensure ModelarDB table '{table}' on {target}: {exc}"
                raise

        schema = None
        verified = False
        # When the CREATE was swallowed we are trusting an error string, so
        # confirm the table really is queryable even if the caller opted out of
        # verification. Skipping the check is only safe on the path where the
        # CREATE plainly succeeded.
        if verify or not created:
            try:
                schema = cls._describe_table_with_retry(table, target=target)
            except Exception as exc:
                if created:
                    raise
                # The CREATE was swallowed on the strength of an error string
                # and the table is not actually there. Say that, rather than
                # surfacing a bare "does not exist" from the describe.
                cls._last_error = (
                    f"ModelarDB rejected the CREATE for table '{table}' on {target} "
                    f"as already present, but the table is not queryable: {exc}"
                )
                raise RuntimeError(cls._last_error) from exc
            verified = True

        cls._last_error = None
        return {
            "target": target,
            "table": table,
            "created": created,
            "verified": verified,
            "schema": schema,
        }

    @classmethod
    def create_table(
        cls,
        table: str,
        columns: dict[str, str],
        *,
        target: str | None = None,
    ) -> None:
        """Create a regular ModelarDB table using explicit SQL column definitions."""
        if not columns:
            raise ValueError(
                "columns must contain at least one column definition, "
                "for example {'name': 'STRING', 'enabled': 'BOOLEAN'}"
            )

        column_sql = ", ".join(
            f"{cls.quote_identifier(name)} {cls._validate_table_type(sql_type)}"
            for name, sql_type in columns.items()
        )
        cls.execute(f"CREATE TABLE {cls.quote_identifier(table)} ({column_sql})", target=target)

    @classmethod
    def write_table(
        cls,
        table: str,
        rows: Iterable[dict[str, Any]],
        *,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Ingest dictionary rows into ``table``.

        Uses SQL ``INSERT`` because recent PyArrow Flight IPC encodings (for
        example Utf8View) are not accepted by the pinned ModelarDB build.
        """
        return cls.insert_rows(table, rows, target=target)

    @classmethod
    def write_measurement(
        cls,
        table: str,
        row: dict[str, Any],
        *,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Ingest one measurement row into ``table`` using the primary table API."""
        if not row:
            raise ValueError("row must contain at least one column")
        return cls.write_table(table, [row], target=target)

    @classmethod
    def flush(cls, *, target: str | None = None, transfer: bool = False) -> dict[str, Any]:
        """
        Flush ModelarDB buffers.

        ``transfer=False`` (the safe default) uses ``FlushMemory``. Explicit
        ``transfer=True`` uses ModelarDB's ``FlushNode`` action, which flushes
        local memory/disk and transfers data to the remote object store when the
        node is configured with one.

        Returns plugin-observed timing and action details via :meth:`transfer_stats`.
        """
        target = cls._resolve_target(target)
        action_type = "FlushNode" if transfer else "FlushMemory"
        started = time.perf_counter()
        try:
            from pyarrow import flight

            def _flush(client, options):
                action = flight.Action(action_type, b"")
                if options is None:
                    return list(client.do_action(action))
                try:
                    return list(client.do_action(action, options=options))
                except TypeError:
                    return list(client.do_action(action))

            bodies = cls._call_with_retries(target, action_type, _flush)
            duration_ms = (time.perf_counter() - started) * 1000
            stats = {
                "target": target,
                "action": action_type,
                "transfer": transfer,
                "duration_ms": round(duration_ms, 3),
                "action_result_count": len(bodies),
                "completed_at": _dt.datetime.now(tz=_dt.timezone.utc).isoformat(),
            }
            cls._last_transfer_stats[target] = stats
            cls._last_error = None
            return stats
        except Exception as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            cls._last_transfer_stats[target] = {
                "target": target,
                "action": action_type,
                "transfer": transfer,
                "duration_ms": round(duration_ms, 3),
                "error": str(exc),
            }
            cls._last_error = f"ModelarDB {action_type} failed on {target}: {exc}"
            raise

    @classmethod
    def insert_row(
        cls,
        table: str,
        row: dict[str, Any],
        *,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Insert a single dictionary row into ``table`` using SQL."""
        if not row:
            raise ValueError("row must contain at least one column")
        return cls.insert_rows(table, [row], target=target)

    @classmethod
    def insert_rows(
        cls,
        table: str,
        rows: Iterable[dict[str, Any]],
        *,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Insert multiple dictionary rows into ``table`` using SQL."""
        target = cls._resolve_target(target)
        materialized = list(rows)
        if not materialized:
            return {"target": target, "rows_inserted": 0, "chunks": 0}

        cls._validate_uniform_rows(materialized)
        columns = list(materialized[0].keys())
        column_sql = ", ".join(cls.quote_identifier(column) for column in columns)
        chunks = 0
        for chunk in cls._chunks(materialized, cls._insert_chunk_size()):
            values_sql = ", ".join(
                "(" + ", ".join(cls.sql_literal(row[column]) for column in columns) + ")"
                for row in chunk
            )
            cls.execute(
                f"INSERT INTO {cls.quote_identifier(table)} ({column_sql}) VALUES {values_sql}",
                target=target,
            )
            chunks += 1
        return {"target": target, "rows_inserted": len(materialized), "chunks": chunks}

    @classmethod
    def quote_identifier(cls, identifier: str) -> str:
        """Quote a SQL identifier for DataFusion-compatible SQL."""
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("identifier must be a non-empty string")
        return '"' + identifier.replace('"', '""') + '"'

    @classmethod
    def sql_literal(cls, value: Any) -> str:
        """Render a primitive Python value as a SQL literal."""
        if value is None:
            return "NULL"
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, (int, float, Decimal)):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("non-finite floats cannot be rendered as SQL literals")
            if isinstance(value, Decimal) and not value.is_finite():
                raise ValueError("non-finite Decimals cannot be rendered as SQL literals")
            return str(value)
        if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
            return "'" + value.isoformat().replace("'", "''") + "'"
        if isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError("binary values cannot be rendered as SQL literals")
        return "'" + str(value).replace("'", "''") + "'"

    @classmethod
    def _client(cls, target: str):
        cls._ensure_connection()
        try:
            return cls._clients[target]
        except KeyError as exc:
            raise ValueError(cls._unknown_target_message(target)) from exc

    @classmethod
    def _ensure_connection(cls) -> None:
        if not cls._clients:
            with cls._lock:
                if not cls._clients:
                    cls.connect()

    @classmethod
    def _resolve_target(cls, target: str | None) -> str:
        cls._ensure_connection()
        resolved = target or cls._default_target
        if resolved not in cls._uris:
            raise ValueError(cls._unknown_target_message(resolved))
        return resolved

    @classmethod
    def _unknown_target_message(cls, target: str) -> str:
        configured = ", ".join(sorted(cls._uris)) or "<none>"
        hint = "Set required MODELARDB_URI for the normal default target"
        if target != "default":
            hint = "Set MODELARDB_TARGETS=name=grpc://host:9999 or use a configured target"
        return (
            f"unknown ModelarDB target '{target}'; configured targets: {configured}. "
            f"{hint}."
        )

    @classmethod
    def _configured_uris(cls) -> dict[str, str]:
        targets_env = os.getenv("MODELARDB_TARGETS", "").strip()
        if targets_env:
            targets: dict[str, str] = {}
            for item in targets_env.split(","):
                if not item.strip():
                    continue
                name, separator, uri = item.partition("=")
                if not separator or not name.strip() or not uri.strip():
                    raise ValueError(
                        "MODELARDB_TARGETS entries must use name=uri syntax"
                    )
                targets[name.strip()] = uri.strip()
            if not targets:
                raise ValueError("MODELARDB_TARGETS did not define any targets")
            return targets

        uri = os.getenv("MODELARDB_URI", "").strip()
        if not uri:
            raise ValueError(
                "MODELARDB_URI is required for the normal single-target configuration; "
                "use MODELARDB_TARGETS only for an advanced multi-target deployment"
            )
        return {"default": uri}

    @classmethod
    def _configured_default_target(cls, uris: dict[str, str]) -> str:
        configured = os.getenv("MODELARDB_DEFAULT_TARGET")
        if configured:
            if configured not in uris:
                raise ValueError(
                    f"MODELARDB_DEFAULT_TARGET '{configured}' is not configured"
                )
            return configured
        if "default" in uris:
            return "default"
        return next(iter(uris))

    @classmethod
    def _new_client(cls, uri: str):
        try:
            from pyarrow import flight
        except ImportError as exc:
            cls._last_error = (
                "Missing dependency 'pyarrow'. "
                "Install plugins/modelardb_plugin or add it to the app image."
            )
            raise RuntimeError(cls._last_error) from exc
        return flight.FlightClient(uri)

    @classmethod
    def _reconnect_target(cls, target: str) -> None:
        with cls._lock:
            stale = cls._clients.pop(target, None)
            close = getattr(stale, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            cls._clients[target] = cls._new_client(cls._uris[target])

    @classmethod
    def _call_with_retries(
        cls,
        target: str,
        operation_name: str,
        operation: Callable[[Any, Any], Any],
        *,
        idempotent: bool = True,
    ) -> Any:
        """Run a Flight call, retrying only when a replay is safe.

        A Flight deadline can expire after the server has already applied the
        call. Replaying a read costs a round trip; replaying an INSERT writes
        the rows twice, and duplicates in a time-series store are hard to spot
        and harder to remove. So non-idempotent callers get a single attempt
        unless they opt in.
        """
        attempts = cls._int_env("MODELARDB_RETRY_ATTEMPTS", 2) if idempotent else 1
        attempts = max(1, attempts)
        backoff = cls._float_env("MODELARDB_RETRY_BACKOFF_SECONDS", 0.2)
        last_exc = None
        for attempt in range(attempts):
            client = cls._client(target)
            try:
                # Target is diagnostic context only; metric dimensions stay
                # bounded by the small operation name below.
                with cls.obs.observe(f"modelardb.{operation_name}", target=target):
                    result = operation(client, cls._call_options())
                cls._last_error = None
                return result
            except Exception as exc:
                last_exc = exc
                cls._last_error = (
                    f"ModelarDB {operation_name} failed on {target}: {exc}"
                )
                if attempt >= attempts - 1:
                    break
                cls._reconnect_target(target)
                if backoff > 0:
                    time.sleep(backoff * (attempt + 1))
        raise last_exc

    @classmethod
    def _call_options(cls):
        timeout = cls._float_env("MODELARDB_CALL_TIMEOUT_SECONDS", 5.0)
        try:
            from pyarrow import flight
        except ImportError:
            return None
        try:
            return flight.FlightCallOptions(timeout=timeout)
        except (AttributeError, TypeError):
            return None

    @classmethod
    def _insert_chunk_size(cls) -> int:
        return max(1, cls._int_env("MODELARDB_INSERT_CHUNK_SIZE", 500))

    @classmethod
    def _int_env(cls, name: str, default: int) -> int:
        raw = os.getenv(name)
        if raw in (None, ""):
            return default
        return int(raw)

    @classmethod
    def _float_env(cls, name: str, default: float) -> float:
        raw = os.getenv(name)
        if raw in (None, ""):
            return default
        return float(raw)

    @classmethod
    def _chunks(cls, rows: list[dict[str, Any]], chunk_size: int):
        for start in range(0, len(rows), chunk_size):
            yield rows[start:start + chunk_size]

    @classmethod
    def _schema_to_description(cls, table: str, schema, *, target: str) -> dict[str, Any]:
        columns: list[dict[str, Any]] = []
        for field in schema:
            metadata = field.metadata or {}
            column: dict[str, Any] = {
                "name": field.name,
                "type": str(field.type),
            }
            error_bound = metadata.get(b"Error Bound")
            if error_bound is not None:
                column["error_bound"] = error_bound.decode()
            columns.append(column)

        return {
            "table": table,
            "target": target,
            "columns": columns,
        }

    @classmethod
    def _arrow_table(cls, rows: list[dict[str, Any]]):
        try:
            import pyarrow as pa
        except ImportError as exc:
            cls._last_error = (
                "Missing dependency 'pyarrow'. "
                "Install plugins/modelardb_plugin or add it to the app image."
            )
            raise RuntimeError(cls._last_error) from exc

        return pa.Table.from_pylist(rows)

    @classmethod
    def _validate_uniform_rows(cls, rows: list[dict[str, Any]]) -> None:
        columns = list(rows[0].keys())
        for index, row in enumerate(rows):
            if list(row.keys()) != columns:
                raise ValueError(
                    "all rows must define the same columns in the same order; "
                    f"row 0 has {columns}, row {index} has {list(row.keys())}"
                )

    @classmethod
    def _validate_time_series_type(cls, sql_type: str) -> str:
        normalized = cls._normalize_type(sql_type)
        if normalized in _TIME_SERIES_TYPES or _TIME_SERIES_FIELD_BOUND_RE.match(normalized):
            return normalized
        raise ValueError(
            f"unsupported ModelarDB time-series column type '{sql_type}'. "
            "Use TIMESTAMP, TAG, FIELD, FIELD(5.0), or FIELD(5.0%)."
        )

    @classmethod
    def _validate_table_type(cls, sql_type: str) -> str:
        normalized = cls._normalize_type(sql_type)
        if normalized in _TABLE_TYPES:
            return normalized
        raise ValueError(
            f"unsupported ModelarDB table column type '{sql_type}'. "
            "Use regular table types such as STRING, BOOLEAN, INT, DOUBLE, or TIMESTAMP."
        )

    @classmethod
    def _normalize_type(cls, sql_type: str) -> str:
        if not isinstance(sql_type, str) or not sql_type.strip():
            raise ValueError(
                "column type must be a non-empty string, for example TIMESTAMP, TAG, or FIELD"
            )
        return " ".join(sql_type.strip().upper().split())

    @classmethod
    def _is_already_exists_error(cls, exc: Exception) -> bool:
        """Recognise only a genuine "table is already there" failure.

        This used to be ``"already" in msg or "exists" in msg``, which
        swallowed any error whose text happened to contain either word -- a
        permission or quota failure was reported as a ready table.
        """
        return bool(_ALREADY_EXISTS_RE.search(str(exc)))

    @classmethod
    def _describe_table_with_retry(
        cls,
        table: str,
        *,
        target: str,
        attempts: int = 10,
        delay_s: float = 0.2,
    ) -> dict[str, Any]:
        last_exc = None
        for attempt in range(max(1, attempts)):
            try:
                return cls.describe_table(table, target=target)
            except Exception as exc:
                last_exc = exc
                if not cls._is_table_not_found_error(exc) or attempt >= attempts - 1:
                    break
                time.sleep(delay_s)
        raise last_exc

    @classmethod
    def _is_table_not_found_error(cls, exc: Exception) -> bool:
        message = str(exc).lower()
        return "not found" in message or "does not exist" in message
