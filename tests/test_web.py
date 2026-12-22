"""Web app startup with a fake keyring failure; no real keyring."""

import configparser
import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import keyring
from keyring.errors import KeyringLocked

UNIT = Path(__file__).parents[1] / "systemd" / "mail-search.service"


class WebStartupTest(unittest.TestCase):
    def test_locked_keyring_exits_with_a_short_message(self):
        with patch.dict(sys.modules), patch.object(keyring, "get_password", side_effect=KeyringLocked("locked")):
            sys.modules.pop("thunderbird_mcp.web", None)
            with self.assertRaisesRegex(SystemExit, "keyring is locked"):
                importlib.import_module("thunderbird_mcp.web")

    def test_service_restarts_are_bounded(self):
        unit = configparser.ConfigParser(strict=False, interpolation=None)
        unit.optionxform = str
        unit.read(UNIT)
        self.assertEqual(unit["Unit"]["StartLimitIntervalSec"], "1d")
        # Far below the 1024 descriptors a leaking keyring daemon can hold.
        self.assertLessEqual(int(unit["Unit"]["StartLimitBurst"]), 100)


if __name__ == "__main__":
    unittest.main()
