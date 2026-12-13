"""Turning movements of a grouped order with 6 links: a three-leg intersection (a T), like the 8-link four-leg one."""
import io
import json
import os
import tempfile
import unittest

_database_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("TRAFFICLENS_DB", os.path.join(_database_dir.name, "group_tm3.db"))
os.environ.setdefault("OUTSCRAPER_API_KEY", "unit-test-api-key")
os.environ.setdefault("SECRET_KEY", "unit-test-session-secret-that-is-long-enough")
os.environ.setdefault("TRAFFICLENS_OUTSCRAPER_AUTO_POLL", "0")
os.environ.setdefault("TRAFFICLENS_MAINTENANCE", "0")

import app as traffic
from openpyxl import load_workbook
from trafficlens.services import group_turning_movement as gtm
from trafficlens.services import turning_movement as tm
from trafficlens.services import turning_movement_pdf as pdf

PERIOD = {"label": "AM", "start_time": "07:15:00", "end_time": "08:15:00"}
# Volumes of links 1..6: East in/out, West in/out, South (the side road) in/out. Totals balance: 2000 in, 2000 out.
VOLUMES = [900, 800, 700, 850, 400, 350]
# Turns that do not exist at a leg of a T (East right, West left, South through) are sent as 3 on purpose:
# the server must set them to 0.
RATINGS = [dict(u_turn=1, left=2, through=3, right=3), dict(u_turn=1, left=3, through=3, right=2),
           dict(u_turn=1, left=2, through=3, right=3)]
CLEAN = [dict(u_turn=1, left=2, through=3, right=0), dict(u_turn=1, left=0, through=3, right=2),
         dict(u_turn=1, left=2, through=0, right=3)]


def link(offset):
    return {"coords": [[30.138239 + offset, 31.395698], [30.137423 + offset, 31.393946]],
            "path": [[30.138239 + offset, 31.395698], [30.137423 + offset, 31.393946]],
            "road_km": 0.19, "junctions": 0, "no_junctions": True,
            "point_c": [30.129997 + offset, 31.383281], "point_c_distance_km": 1.7}


