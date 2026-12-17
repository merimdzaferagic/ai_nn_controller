# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "controller_components", "ai_nn_controller"))
# controlled_entity from its source too, not an installed copy (after ai_nn_controller,
# whose project folder has the same name as its package)
sys.path.insert(1, os.path.join(ROOT, "controller_components"))
