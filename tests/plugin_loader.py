# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Load the project's one-file plugin distributions in tests."""

import importlib
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRAMEWORK_ROOT = ROOT / "controller_components"
PLUGINS_ROOT = ROOT / "plugins"


def ensure_framework() -> None:
    """Make ``ai_nn_controller.plugin_framework`` importable without heavy deps.

    ``ai_nn_controller/__init__.py`` eagerly imports ``AicController`` (pulling
    in ``zmq``) and ``decorators.aic_app`` (pulling in ``fastapi``); plugins
    need neither. Install a namespace-package shim so submodules resolve
    without executing that ``__init__``.

    The shim is (re)installed whenever the current entry is missing or is not
    package-shaped, so a stub left behind by another test degrades into a
    replacement instead of cascading import failures.
    """
    if str(FRAMEWORK_ROOT) not in sys.path:
        sys.path.insert(0, str(FRAMEWORK_ROOT))

    existing = sys.modules.get("ai_nn_controller")
    if existing is None or not getattr(existing, "__path__", None):
        package = types.ModuleType("ai_nn_controller")
        package.__path__ = [str(FRAMEWORK_ROOT / "ai_nn_controller")]
        sys.modules["ai_nn_controller"] = package


def load_plugin(distribution: str, plugin_name: str):
    """Import an in-tree direct-class plugin module.

    Args:
        distribution: Package/directory name under ``plugins/``, for example
            ``"modelardb_plugin"``.
        plugin_name: Name the plugin registers under, for example
            ``"ModelarDB"``. Dropped from ``PluginManager`` first, because
            ``register()`` refuses a duplicate name and every test reloads.
    """
    ensure_framework()

    from ai_nn_controller.plugin_framework import PluginManager

    PluginManager._plugins.pop(plugin_name, None)

    source = PLUGINS_ROOT / distribution
    module_file = source / f"{distribution}.py"
    if not module_file.is_file():
        raise AssertionError(
            f"{distribution} is not laid out as a one-file module: expected {module_file}"
        )
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

    sys.modules.pop(distribution, None)
    module = importlib.import_module(distribution)

    # Importing the package is what registers the plugin. If that stopped
    # happening — a renamed class, an __init__ that no longer imports .plugin —
    # fail here rather than somewhere confusing downstream.
    assert PluginManager.has(plugin_name), (
        f"importing {distribution} did not register {plugin_name!r}; "
        f"registry holds {sorted(PluginManager.list_plugins())}"
    )
    return module
