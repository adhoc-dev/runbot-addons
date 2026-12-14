from datetime import timedelta
from unittest.mock import mock_open, patch

from odoo import fields
from odoo.addons.runbot.tests.common import RunbotCase
from odoo.tests import tagged

from ..models.runbot_build import ODOO_CUT_MARK, ODOO_PASS_TIME, ODOO_WAIT_LIMIT


@tagged("-at_install", "post_install")
class TestOdooTurn(RunbotCase):
    def setUp(self):
        super().setUp()
        self.wait_step, self.send_step, self.get_step = (
            self.Step.create({"name": name}) for name in ("wait-odoo-turno", "send-db-to-upgrade", "get-db-from-odoo")
        )

    def _build(self, step, minutes_in_step):
        build = self.Build.create({"params_id": self.base_params.id})
        build.write(
            {
                "local_state": "testing",
                "active_step": step.id,
                "job_start": fields.Datetime.now() - timedelta(minutes=minutes_in_step),
            }
        )
        return build

    def test_queue_goes_by_order_of_arrival(self):
        arrived_last = self._build(self.wait_step, 5)
        arrived_first = self._build(self.wait_step, 30)
        self.assertEqual(arrived_first._odoo_turn()["state"], "go")
        turn = arrived_last._odoo_turn()
        self.assertEqual((turn["state"], turn["position"], turn["ahead"]), ("wait", 2, arrived_first.ids))

    def test_build_at_upgrade_odoo_com_keeps_the_turn(self):
        # Waiting longer does not put a build ahead of the one whose database is at upgrade.odoo.com.
        waiting = self._build(self.wait_step, 30)
        holder = self._build(self.send_step, 2)
        for step in (self.send_step, self.get_step):
            holder.active_step = step
            turn = waiting._odoo_turn()
            self.assertEqual((turn["state"], turn["ahead"]), ("wait", holder.ids))
        holder.local_state = "done"
        self.assertEqual(waiting._odoo_turn()["state"], "go")

    def test_builds_out_of_the_queue_do_not_count(self):
        self._build(self.wait_step, 30).local_state = "done"
        self._build(self.Step.create({"name": "run-pre-odoo-scripts"}), 30)
        self.assertEqual(self._build(self.wait_step, 1)._odoo_turn()["state"], "go")
        not_waiting = self._build(self.Step.create({"name": "spawn-fase-b"}), 1)
        self.assertEqual(not_waiting._odoo_turn()["state"], "go")

    def test_cut_on_arrival_when_the_builds_ahead_do_not_fit(self):
        fit = ODOO_WAIT_LIMIT // ODOO_PASS_TIME
        for minutes in range(fit):
            self._build(self.wait_step, 30 + minutes)
        build = self._build(self.wait_step, 0)
        self.assertEqual(build._odoo_turn(arrival=True)["state"], "wait")
        self._build(self.send_step, 5)
        self.assertEqual(build._odoo_turn()["state"], "wait")
        turn = build._odoo_turn(arrival=True)
        self.assertEqual((turn["state"], len(turn["ahead"])), ("cut", fit + 1))
        self.assertIn("Rebuild it later", turn["message"])

    def test_cut_after_the_wait_limit_unless_it_is_its_turn(self):
        holder = self._build(self.send_step, 5)
        build = self._build(self.wait_step, ODOO_WAIT_LIMIT // 60 + 1)
        self.assertEqual(build._odoo_turn()["state"], "cut")
        holder.local_state = "done"
        self.assertEqual(build._odoo_turn()["state"], "go")

    def test_cut_makes_the_build_ko(self):
        build = self._build(self.wait_step, 0)
        log = "odoo-turn: place 2, after 0 min in the queue\n"
        self.assertEqual(self._results(build, log), {})
        log += f"{ODOO_CUT_MARK} 4 ahead, they would not finish in 60 min. Rebuild it later.\n"
        self.assertEqual(self._results(build, log), {"local_result": "ko"})
        self.assertTrue(
            any(
                "4 ahead, they would not finish in 60 min. Rebuild it later." in m
                for m in build.log_ids.mapped("message")
            )
        )

    def _results(self, build, log):
        with patch("odoo.addons.runbot.common.file_open", mock_open(read_data=log)):
            return build._odoo_turn_results("wait-odoo-turno.txt")

    def test_container_asks_the_route_of_its_build(self):
        build = self._build(self.wait_step, 0)
        params = build._odoo_turn_docker_params("wait-odoo-turno.txt")
        self.assertIn(f"/runbot/upgrade/odoo_turn/{build.id}", str(params["cmd"]))
        self.assertTrue(params["network_enabled"])
