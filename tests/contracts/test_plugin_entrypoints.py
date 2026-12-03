# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Contract tests for namespaced plugin-distribution discovery."""

from __future__ import annotations

import subprocess
import sys
import types
from importlib.metadata import distributions
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRAMEWORK_PACKAGE = ROOT / "controller_components" / "ai_nn_controller"
framework_namespace = types.ModuleType("ai_nn_controller")
framework_namespace.__path__ = [str(FRAMEWORK_PACKAGE)]
sys.modules.setdefault("ai_nn_controller", framework_namespace)

from ai_nn_controller.plugin_framework import AicPlugin, PluginManager, aic_plugin
from ai_nn_controller.plugin_framework import entrypoints
from ai_nn_controller.AicController import AicController


class _EntryPoints(list):
    def select(self, *, group):
        return [entry_point for entry_point in self if entry_point.group == group]


class _EntryPoint:
    group = entrypoints.PLUGIN_ENTRYPOINT_GROUP

    def __init__(self, name, value, loader):
        self.name = name
        self.value = value
        self._loader = loader

    def load(self):
        return self._loader()


@pytest.fixture(autouse=True)
def reset_plugin_discovery():
    previous_plugins = PluginManager.all_plugins()
    PluginManager._plugins.clear()
    entrypoints._loaded = False
    yield
    PluginManager._plugins.clear()
    PluginManager._plugins.update(previous_plugins)
    entrypoints._loaded = False


def _write_plugin_distribution(root: Path, package: str, class_name: str, plugin_name: str) -> Path:
    project = root / package
    source = project / "src" / package
    source.mkdir(parents=True)
    (source / "__init__.py").write_text(f"from .aic_plugin import {class_name}\n")
    (source / "aic_plugin.py").write_text(
        "from ai_nn_controller.plugin_framework import AicPlugin, aic_plugin\n\n"
        f"@aic_plugin(name={plugin_name!r})\n"
        f"class {class_name}(AicPlugin):\n"
        "    pass\n"
    )
    (project / "pyproject.toml").write_text(
        "[build-system]\nrequires = [\"setuptools\", \"wheel\"]\n"
        "build-backend = \"setuptools.build_meta\"\n\n"
        f"[project]\nname = {package!r}\nversion = \"0.1.0\"\n\n"
        f"[project.entry-points.\"{entrypoints.PLUGIN_ENTRYPOINT_GROUP}\"]\n"
        f"{package} = \"{package}.aic_plugin:{class_name}\"\n\n"
        "[tool.setuptools.packages.find]\nwhere = [\"src\"]\n"
    )
    return project


def test_two_installed_namespaced_distributions_load_together(tmp_path, monkeypatch):
    first = _write_plugin_distribution(tmp_path, "first_plugin", "FirstPlugin", "FirstPlugin")
    second = _write_plugin_distribution(tmp_path, "second_plugin", "SecondPlugin", "SecondPlugin")
    site_packages = tmp_path / "site-packages"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-build-isolation",
            "--target",
            str(site_packages),
            str(first),
            str(second),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    monkeypatch.syspath_prepend(str(site_packages))
    discovered = [
        entry_point
        for distribution in distributions(path=[str(site_packages)])
        for entry_point in distribution.entry_points
        if entry_point.group == entrypoints.PLUGIN_ENTRYPOINT_GROUP
    ]
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints(discovered))

    entrypoints.load_plugin_entrypoints()

    assert set(PluginManager.list_plugins()) == {"FirstPlugin", "SecondPlugin"}


def test_legacy_colon_entrypoint_name_fails_clearly(monkeypatch):
    entry_point = _EntryPoint("legacy_plugin:aic_plugin", "legacy.aic_plugin:LegacyPlugin", lambda: None)
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints([entry_point]))

    with pytest.raises(RuntimeError, match="colon-form entry-point names"):
        entrypoints.load_plugin_entrypoints()


def test_broken_entrypoint_target_fails_clearly(monkeypatch):
    def broken_loader():
        raise ImportError("missing dependency")

    entry_point = _EntryPoint("broken_plugin", "broken.aic_plugin:BrokenPlugin", broken_loader)
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints([entry_point]))

    with pytest.raises(RuntimeError, match="Failed to load plugin entry point 'broken_plugin'"):
        entrypoints.load_plugin_entrypoints()


def test_non_plugin_entrypoint_target_fails_clearly(monkeypatch):
    entry_point = _EntryPoint("wrong_target", "wrong.target:not_a_plugin", lambda: object())
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints([entry_point]))

    with pytest.raises(RuntimeError, match="target must be an AicPlugin subclass"):
        entrypoints.load_plugin_entrypoints()


def test_empty_bundle_fails_when_target_was_not_registered(monkeypatch):
    class EmptyPlugin(AicPlugin):
        pass

    entry_point = _EntryPoint("empty_plugin", "empty.aic_plugin:EmptyPlugin", lambda: EmptyPlugin)
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints([entry_point]))

    with pytest.raises(RuntimeError, match="target class was not registered"):
        entrypoints.load_plugin_entrypoints()