class ThreeLegGroupTests(unittest.TestCase):
    def setUp(self):
        with traffic.app.app_context():
            d = traffic.db()
            for name, email, role in (("T admin", "gtm3-admin@example.test", "admin"), ("T client", "gtm3-client@example.test", "client")):
                d.execute("INSERT OR IGNORE INTO users(name,email,pw,role) VALUES(?,?,'x',?)", (name, email, role))
            ids = {r["email"]: r["id"] for r in d.execute("SELECT id,email FROM users WHERE email LIKE 'gtm3-%'")}
            d.execute("UPDATE periods SET is_active=1")
            d.commit()
        self.admin = self.login(ids["gtm3-admin@example.test"], "admin")
        self.client = self.login(ids["gtm3-client@example.test"], "client")

    def login(self, uid, role):
        client = traffic.app.test_client()
        with client.session_transaction() as session:
            session.update(uid=uid, role=role, name=role)
        return client

    def order(self, count=6, **overrides):
        body = {"mode": "multi_link", "services": ["volumes"], "date": "2026-10-24", "title": "T junction",
                "links": [link(i * 0.01) for i in range(count)], "periods": [PERIOD],
                "turning_movement": {"turn_classes": RATINGS}}
        body.update(overrides)
        return self.client.post("/api/request-groups", json=body)

    def made(self, **overrides):
        response = self.order(**overrides)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def finish_volumes(self, request_ids, values=VOLUMES):
        with traffic.app.app_context():
            d = traffic.db()
            for rid, value in zip(request_ids, values):
                d.execute("UPDATE volumes_workflows SET status='sent', result_json=? WHERE request_id=?",
                          (json.dumps({"hourly": [{"hour": 7, "value": value, "tolerance": 5.0}]}), rid))
            d.commit()

    def calculated(self, **overrides):
        made = self.made(**overrides)
        self.finish_volumes(made["request_ids"])
        response = self.admin.post(f"/api/groups/{made['group_id']}/turning/calculate", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        return made

    # ------------------------------------------------------------ the option
    def test_six_links_can_carry_the_option_and_the_missing_turns_are_zeroed(self):
        made = self.made()
        with traffic.app.app_context():
            option = gtm.get(made["group_id"])
        self.assertEqual(option["roles"], ["in", "out"] * 3)
        self.assertEqual(option["legs"], ["East", "West", "South"])
        self.assertEqual(option["turn_classes"], CLEAN)

    def test_only_6_or_8_links_are_possible(self):
        for count in (3, 5, 7, 9):
            response = self.order(count=count)
            self.assertEqual(response.status_code, 400, count)
            message = response.get_json()["error"]
            self.assertIn("exactly 8 links", message)
            self.assertIn("exactly 6 links", message)

    def test_every_pair_needs_one_entry_and_one_exit(self):
        for roles, leg in ((["in", "in", "in", "out", "in", "out"], "East"), (["in", "out", "in", "out", "out", "out"], "South")):
            response = self.order(turning_movement={"roles": roles, "turn_classes": RATINGS})
            self.assertEqual(response.status_code, 400)
            self.assertIn(f"{leg} needs one entry and one exit", response.get_json()["error"])

    def test_the_ratings_are_validated(self):
        four = [dict(r) for r in RATINGS] + [dict(RATINGS[0])]
        response = self.order(turning_movement={"turn_classes": four})
        self.assertEqual(response.status_code, 400)
        self.assertIn("all 3 legs", response.get_json()["error"])
        bad = [dict(r) for r in RATINGS]
        bad[0]["left"] = 7
        self.assertEqual(self.order(turning_movement={"turn_classes": bad}).status_code, 400)
        bad = [dict(r) for r in RATINGS]
        bad[2].update(u_turn=0, left=0, right=0)                 # the side road is left with no turn at all
        self.assertEqual(self.order(turning_movement={"turn_classes": bad}).status_code, 400)
        bad = [dict(r) for r in RATINGS]
        bad[1].pop("right")
        self.assertEqual(self.order(turning_movement={"turn_classes": bad}).status_code, 400)

    def test_eight_links_still_work_beside_it(self):
        eight = [dict(u_turn=1, left=2, through=3, right=2)] * 4
        made = self.made(count=8, turning_movement={"turn_classes": eight})
        with traffic.app.app_context():
            self.assertEqual(gtm.get(made["group_id"])["legs"], ["East", "North", "West", "South"])

    # ------------------------------------------------------------ calculating
    def test_it_cannot_be_calculated_before_all_six_volumes_exist(self):
        made = self.made()
        self.finish_volumes(made["request_ids"][:5], VOLUMES[:5])
        response = self.admin.post(f"/api/groups/{made['group_id']}/turning/calculate", json={})
        self.assertEqual(response.status_code, 400)
        self.assertIn("all 6 links", response.get_json()["error"])

    def test_the_volumes_become_the_inflows_and_outflows_of_the_three_legs(self):
        made = self.calculated()
        with traffic.app.app_context():
            option = gtm.get(made["group_id"])
        result = option["result"]
        self.assertEqual(result["legs"], ["East", "West", "South"])
        self.assertEqual(result["original_inflows"], [900, 700, 400])
        self.assertEqual(result["original_outflows"], [800, 850, 350])
        self.assertEqual([sum(row) for row in result["rounded"]], [900, 700, 400])
        self.assertEqual([sum(row.values()) for row in result["movements"]], [900, 700, 400])
        self.assertEqual(option["status"], "Processing")
        self.assertEqual(result["links"], [{"leg": "East", "entry_link": 1, "exit_link": 2},
                                          {"leg": "West", "entry_link": 3, "exit_link": 4},
                                          {"leg": "South", "entry_link": 5, "exit_link": 6}])

    def test_turns_that_do_not_exist_carry_nothing_and_ratings_keep_their_order(self):
        made = self.calculated()
        with traffic.app.app_context():
            movements = gtm.get(made["group_id"])["result"]["movements"]
        self.assertEqual((movements[0]["right"], movements[1]["left"], movements[2]["through"]), (0, 0, 0))
        east, west, south = movements
        self.assertGreater(east["through"], east["left"])
        self.assertGreater(east["left"], east["u_turn"])
        self.assertGreater(west["through"], west["right"])
        self.assertGreater(west["right"], west["u_turn"])
        self.assertGreater(south["right"], south["left"])
        self.assertGreater(south["left"], south["u_turn"])

    def test_a_swapped_pair_swaps_entry_and_exit(self):
        roles = ["in", "out", "out", "in", "in", "out"]
        made = self.calculated(turning_movement={"roles": roles, "turn_classes": RATINGS})
        with traffic.app.app_context():
            result = gtm.get(made["group_id"])["result"]
        self.assertEqual(result["original_inflows"][1], 850)
        self.assertEqual(result["original_outflows"][1], 700)

    def test_the_admin_can_change_the_ratings_before_calculating(self):
        made = self.made()
        self.finish_volumes(made["request_ids"])
        changed = [dict(r) for r in CLEAN]
        changed[0]["u_turn"] = 0
        changed[1]["right"] = 1                               # a non-existent turn sent as 3 is set to 0 again
        changed[1]["left"] = 3
        response = self.admin.post(f"/api/groups/{made['group_id']}/turning/calculate", json={"turn_classes": changed})
        self.assertEqual(response.status_code, 200, response.get_json())
        with traffic.app.app_context():
            option = gtm.get(made["group_id"])
        self.assertEqual(option["turn_classes"][0]["u_turn"], 0)
        self.assertEqual(option["turn_classes"][1]["left"], 0)
        self.assertEqual(option["result"]["movements"][0]["u_turn"], 0)
        self.assertEqual(self.admin.post(f"/api/groups/{made['group_id']}/turning/calculate",
                                         json={"turn_classes": changed[:2]}).status_code, 400)

    # ------------------------------------------------------------ pages and export
    def test_the_admin_page_describes_the_three_legs(self):
        made = self.calculated()
        html = self.admin.get(f"/admin/groups/{made['group_id']}").get_data(as_text=True)
        for text in ("Built from the Traffic volumes of the 6 links", "Links 1 and 2 are East, 3 and 4 West, 5 and 6 South",
                     "form a T", "Turning movements (vehicles)", "does not exist from East", "tmApprove"):
            self.assertIn(text, html)
        self.assertNotIn("North", html.split("Built from the Traffic volumes")[1].split("</section>")[0])
        self.assertIn("5 \\u00b7 South entry", html)           # the map labels the links with their legs (JSON-escaped dot)

    def test_the_client_sees_the_results_only_after_approval(self):
        made = self.calculated()
        page = f"/groups/{made['group_id']}"
        before = self.client.get(page).get_data(as_text=True)
        self.assertIn("traffic volumes of your 6 links", before)
        self.assertNotIn("Turning movements (vehicles)", before)
        self.assertEqual(self.admin.post(f"/api/groups/{made['group_id']}/turning/approve", json={}).status_code, 200)
        after = self.client.get(page).get_data(as_text=True)
        self.assertIn("Turning movements (vehicles)", after)
        self.assertIn("South", after)

    def test_the_excel_export_has_the_three_legs(self):
        made = self.calculated()
        self.admin.post(f"/api/groups/{made['group_id']}/turning/approve", json={})
        response = self.admin.get(f"/groups/{made['group_id']}/export.xlsx")
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(io.BytesIO(response.data))["Turning Movement"]
        rows = [[cell for cell in row] for row in sheet.iter_rows(values_only=True)]
        self.assertEqual([row[0] for row in rows[1:4]], ["East", "West", "South"])
        self.assertEqual([row[-1] for row in rows[1:4]], [900, 700, 400])

    def test_the_order_page_hands_both_layouts_to_the_browser(self):
        response = self.client.get("/study")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("TM_LAYOUTS", html)
        self.assertIn('"6": {"applicable"', html.replace("\n", " "))
        self.assertIn('id="tmLegHelp"', html)
        self.assertIn('id="tmTileText"', html)


class SharedGeometryTests(unittest.TestCase):
    def test_layouts_list_the_turns_that_exist(self):
        layouts = gtm.layouts()
        self.assertEqual(layouts["8"]["legs"], ["East", "North", "West", "South"])
        self.assertEqual(layouts["6"]["legs"], ["East", "West", "South"])
        self.assertEqual(layouts["6"]["applicable"], [["u_turn", "left", "through"], ["u_turn", "through", "right"],
                                                      ["u_turn", "left", "right"]])

    def test_the_pdf_and_the_group_page_agree_on_what_is_a_left_or_a_right_turn(self):
        for f in range(3):
            for t in range(3):
                self.assertEqual(pdf.turn_kind(3, f, t), tm.turn_type(f, t, 3))
        for f in range(4):
            for t in range(4):
                self.assertEqual(pdf.turn_kind(4, f, t), tm.turn_type(f, t, 4))


if __name__ == "__main__":
    unittest.main()
