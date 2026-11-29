import builtins
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

_open = builtins.open


def _open_without_debug_log(file, *args, **kwargs):
    if isinstance(file, (str, os.PathLike)) and os.path.basename(file) == "tsum_debug.log":
        file = os.devnull
    return _open(file, *args, **kwargs)


with patch("builtins.open", side_effect=_open_without_debug_log):
    import tsum_login
    with patch.object(tsum_login, "resolve_appver"):
        import tsum_bot


SESSION = {"userid": "u1", "hash": "h", "checkval": "c", "uuid": "uuid-1"}


class LimitTests(unittest.TestCase):
    def test_general_user_is_limited_to_ten_per_request(self):
        self.assertIsNone(tsum_bot.full_guest_limit_error(1, privileged=False))
        self.assertIsNone(tsum_bot.full_guest_limit_error(10, privileged=False))
        self.assertIsNotNone(tsum_bot.full_guest_limit_error(11, privileged=False))

    def test_privileged_user_is_unlimited(self):
        self.assertIsNone(tsum_bot.full_guest_limit_error(11, privileged=True))
        self.assertIsNone(tsum_bot.full_guest_limit_error(5000, privileged=True))

    def test_zero_or_negative_is_rejected_for_everyone(self):
        for privileged in (False, True):
            self.assertIsNotNone(tsum_bot.full_guest_limit_error(0, privileged))

    def test_privilege_follows_bot_owner_list_not_server_admin(self):
        with patch.object(tsum_bot, "bot_owner_ids", return_value={42}):
            self.assertTrue(tsum_bot.is_privileged_user(Mock(id=42)))
            self.assertFalse(tsum_bot.is_privileged_user(Mock(id=7)))


class PlanTests(unittest.TestCase):
    def keys(self, do_box, do_premium):
        return [(key, value) for _label, key, value in tsum_bot.full_guest_plan(do_box, do_premium)]

    def test_coin_then_level_is_always_first(self):
        self.assertEqual(self.keys(False, False), [
            ("coin", tsum_bot.FULL_GUEST_COIN), ("exp", tsum_bot.FULL_GUEST_EXP)])

    def test_box_only(self):
        self.assertEqual(self.keys(True, False)[-1], ("box", tsum_bot.DEFAULT_SELECT_BOX_ID))

    def test_premium_only_skips_box_and_topup(self):
        self.assertEqual(self.keys(False, True), [
            ("coin", tsum_bot.FULL_GUEST_COIN), ("exp", tsum_bot.FULL_GUEST_EXP),
            ("gacha_full", tsum_bot.DEFAULT_PREMIUM_GACHA_ID)])

    def test_box_then_topup_then_premium(self):
        self.assertEqual(self.keys(True, True), [
            ("coin", tsum_bot.FULL_GUEST_COIN), ("exp", tsum_bot.FULL_GUEST_EXP),
            ("box", tsum_bot.DEFAULT_SELECT_BOX_ID),
            ("coin", tsum_bot.PREMIUM_FILL_COINS),
            ("gacha_full", tsum_bot.DEFAULT_PREMIUM_GACHA_ID)])


