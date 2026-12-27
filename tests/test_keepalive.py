import unittest
from unittest.mock import Mock

from scripts.tg_user_bot_keepalive import PLUGIN, ensure_schedule


class TestKeepalive(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.list_plugins.return_value = [{"id": PLUGIN, "enabled": True, "timeout": 0}]
        self.client.get_settings.return_value = {"readable": True, "params": {"run_mode": "daemon"}}
        self.plans = [{"plugin_id": "other"}]
        self.client.scheduler.list_schedules.return_value = self.plans
        self.client.scheduler.save.side_effect = self.plans.append

    def test_check_then_apply_twice(self):
        with self.assertRaisesRegex(ValueError, "--apply"):
            ensure_schedule(self.client)
        self.client.scheduler.save.assert_not_called()
        ensure_schedule(self.client, apply=True)
        ensure_schedule(self.client, apply=True)
        self.client.scheduler.save.assert_called_once()
        self.assertEqual(self.plans[-1]["params"], {})
        self.assertEqual(self.plans[-1]["cron"], "*/5 * * * *")
        self.client.scheduler.run_now.assert_not_called()

    def test_preserve_disabled_or_custom_schedule(self):
        ensure_schedule(self.client, apply=True)
        plan = self.plans[-1].copy()
        for change in ({"enabled": False}, {"cron": "0 * * * *"}, {"use_saved_settings": False}):
            self.plans[-1] = {**plan, **change}
            with self.assertRaises(ValueError):
                ensure_schedule(self.client, apply=True)
        self.client.scheduler.save.assert_called_once()

    def test_refuse_non_daemon(self):
        self.client.get_settings.return_value["params"]["run_mode"] = "check"
        with self.assertRaises(ValueError):
            ensure_schedule(self.client, apply=True)
        self.client.scheduler.save.assert_not_called()
