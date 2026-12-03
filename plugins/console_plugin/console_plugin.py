# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Small discovery and packaging fixture; not a default runtime dependency."""

from ai_nn_controller.plugin_framework import AicPlugin, aic_plugin


@aic_plugin(name="ConsolePlugin", plugin_type="generic")
class ConsolePlugin(AicPlugin):
    @classmethod
    def connect(cls):
        cls.obs.log.info("plugin_connected")

    @classmethod
    def disconnect(cls):
        cls.obs.log.info("plugin_disconnected")

    @classmethod
    def emit(cls, event, level="INFO", **fields):
        logger = cls.obs.log
        method = {
            "DEBUG": logger.debug,
            "INFO": logger.info,
            "WARN": logger.warning,
            "WARNING": logger.warning,
            "ERROR": logger.error,
        }.get(str(level).upper(), logger.info)
        method(event, **fields)