class OneAccountTests(unittest.TestCase):
    def setUp(self):
        for name in ("_save_orphan_guest", "_save_guest_transfer", "_dbg"):
            p = patch.object(tsum_bot, name)
            p.start()
            self.addCleanup(p.stop)
        mark = patch.object(tsum_bot.tsum_guest, "mark_pending_done")
        mark.start()
        self.addCleanup(mark.stop)
        self.forge = Mock()
        p = patch.object(tsum_bot, "Forge", return_value=self.forge)
        p.start()
        self.addCleanup(p.stop)

    def run_one(self, forge_results, do_box=False, do_premium=False, issue=("nid", "npw")):
        with patch.object(tsum_bot.tsum_guest, "guest_create", return_value=(dict(SESSION), None)), \
             patch.object(tsum_bot.tsum_guest, "guest_issue_transfer", return_value=issue), \
             patch.object(tsum_bot, "forge_sync", side_effect=forge_results) as fs, \
             patch.object(tsum_bot.time, "sleep"):
            res = tsum_bot._full_guest_one("socks5h://x", do_box, do_premium)
        return res, fs

    def test_success_runs_steps_in_order_and_returns_transfer(self):
        results = [({"ok": 1}, "ok")] * 2
        res, fs = self.run_one(results)
        self.assertEqual(res, {"ok": True, "nid": "nid", "npw": "npw"})
        self.assertEqual([next(iter(c.kwargs.keys() - {"sess", "f"})) for c in fs.call_args_list],
                         ["coin", "exp"])
        self.assertEqual(fs.call_args.kwargs["sess"]["userid"], "u1")
        tsum_bot._save_guest_transfer.assert_called_once()

    def test_failure_in_box_stops_account_and_keeps_orphan(self):
        results = [({"ok": 1}, "ok"), ({"ok": 1}, "ok"), (None, "現在セレクトBOXが開催されていないため実行できません。\n詳細")]
        res, fs = self.run_one(results, do_box=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["step"], "セレクトBOX完売")
        self.assertIn("開催", res["error"])
        self.assertEqual(fs.call_count, 3)
        tsum_bot._save_orphan_guest.assert_called_once()
        tsum_bot._save_guest_transfer.assert_not_called()

    def test_transfer_failure_is_not_reported_as_success(self):
        results = [({"ok": 1}, "ok")] * 2
        res, _ = self.run_one(results, issue=(None, "retmsg"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["step"], "引き継ぎ発行")
        tsum_bot._save_guest_transfer.assert_not_called()

    def test_guest_creation_failure_reports_step(self):
        with patch.object(tsum_bot.tsum_guest, "guest_create", return_value=(None, "ゲスト認証に失敗しました")), \
             patch.object(tsum_bot, "forge_sync") as fs:
            res = tsum_bot._full_guest_one(None, False, False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["step"], "ゲスト作成")
        fs.assert_not_called()


class TxtAndBatchTests(unittest.IsolatedAsyncioTestCase):
    def test_txt_lists_only_completed_accounts(self):
        rows = [{"ok": True, "nid": "A1", "npw": "p1"}, {"ok": True, "nid": "B2", "npw": "p2"}]
        txt = tsum_bot.full_guest_txt(rows, ["コインMAX", "プレイヤーレベルMAX"], 3)
        self.assertIn("完了: 2件 / 依頼: 3件", txt)
        self.assertIn("引き継ぎ番号: A1", txt)
        self.assertIn("パスワード: p2", txt)
        self.assertIn("【2】", txt)

    async def test_batch_stops_after_consecutive_failures_and_sends_completed_only(self):
        th = Mock()
        progress = Mock(edit=AsyncMock())
        th.send = AsyncMock(return_value=progress)
        outcomes = [{"ok": True, "nid": "N1", "npw": "P1"}] + [
            {"ok": False, "step": "コインMAX", "error": "x"}] * 10
        with patch.object(tsum_bot, "_full_guest_one", side_effect=outcomes) as one, \
             patch.object(tsum_bot, "_unique_game_proxy", return_value=None), \
             patch.object(tsum_bot, "_job_start"), patch.object(tsum_bot, "_job_end"):
            done = await tsum_bot._run_full_guest_batch(th, Mock(id=1), 20, False, False)
        self.assertEqual(len(done), 1)
        self.assertEqual(one.call_count, tsum_bot.FULL_GUEST_FAIL_STOP + 1)
        sent_file = th.send.call_args_list[-1].kwargs["file"]
        self.assertTrue(sent_file.filename.startswith("full_guest_"))
        self.assertTrue(sent_file.filename.endswith(".txt"))

    async def test_batch_with_no_success_sends_no_file(self):
        th = Mock()
        th.send = AsyncMock(return_value=Mock(edit=AsyncMock()))
        with patch.object(tsum_bot, "_full_guest_one",
                          return_value={"ok": False, "step": "x", "error": "y"}), \
             patch.object(tsum_bot, "_unique_game_proxy", return_value=None), \
             patch.object(tsum_bot, "_job_start"), patch.object(tsum_bot, "_job_end"):
            done = await tsum_bot._run_full_guest_batch(th, Mock(id=1), 2, True, True)
        self.assertEqual(done, [])
        for call in th.send.call_args_list:
            self.assertNotIn("file", call.kwargs)


class ModalValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_general_user_over_limit_is_refused_before_ticket(self):
        modal = tsum_bot.FullGuestCountModal(privileged=False)
        modal.count = Mock(value="11")
        interaction = Mock()
        interaction.response.send_message = AsyncMock()
        with patch.object(tsum_bot, "run_full_guest_request", new_callable=AsyncMock) as run:
            await modal.on_submit(interaction)
        run.assert_not_called()
        self.assertIn("10件", interaction.response.send_message.call_args.kwargs["embed"].description)

    async def test_privileged_user_over_limit_is_accepted(self):
        modal = tsum_bot.FullGuestCountModal(privileged=True)
        modal.count = Mock(value="25")
        interaction = Mock()
        with patch.object(tsum_bot, "run_full_guest_request", new_callable=AsyncMock) as run:
            await modal.on_submit(interaction)
        run.assert_awaited_once_with(interaction, 25)

    async def test_non_numeric_input_is_refused(self):
        modal = tsum_bot.FullGuestCountModal(privileged=True)
        modal.count = Mock(value="abc")
        interaction = Mock()
        interaction.response.send_message = AsyncMock()
        with patch.object(tsum_bot, "run_full_guest_request", new_callable=AsyncMock) as run:
            await modal.on_submit(interaction)
        run.assert_not_called()


class DmDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def make_th_and_dm(self):
        th = Mock()
        th.send = AsyncMock(return_value=Mock(edit=AsyncMock()))
        dm = Mock()
        dm.send = AsyncMock(return_value=Mock(edit=AsyncMock()))
        user = Mock(id=1)
        user.create_dm = AsyncMock(return_value=dm)
        return th, dm, user

    async def test_progress_and_txt_go_to_dm_not_ticket(self):
        th, dm, user = self.make_th_and_dm()
        with patch.object(tsum_bot, "_full_guest_one",
                          return_value={"ok": True, "nid": "N1", "npw": "P1"}), \
             patch.object(tsum_bot, "_unique_game_proxy", return_value=None), \
             patch.object(tsum_bot, "_job_start"), patch.object(tsum_bot, "_job_end"):
            done = await tsum_bot._run_full_guest_batch(th, user, 2, False, False)
        self.assertEqual(len(done), 2)
        file_calls = [c for c in dm.send.call_args_list if "file" in c.kwargs]
        self.assertEqual(len(file_calls), 1)
        self.assertFalse(any("file" in c.kwargs for c in th.send.call_args_list))

    async def test_closed_dm_falls_back_to_ticket(self):
        th, dm, user = self.make_th_and_dm()
        user.create_dm = AsyncMock(side_effect=Exception("closed"))
        with patch.object(tsum_bot, "_full_guest_one",
                          return_value={"ok": True, "nid": "N1", "npw": "P1"}), \
             patch.object(tsum_bot, "_unique_game_proxy", return_value=None), \
             patch.object(tsum_bot, "_job_start"), patch.object(tsum_bot, "_job_end"):
            await tsum_bot._run_full_guest_batch(th, user, 1, False, False)
        self.assertTrue(any("file" in c.kwargs for c in th.send.call_args_list))
        dm.send.assert_not_called()

    async def test_infinite_run_stops_after_current_account_when_stop_pressed(self):
        th, dm, user = self.make_th_and_dm()
        stop_state = {"stop": False}
        calls = {"n": 0}

        def one(proxy, do_box, do_premium):
            calls["n"] += 1
            if calls["n"] == 3:
                stop_state["stop"] = True      # 3件目の作成中にストップが押された想定
            return {"ok": True, "nid": f"N{calls['n']}", "npw": "P"}

        with patch.object(tsum_bot, "_full_guest_one", side_effect=one), \
             patch.object(tsum_bot, "_unique_game_proxy", return_value=None), \
             patch.object(tsum_bot, "_job_start"), patch.object(tsum_bot, "_job_end"):
            done = await tsum_bot._run_full_guest_batch(th, user, None, False, False, stop_state=stop_state)
        self.assertEqual(len(done), 3)           # 作成中だった分は完了させてから止まる
        self.assertEqual(calls["n"], 3)
        txt_call = [c for c in dm.send.call_args_list if "file" in c.kwargs][0]
        txt = txt_call.kwargs["file"].fp.getvalue().decode("utf-8-sig")
        self.assertIn("完了: 3件 / 依頼: 無限", txt)

    async def test_stop_button_sets_flag_and_disables_itself(self):
        state = {"stop": False}
        view = tsum_bot.FullGuestStopView(state)
        interaction = Mock()
        interaction.response.edit_message = AsyncMock()
        await view.stop_run.callback(interaction)
        self.assertTrue(state["stop"])
        self.assertTrue(view.stop_run.disabled)

    async def test_infinite_button_refused_for_general_user(self):
        panel = tsum_bot.FullGuestCountPanelView()
        interaction = Mock()
        interaction.response.send_message = AsyncMock()
        with patch.object(tsum_bot, "deny_unlicensed", new_callable=AsyncMock, return_value=False), \
             patch.object(tsum_bot, "is_privileged_user", return_value=False), \
             patch.object(tsum_bot, "run_full_guest_request", new_callable=AsyncMock) as run:
            await panel.infinite.callback(interaction)
        run.assert_not_called()
        self.assertTrue(interaction.response.send_message.called)

    async def test_infinite_button_runs_for_privileged_user(self):
        panel = tsum_bot.FullGuestCountPanelView()
        interaction = Mock()
        with patch.object(tsum_bot, "deny_unlicensed", new_callable=AsyncMock, return_value=False), \
             patch.object(tsum_bot, "is_privileged_user", return_value=True), \
             patch.object(tsum_bot, "run_full_guest_request", new_callable=AsyncMock) as run:
            await panel.infinite.callback(interaction)
        run.assert_awaited_once_with(interaction, None)


if __name__ == "__main__":
    unittest.main()
