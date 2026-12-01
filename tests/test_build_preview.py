import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(importlib.util.find_spec("openai"), "DashScope extra is required")
class PreviewSceneTests(unittest.TestCase):
    def setUp(self):
        from scripts.catapult_program import LivePreview
        from besiege_cli.orchestrator import OrchestratorCommandError
        from besiege_cli.session import DEFAULT_SANDBOX_LEVEL

        self.preview = LivePreview(Path("."))
        self.preview.changed_scene = True
        self.preview.orchestrator = self.game = Mock()
        self.game.read_state.return_value = dict(scene=DEFAULT_SANDBOX_LEVEL, simulating=False, last_command_sequence=123)
        self.game.send_command.side_effect = [123, 124, 125, 126]
        self.game.install_machine.return_value = "preview.bsg"
        self.error = OrchestratorCommandError("Command sequence 123 (load_machine) failed: load_machine_failed=")

    def test_first_load_after_scene_change_retries_same_frame(self):
        self.game.wait_for_command_result.side_effect = [self.error, {}]
        with patch("scripts.design_once.sleep") as sleep:
            self.preview.load(Path("frame.bsg"))
        self.assertEqual(self.game.send_command.call_count, 2)
        self.game.install_machine.assert_called_once()
        sleep.assert_called_once_with(1)

    def test_superflat_preview_loads_machine_in_native_editor(self):
        from besiege_cli.native_level import NATIVE_SCENE
        from buildarena.paths import PROJECT_ROOT
        from scripts.design_once import LivePreview

        preview = LivePreview(Path("candidate"), PROJECT_ROOT / "control/flat_level/BuildArenaSuperflat.blv")
        self.game.read_state.return_value.update(scene=NATIVE_SCENE, simulating=False)
        with patch("scripts.design_once.get_besiege_data_path", return_value=Path("game")), \
             patch("besiege_cli.orchestrator.BesiegeOrchestrator", return_value=self.game), \
             patch("besiege_cli.session.ensure_game"), patch("besiege_cli.paths.mod_data_dir"), \
             patch("besiege_cli.session.ensure_sandbox") as sandbox, \
             patch("besiege_cli.native_level.NativeLevelSession") as bridge:
            preview.prepare()
            preview.load(Path("frame.bsg"))
        sandbox.assert_not_called()
        args = bridge.return_value.load.call_args.args
        self.assertEqual((args[0], args[2]), (self.game, Path("candidate/preview")))
        self.game.send_command.assert_called_once_with("load_machine", path="preview.bsg")

    def test_preexisting_scene_and_superseding_commands_do_not_retry(self):
        self.game.wait_for_command_result.side_effect = self.error
        self.preview.changed_scene = False
        with self.assertRaisesRegex(RuntimeError, "load_machine_failed"):
            self.preview.load(Path("frame.bsg"))
        self.game.send_command.assert_called_once()
        self.preview.changed_scene = True
        self.game.read_state.return_value["last_command_sequence"] = 800
        with patch("scripts.design_once.sleep"), self.assertRaisesRegex(RuntimeError, "Another game command"):
            self.preview.load(Path("frame.bsg"))
        self.assertEqual(self.game.send_command.call_count, 2)
