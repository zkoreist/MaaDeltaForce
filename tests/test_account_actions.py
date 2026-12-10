from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent.accounts import AccountPaths, AccountRunExit
from agent.actions import BlackSiteCraftOrchestrator
from agent.craft_service import load_user_config
from agent.profit_service import add_persisted_exclude, fcp, fetch_best_hourly_plan


class AccountCraftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.action = BlackSiteCraftOrchestrator()
        self.context = Mock()
        self.context.tasker.stopping = False
        self.context.run_recognition.return_value = SimpleNamespace(hit=False, best_result=None)
        self.action._grab_image = Mock(return_value=object())

    def run_rotation(self, **params):
        argv = SimpleNamespace(custom_action_param=json.dumps(params or {"finish_and_close": True}))
        return self.action.run(self.context, argv)

    def test_logged_out_account_stops_without_navigating_into_game(self) -> None:
        self.action._is_on_craft_page = Mock(return_value=False)
        self.action._resolve_department_candidates = Mock(return_value=({}, True))
        self.action._is_start_login_required = Mock(return_value=True)

        self.assertFalse(self.run_rotation().success)
        self.context.run_task.assert_not_called()
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_LOGIN)
        self.assertTrue(self.action.last_exit_confirmed)

    def test_login_appearing_during_game_entry_yields_to_rotation(self) -> None:
        self.action._is_on_craft_page = Mock(return_value=False)
        self.action._resolve_department_candidates = Mock(return_value=({}, True))
        self.action._is_start_login_required = Mock(side_effect=[False, True])

        self.assertFalse(self.run_rotation().success)
        self.context.run_task.assert_called_once_with(
            "EnterBlackSiteEntry",
            pipeline_override={"CloudStartLoginRequired": {"action": "DoNothing"}},
        )
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_LOGIN)
        self.assertTrue(self.action.last_exit_confirmed)

    def test_security_screen_precedes_login_resemblance(self) -> None:
        self.action._is_on_craft_page = Mock(return_value=False)
        self.action._resolve_department_candidates = Mock(return_value=({}, True))
        self.action._check_security_verify = Mock(return_value="G.T.I. SECURITY")
        self.action._is_start_login_required = Mock(return_value=True)
        self.action._notify_security_verify = Mock()
        self.action._exit_cloud_game_for_wait = Mock(return_value=False)

        self.assertFalse(self.run_rotation().success)
        self.action._is_start_login_required.assert_not_called()
        self.action._notify_security_verify.assert_called_once()
        self.action._exit_cloud_game_for_wait.assert_called_once()
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.NEEDS_SECURITY_VERIFICATION)
        self.assertFalse(self.action.last_exit_confirmed)

    def test_partial_cycle_exits_and_records_both_outcomes(self) -> None:
        self.action._run_one_cycle = Mock(return_value=([3600], {"tech"}, {"work"}))
        self.action._exit_cloud_game_for_wait = Mock(return_value=True)

        self.assertTrue(self.run_rotation().success)
        self.action._run_one_cycle.assert_called_once()
        self.action._exit_cloud_game_for_wait.assert_called_once()
        self.assertEqual(self.action.last_cycle_status, AccountRunExit.PARTIAL)
        self.assertTrue(self.action.last_exit_confirmed)

    def test_close_only_does_not_run_a_craft_cycle(self) -> None:
        self.action._run_one_cycle = Mock()
        self.action._exit_cloud_game_for_wait = Mock(return_value=True)

        self.assertTrue(self.run_rotation(close_existing_shell=True).success)
        self.action._run_one_cycle.assert_not_called()
        self.action._exit_cloud_game_for_wait.assert_called_once()

    def test_confirmed_craft_and_bench_state_are_scoped_to_slot(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            main_account = AccountPaths(1, root)
            second_account = AccountPaths(2, root)
            main_account.user_config.write_text("armor:\n  - [测试配方, 2]\n", encoding="utf-8")
            action = BlackSiteCraftOrchestrator(second_account)
            action._grab_image = self.action._grab_image
            action._read_action_button_and_hint = Mock(return_value=("生产", (1120, 633), ""))
            action._click = Mock()
            action._ensure_back_on_craft_page = Mock(return_value=object())
            action._is_on_craft_page = Mock(return_value=True)
            action._scan_department_status = Mock(return_value=(3600, "timer='01:00:00'"))

            with patch("agent.actions.time.sleep"):
                self.assertTrue(
                    action._execute_selected_item_craft(self.context, "armor", "测试配方", consume_config=True)
                )
            action._save_bench_state({"armor": (3600, "timer='01:00:00'")})

            self.assertEqual(load_user_config(main_account.user_config)["armor"][0][1], 2)
            self.assertEqual(load_user_config(second_account.user_config)["armor"][0][1], 1)
            self.assertFalse(main_account.bench_state.exists())
            self.assertTrue(second_account.bench_state.is_file())

    def test_cached_profit_plan_respects_only_its_slots_exclusions(self) -> None:
        with TemporaryDirectory() as temp_dir:
            main_account = AccountPaths(1, Path(temp_dir))
            second_account = AccountPaths(2, Path(temp_dir))
            recipe_name = "测试配方"
            add_persisted_exclude(recipe_name, path=main_account.profit_exclude)
            place = fcp.PLACE_OPTIONS[0]
            recipes = {place["id"]: [{"output_name": recipe_name, "profit_per_hour": 1000}]}

            with patch.object(fcp, "fetch_snapshot", return_value={}), patch.object(
                fcp, "recommend_best_per_place", return_value=recipes
            ):
                main_plan = fetch_best_hourly_plan(
                    save_path=main_account.profit_plan, exclude_path=main_account.profit_exclude
                )
                second_plan = fetch_best_hourly_plan(
                    save_path=second_account.profit_plan, exclude_path=second_account.profit_exclude
                )
            self.assertEqual(main_plan["departments"][place["dfauto"]], [])
            self.assertEqual(second_plan["departments"][place["dfauto"]][0]["game_name"], recipe_name)
            self.assertTrue(second_account.profit_plan.is_file())
