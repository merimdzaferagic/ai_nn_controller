# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Entry-point discovery for plugin package bootstrapping."""

from __future__ import annotations

from importlib.metadata import entry_points

from ..config import vprint
from .AicPlugin import AicPlugin
from .plugin_manager import PluginManager

PLUGIN_ENTRYPOINT_GROUP = "ai_nn_controller.plugin_init"
_loaded = False


def _describe_entrypoint(ep) -> str:
    """Return enough package metadata to make startup errors actionable."""
    distribution = getattr(ep, "dist", None)
    distribution_name = getattr(distribution, "name", None)
    if not distribution_name and distribution is not None:
        distribution_name = distribution.metadata.get("Name")
    source = f" from distribution '{distribution_name}'" if distribution_name else ""
    return f"plugin entry point '{ep.name}' ({ep.value}){source}"


def _load_plugin_entrypoint(ep) -> None:
    """Load one direct-class plugin entry point and verify its registration."""
    description = _describe_entrypoint(ep)
    if not ep.name or ":" in ep.name:
        raise RuntimeError(
            f"Invalid {description}: colon-form entry-point names are no longer supported. "
            "Use an opaque bundle name and a direct class target, for example "
            "'my_plugin = my_plugin:MyPlugin'."
        )

    try:
        plugin_class = ep.load()
    except Exception as exc:
        raise RuntimeError(f"Failed to load {description}: {exc}") from exc

    if not isinstance(plugin_class, type) or not issubclass(plugin_class, AicPlugin):
        raise RuntimeError(f"Invalid {description}: target must be an AicPlugin subclass.")

    registered_plugins = PluginManager.all_plugins()
    if plugin_class not in registered_plugins.values():
        raise RuntimeError(
            f"Invalid {description}: the target class was not registered. "
            "Plugin bundles must decorate their entry-point class with @aic_plugin."
        )
    vprint(f"[PluginEntrypoints] Loaded: {ep.name} ({ep.value})")


def load_plugin_entrypoints(group: str = PLUGIN_ENTRYPOINT_GROUP) -> None:
    """Load direct-class plugin entry points once per process."""
    global _loaded
    if _loaded:
        return

    try:
        selected = entry_points().select(group=group)
    except Exception as exc:
        raise RuntimeError(f"Failed to read plugin entry points for group '{group}': {exc}") from exc

    for ep in selected:
        _load_plugin_entrypoint(ep)

    _loaded = True
