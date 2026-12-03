# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class CommandOutcome:
    """Structured terminal outcome returned by ``handle_command``."""
    success: bool
    reason: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)
