"""Three-leg and RIRO studies: saving, the pages, the Excel export, and upgrading an old database."""
import io
import os
import sqlite3
import tempfile
import unittest

_database_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("TRAFFICLENS_DB", os.path.join(_database_dir.name, "tm_kinds.db"))
os.environ.setdefault("SECRET_KEY", "unit-test-session-secret-that-is-long-enough")
os.environ.setdefault("TRAFFICLENS_OUTSCRAPER_AUTO_POLL", "0")
os.environ.setdefault("TRAFFICLENS_MAINTENANCE", "0")

import app as traffic
from trafficlens.db import db
from trafficlens.services import turning_movement_forms as forms
from trafficlens.services import turning_movement_studies as studies
from trafficlens.services.turning_movement_studies import StudyError

THREE_GRID = [[3, 0, 0], [1, 1, 1], [2, 2, 0]]
THREE_PERIOD = {"label": "AM", "inflows": [949, 0, 386], "outflows": [938, 161, 0]}

KNOWN = [[20, 100, 300, 30], [25, 10, 80, 15], [250, 22, 12, 90], [70, 18, 8, 5]]
RIRO_GRID = [[1, 2, 3, 1], [2, 1, 3, 2], [3, 1, 1, 2], [3, 2, 1, 1]]
RIRO_PERIOD = {"label": "AM", "inflows": [sum(r) for r in KNOWN],
               "outflows": [sum(KNOWN[i][j] for i in range(4)) for j in range(4)], "u_turns": [60, 10, 90, 5]}


class Form(dict):
    def getlist(self, key):
        value = self.get(key, [])
        return value if isinstance(value, list) else [value]


def form_for(kind, period, grid, **extra):
    n = len(period["inflows"])
    f = Form(title="Kind test", study_date="2026-12-01", period_ids=["0"], period_label_0=period["label"], kind=kind)
    for i in range(n):
        f[f"in_0_{i}"], f[f"out_0_{i}"] = period["inflows"][i], period["outflows"][i]
        for j in range(n):
            f[f"class_{i}_{j}"] = str(grid[i][j])
    for i, v in enumerate(period.get("u_turns") or []):
        f[f"u_0_{i}"] = v
    f.update(extra)
    return f


class KindTestCase(unittest.TestCase):
    def setUp(self):
        self.context = traffic.app.app_context()
        self.context.push()
        for table in ("turning_movement_periods", "turning_movement_studies", "audit_log"):
            db().execute(f"DELETE FROM {table}")
        db().execute("DELETE FROM users WHERE email LIKE '%@kind.test'")
        for name, role in (("Admin", "admin"), ("Alice", "client")):
            db().execute("INSERT INTO users(name,email,pw,role) VALUES(?,?,?,?)", (name, f"{name.lower()}@kind.test", "x", role))
        db().commit()
        ids = {r["name"]: r["id"] for r in db().execute("SELECT id,name FROM users WHERE email LIKE '%@kind.test'")}
        self.admin, self.alice = ids["Admin"], ids["Alice"]

    def tearDown(self):
        self.context.pop()

    def browser(self, uid, role, name):
        client = traffic.app.test_client()
        with client.session_transaction() as session:
            session.update(uid=uid, role=role, name=name)
        return client


