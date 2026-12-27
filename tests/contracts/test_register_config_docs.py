# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Documented register.conf samples must work when copied into a deployment."""

from pathlib import Path
import re
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[2]
REGISTER = ROOT / "controller_components" / "register"
parse_config = runpy.run_path(str(REGISTER / "register_utils" / "parse_config.py"))["parse_config"]


@pytest.mark.parametrize("doc", [
    "README.md",
    "docs/getting_started/configuration.rst",
    "docs/api/register.rst",
])
def test_documented_register_config_matches_shipped_settings(doc, tmp_path):
    sample = re.search(
        r"^ *registration_ip_address = .*?^ *register_sub = [^\n]*",
        (ROOT / doc).read_text(), re.S | re.M,
    ).group()
    copied = tmp_path / "register.conf"
    copied.write_text(sample)

    assert parse_config(copied) == parse_config(REGISTER / "register.conf")