def test_preimported_plugin_class_is_accepted(monkeypatch):
    @aic_plugin(name="PreimportedPlugin")
    class PreimportedPlugin(AicPlugin):
        pass

    entry_point = _EntryPoint(
        "preimported_plugin",
        "preimported.aic_plugin:PreimportedPlugin",
        lambda: PreimportedPlugin,
    )
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints([entry_point]))

    entrypoints.load_plugin_entrypoints()

    assert PluginManager.get("PreimportedPlugin") is PreimportedPlugin


def test_duplicate_plugin_diagnostic_names_existing_owner(monkeypatch):
    @aic_plugin(name="SharedPlugin")
    class ExistingPlugin(AicPlugin):
        pass

    def load_duplicate():
        @aic_plugin(name="SharedPlugin")
        class AttemptedPlugin(AicPlugin):
            pass

        return AttemptedPlugin

    entry_point = _EntryPoint("attempted_plugin", "attempted.aic_plugin:AttemptedPlugin", load_duplicate)
    monkeypatch.setattr(entrypoints, "entry_points", lambda: _EntryPoints([entry_point]))

    with pytest.raises(RuntimeError, match=r"ExistingPlugin.*AttemptedPlugin"):
        entrypoints.load_plugin_entrypoints()


def test_plugin_connect_failure_aborts_startup():
    @aic_plugin(name="BrokenPlugin")
    class BrokenPlugin(AicPlugin):
        @classmethod
        def connect(cls):
            raise ConnectionError("service unavailable")

    with pytest.raises(RuntimeError, match=r"BrokenPlugin.*ConnectionError.*service unavailable"):
        AicController._connect_plugins()


def test_plugins_disconnect_once_in_reverse_connection_order():
    events = []

    def plugin(plugin_name):
        @aic_plugin(name=plugin_name)
        class LifecyclePlugin(AicPlugin):
            @classmethod
            def connect(cls):
                events.append(f"connect:{plugin_name}")

            @classmethod
            def disconnect(cls):
                events.append(f"disconnect:{plugin_name}")

        return LifecyclePlugin

    plugin("First")
    plugin("Second")
    plugin("Third")

    controller = AicController.__new__(AicController)
    controller._connected_plugins = controller._connect_plugins()
    controller._disconnect_connected_plugins()
    controller._disconnect_connected_plugins()

    assert events == [
        "connect:First",
        "connect:Second",
        "connect:Third",
        "disconnect:Third",
        "disconnect:Second",
        "disconnect:First",
    ]


def test_failed_connect_rolls_back_failing_and_connected_plugins():
    events = []

    @aic_plugin(name="First")
    class FirstPlugin(AicPlugin):
        @classmethod
        def connect(cls):
            events.append("connect:First")

        @classmethod
        def disconnect(cls):
            events.append("disconnect:First")

    @aic_plugin(name="Broken")
    class BrokenPlugin(AicPlugin):
        @classmethod
        def connect(cls):
            events.append("connect:Broken")
            raise ConnectionError("partially initialized")

        @classmethod
        def disconnect(cls):
            events.append("disconnect:Broken")

    @aic_plugin(name="NeverReached")
    class NeverReachedPlugin(AicPlugin):
        @classmethod
        def connect(cls):
            events.append("connect:NeverReached")

    with pytest.raises(RuntimeError, match=r"Broken.*partially initialized"):
        AicController._connect_plugins()

    assert events == [
        "connect:First",
        "connect:Broken",
        "disconnect:Broken",
        "disconnect:First",
    ]


def test_cleanup_error_does_not_mask_connect_error(capsys):
    events = []

    @aic_plugin(name="Healthy")
    class HealthyPlugin(AicPlugin):
        @classmethod
        def connect(cls):
            events.append("connect:Healthy")

        @classmethod
        def disconnect(cls):
            events.append("disconnect:Healthy")

    @aic_plugin(name="BrokenCleanup")
    class BrokenCleanupPlugin(AicPlugin):
        @classmethod
        def connect(cls):
            raise ConnectionError("primary failure")

        @classmethod
        def disconnect(cls):
            events.append("disconnect:BrokenCleanup")
            raise RuntimeError("cleanup failure")

    with pytest.raises(RuntimeError, match=r"BrokenCleanup.*primary failure"):
        AicController._connect_plugins()

    assert events == [
        "connect:Healthy",
        "disconnect:BrokenCleanup",
        "disconnect:Healthy",
    ]
    assert "cleanup failure" in capsys.readouterr().out


def test_plugin_can_reconnect_after_failed_startup_rollback():
    attempts = 0
    active = []

    @aic_plugin(name="Retryable")
    class RetryablePlugin(AicPlugin):
        @classmethod
        def connect(cls):
            nonlocal attempts
            attempts += 1
            active.append("Retryable")
            if attempts == 1:
                raise ConnectionError("try again")

        @classmethod
        def disconnect(cls):
            active.remove("Retryable")

    with pytest.raises(RuntimeError, match="try again"):
        AicController._connect_plugins()
    assert active == []

    connected = AicController._connect_plugins()
    assert active == ["Retryable"]
    AicController._disconnect_plugins(connected)
    assert active == []