class StudyServiceTests(KindTestCase):
    def test_three_leg_study_is_saved_with_a_from_to_result(self):
        sid = studies.create_study(self.alice, "T junction", [dict(THREE_PERIOD)], turn_classes=THREE_GRID,
                                   legs=["S", "E", "W"], kind="three_leg")
        study = studies.get_study(sid)
        self.assertEqual(study["kind"], "three_leg")
        self.assertEqual(study["legs"], ["S", "E", "W"])
        self.assertEqual(study["turn_classes"], THREE_GRID)
        result = study["periods"][0]["result"]
        self.assertEqual(result["rounded"], [[865, 0, 0], [0, 0, 0], [174, 178, 0]])
        self.assertNotIn("movements", result)            # there are no turn types for three legs

    def test_riro_study_keeps_u_turns_and_the_spread(self):
        sid = studies.create_study(self.alice, "Driveway", [dict(RIRO_PERIOD)], turn_classes=RIRO_GRID, kind="riro")
        period = studies.get_study(sid)["periods"][0]
        self.assertEqual(period["u_turns"], [60, 10, 90, 5])
        self.assertEqual(period["result"]["method"], "riro")
        self.assertEqual(len(period["result"]["cell_std"]), 4)
        self.assertEqual(len(period["result"]["movements"]), 4)    # four legs still have turn types for the drawing

    def test_four_leg_studies_are_unchanged_and_default(self):
        sid = studies.create_study(self.alice, "Plain", [{"label": "AM", "inflows": [10, 20, 30, 40], "outflows": [25, 25, 25, 25]}])
        study = studies.get_study(sid)
        self.assertEqual(study["kind"], "four_leg")
        self.assertIsNone(study["periods"][0]["u_turns"])

    def test_bad_input_is_a_message_not_a_crash(self):
        bad = (dict(kind="three_leg", turn_classes=[[1, 1], [1, 1]], periods=[dict(THREE_PERIOD)]),
               dict(kind="three_leg", turn_classes=THREE_GRID, periods=[dict(THREE_PERIOD, inflows=[1, 2, 3, 4])]),
               dict(kind="riro", turn_classes=RIRO_GRID, periods=[{k: v for k, v in RIRO_PERIOD.items() if k != "u_turns"}]),
               dict(kind="riro", turn_classes=RIRO_GRID, periods=[dict(RIRO_PERIOD, u_turns=[500, 10, 90, 5])]),
               dict(kind="triangle", turn_classes=THREE_GRID, periods=[dict(THREE_PERIOD)]))
        for args in bad:
            with self.subTest(kind=args["kind"]), self.assertRaises(StudyError):
                studies.create_study(self.alice, "Bad", **args)
        self.assertEqual(db().execute("SELECT COUNT(*) FROM turning_movement_studies").fetchone()[0], 0)

    def test_editing_recomputes_with_the_same_kind(self):
        sid = studies.create_study(self.alice, "Driveway", [dict(RIRO_PERIOD)], turn_classes=RIRO_GRID, kind="riro")
        studies.update_study(sid, self.alice, False, periods=[dict(RIRO_PERIOD, label="PM")])
        study = studies.get_study(sid)
        self.assertEqual(study["kind"], "riro")
        self.assertEqual(study["periods"][0]["label"], "PM")
        self.assertEqual(study["periods"][0]["u_turns"], [60, 10, 90, 5])

    def test_clients_see_results_only_after_approval(self):
        sid = studies.create_study(self.alice, "Driveway", [dict(RIRO_PERIOD)], turn_classes=RIRO_GRID, kind="riro")
        self.assertIsNone(studies.client_view(studies.get_study(sid))["periods"][0]["result"])
        studies.approve_study(sid, self.admin)
        released = studies.client_view(studies.get_study(sid))
        self.assertEqual(released["kind"], "riro")
        self.assertIn("cell_std", released["periods"][0]["result"])
        self.assertNotIn("warnings", released["periods"][0]["result"])

    def test_list_shows_the_kind(self):
        studies.create_study(self.alice, "T", [dict(THREE_PERIOD)], turn_classes=THREE_GRID, kind="three_leg")
        self.assertEqual(studies.list_studies(self.alice)[0]["kind"], "three_leg")


class FormParsingTests(unittest.TestCase):
    def test_three_leg_form(self):
        r = forms.parse_study_form(form_for("three_leg", THREE_PERIOD, THREE_GRID), kind="three_leg")
        self.assertEqual(r["legs"], ["Leg 1", "Leg 2", "Leg 3"])
        self.assertEqual(r["turn_classes"], THREE_GRID)
        self.assertEqual(r["periods"][0]["inflows"], [949, 0, 386])

    def test_riro_form_reads_the_u_turn_totals(self):
        r = forms.parse_study_form(form_for("riro", RIRO_PERIOD, RIRO_GRID), kind="riro")
        self.assertEqual(r["periods"][0]["u_turns"], [60, 10, 90, 5])

    def test_bad_forms(self):
        for kind, period, grid, change in (("three_leg", THREE_PERIOD, THREE_GRID, dict(class_1_1="4")),
                                           ("three_leg", THREE_PERIOD, THREE_GRID, dict(in_0_2="")),
                                           ("riro", RIRO_PERIOD, RIRO_GRID, dict(u_0_3="")),
                                           ("riro", RIRO_PERIOD, RIRO_GRID, dict(u_0_0="abc"))):
            with self.subTest(change=change), self.assertRaises(StudyError):
                forms.parse_study_form(form_for(kind, period, grid, **change), kind=kind)


