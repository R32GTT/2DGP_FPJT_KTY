"""PlayGame 진입점이 저장된 성능 기록 설정을 적용하는지 확인한다."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from prototype.game_entry import main


class GameEntryTests(unittest.TestCase):
    def test_enabled_setting_starts_profiler_and_child_runs_game(self):
        with TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"LOCALAPPDATA": directory, "REVENANT_PROFILE_CHILD": ""}):
                with patch("prototype.settings.load_settings", return_value=SimpleNamespace(profile_cpu=True)):
                    with patch("prototype.profiler.main") as profile, patch("prototype.__main__.main") as game:
                        main()
                        profile.assert_called_once_with(["--module", "prototype.game_entry"])
                        game.assert_not_called()
                        self.assertTrue((Path(directory) / "RevenantLost" / "logs" / "startup.log").exists())
            with patch.dict(os.environ, {"LOCALAPPDATA": directory, "REVENANT_PROFILE_CHILD": "1"}):
                with patch("prototype.settings.load_settings", return_value=SimpleNamespace(profile_cpu=True)):
                    with patch("prototype.profiler.main") as profile, patch("prototype.__main__.main") as game:
                        main()
                        game.assert_called_once_with([])
                        profile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