class PageTests(KindTestCase):
    def test_every_kind_can_be_created_viewed_reported_and_exported(self):
        alice = self.browser(self.alice, "client", "Alice")
        admin = self.browser(self.admin, "admin", "Admin")
        for kind, period, grid in (("three_leg", THREE_PERIOD, THREE_GRID), ("riro", RIRO_PERIOD, RIRO_GRID)):
            with self.subTest(kind=kind):
                page = alice.get(f"/turning-movement/new?kind={kind}")
                self.assertEqual(page.status_code, 200)
                self.assertIn(f'name="kind" value="{kind}"', page.get_data(as_text=True))
                response = alice.post(f"/turning-movement/new?kind={kind}", data=form_for(kind, period, grid))
                self.assertEqual(response.status_code, 302, response.get_data(as_text=True)[:300])
                sid = int(response.headers["Location"].rstrip("/").rsplit("/", 1)[1])
                self.assertEqual(db().execute("SELECT kind FROM turning_movement_studies WHERE id=?", (sid,)).fetchone()[0], kind)
                self.assertEqual(alice.get(f"/turning-movement/{sid}").status_code, 200)
                self.assertEqual(alice.get(f"/turning-movement/{sid}/edit").status_code, 200)
                self.assertEqual(alice.get(f"/turning-movement/{sid}/report", follow_redirects=False).status_code, 302)  # not approved yet
                self.assertEqual(admin.post(f"/turning-movement/{sid}/approve", data={"acknowledge": "1"}).status_code, 302)
                body = alice.get(f"/turning-movement/{sid}").get_data(as_text=True)
                self.assertIn("Turning movements, in vehicles", body)
                self.assertEqual(alice.get(f"/turning-movement/{sid}/report").status_code, 200)
                sheet = alice.get(f"/turning-movement/{sid}/export.xlsx")
                self.assertEqual(sheet.status_code, 200)
                from openpyxl import load_workbook
                workbook = load_workbook(io.BytesIO(sheet.data))
                self.assertIn("AM", workbook.sheetnames)
                if kind == "riro":
                    self.assertIn("standard deviation", body.lower())
                else:
                    self.assertIn("from leg to leg", body)
                    self.assertEqual(workbook["AM"]["B8"].value, "=SUM(B5:B7)")    # totals sit under three legs

    def test_failed_post_shows_the_form_again_with_what_was_typed(self):
        alice = self.browser(self.alice, "client", "Alice")
        bad = form_for("riro", RIRO_PERIOD, RIRO_GRID, u_0_0="500")
        response = alice.post("/turning-movement/new?kind=riro", data=bad)
        self.assertEqual(response.status_code, 400)
        text = response.get_data(as_text=True)
        self.assertIn("No estimate fits", text)
        self.assertIn('value="500"', text)

    def test_unknown_kind_is_a_404_and_the_list_offers_all_three(self):
        alice = self.browser(self.alice, "client", "Alice")
        self.assertEqual(alice.get("/turning-movement/new?kind=triangle").status_code, 404)
        listing = alice.get("/turning-movement/").get_data(as_text=True)
        for text in ("New 4-leg study", "New 3-leg study", "New RIRO study"):
            self.assertIn(text, listing)

    def test_four_leg_form_still_has_its_drawing_and_presets(self):
        page = self.browser(self.alice, "client", "Alice").get("/turning-movement/new").get_data(as_text=True)
        self.assertIn('id="tmStage"', page)
        self.assertIn('name="preset"', page)
        three = self.browser(self.alice, "client", "Alice").get("/turning-movement/new?kind=three_leg").get_data(as_text=True)
        self.assertIn('id="tmStage"', three)             # three legs get their own T-shaped drawing
        self.assertNotIn('name="preset"', three)


class UpgradeTests(unittest.TestCase):
    def test_an_old_database_gains_the_new_columns_and_keeps_its_studies(self):
        path = os.path.join(_database_dir.name, "old.db")
        conn = sqlite3.connect(path)
        conn.executescript("""
        CREATE TABLE turning_movement_studies(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, title TEXT NOT NULL,
          study_date TEXT, mode TEXT NOT NULL DEFAULT 'manual', legs_json TEXT NOT NULL, classes_json TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'Pending', reply TEXT, reply_at TEXT, created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL, reviewed_by INTEGER, reviewed_at TEXT, sent_at TEXT);
        CREATE TABLE turning_movement_periods(id INTEGER PRIMARY KEY, study_id INTEGER NOT NULL, label TEXT NOT NULL,
          sort_order INTEGER NOT NULL DEFAULT 0, inflows_json TEXT NOT NULL, outflows_json TEXT NOT NULL,
          source_json TEXT, result_json TEXT);
        INSERT INTO turning_movement_studies(user_id,title,legs_json,classes_json,created_at,updated_at)
          VALUES(1,'Old','[]','[]','t','t');""")
        conn.commit()
        conn.close()
        original = traffic.app.config["DATABASE"]
        traffic.app.config["DATABASE"] = path
        try:
            traffic.init()                       # the real start-up upgrade
        finally:
            traffic.app.config["DATABASE"] = original
        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute("SELECT title, kind FROM turning_movement_studies").fetchone(), ("Old", "four_leg"))
        self.assertIn("u_turns_json", [row[1] for row in conn.execute("PRAGMA table_info(turning_movement_periods)")])
        conn.close()


if __name__ == "__main__":
    unittest.main()
