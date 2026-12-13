import datetime as dt
import json
import os
import tempfile
import unittest
from zoneinfo import ZoneInfo

_database_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("TRAFFICLENS_DB", os.path.join(_database_dir.name, "link_store.db"))
os.environ.setdefault("OUTSCRAPER_API_KEY", "unit-test-api-key")
os.environ.setdefault("SECRET_KEY", "unit-test-session-secret-that-is-long-enough")
os.environ.setdefault("TRAFFICLENS_OUTSCRAPER_AUTO_POLL", "0")
os.environ.setdefault("TRAFFICLENS_MAINTENANCE", "0")

import app as traffic
from trafficlens.services import common as common_svc, link_store, volumes as volumes_svc

CAIRO = ZoneInfo("Africa/Cairo")


def context(start_hour=7, end_hour=8, day=16):
    """The context a weekly-weekend free-flow job stores: the day's date changes, the clock window is what counts."""
    start = dt.datetime(2026, 10, day, start_hour, tzinfo=CAIRO)
    finish = dt.datetime(2026, 10, day, end_hour, tzinfo=CAIRO)
    return {"reference_type": "weekly_weekend", "timezone": "Africa/Cairo", "weekend_date": f"2026-10-{day}",
            "weekend_day": "Friday", "departure_time": int(start.timestamp()), "finish_time": int(finish.timestamp())}


class LinkStoreTests(unittest.TestCase):
    next_lat = 30.0

    def setUp(self):
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("INSERT OR IGNORE INTO users(name,email,pw,role) VALUES('Link admin','link-admin@example.test','x','admin')")
            self.admin_id = d.execute("SELECT id FROM users WHERE email='link-admin@example.test'").fetchone()["id"]
            d.commit()
        LinkStoreTests.next_lat += 0.1  # every test works on roads of its own
        self.lat = LinkStoreTests.next_lat
        self.admin = traffic.app.test_client()
        with self.admin.session_transaction() as session:
            session.update(uid=self.admin_id, role="admin", name="Link admin")

    def make_request(self, hours=(7,), end_offset=0.002, speed=40.0, lat=None, status="Pending"):
        lat = self.lat if lat is None else lat
        coords = [[lat, 31.0], [lat + end_offset, 31.0]]
        actual = {"hourly": [{"hour": hour, "speed_kmh": speed} for hour in hours]}
        with traffic.app.app_context():
            d = traffic.db()
            rid = d.execute(
                "INSERT INTO requests(user_id,created,d1,d2,services,area,bbox,coords,status,type,hours,path,road_km,junctions,start_time,end_time) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.admin_id, "2026-10-18", "2026-10-18", "2026-10-18", json.dumps(["volumes"]), "Road",
                 "[0,0,1,1]", json.dumps(coords), status, "link", json.dumps(list(hours)), json.dumps(coords), 0.2, 0,
                 "07:00:00", "08:00:00")).lastrowid
            now = common_svc._timestamp_now()
            d.execute("INSERT INTO volumes_workflows(request_id,status,actual_result_json,created_at,updated_at) "
                      "VALUES(?,'waiting_for_inputs',?,?,?)", (rid, json.dumps(actual), now, now))
            d.commit()
        return rid

    def give_result(self, rid, speed, ctx=None):
        result = {"hourly": [], "selected_speed_kmh": speed, "context": ctx or context(), "outscraper_job_id": f"job-{rid}"}
        with traffic.app.app_context():
            traffic.db().execute("UPDATE volumes_workflows SET freeflow_speed=?, freeflow_result_json=? WHERE request_id=?",
                                 (speed, json.dumps(result), rid))
            traffic.db().commit()
            return volumes_svc._evaluate_volume_freeflow(rid)

    def workflow(self, rid):
        with traffic.app.app_context():
            return dict(traffic.db().execute("SELECT * FROM volumes_workflows WHERE request_id=?", (rid,)).fetchone())

    def stored(self, rid, key=link_store.DEFAULT_WINDOW):
        with traffic.app.app_context():
            return link_store.stored_freeflow(rid, key)

    # ------------------------------------------------------------ lanes

    def test_lanes_saved_for_one_request_reach_the_others_on_the_same_link_at_once(self):
        first, second, other_road = self.make_request(), self.make_request(), self.make_request(lat=self.lat + 0.05)
        response = self.admin.post(f"/api/requests/{first}/volumes/lanes", json={"lanes": 3})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.workflow(second)["lanes"], 3)
        self.assertIsNone(self.workflow(other_road)["lanes"])

    def test_a_request_opened_later_starts_with_the_saved_lanes(self):
        first = self.make_request()
        self.admin.post(f"/api/requests/{first}/volumes/lanes", json={"lanes": 2})
        later = self.make_request()
        self.assertIsNone(self.workflow(later)["lanes"])
        with traffic.app.app_context():
            link_store.apply_stored(later)
        self.assertEqual(self.workflow(later)["lanes"], 2)

    def test_a_longer_part_of_the_road_only_gets_a_suggestion(self):
        first = self.make_request()
        self.admin.post(f"/api/requests/{first}/volumes/lanes", json={"lanes": 4})
        longer = self.make_request(end_offset=0.004)
        with traffic.app.app_context():
            link_store.apply_stored(longer)
            self.assertIsNone(self.workflow(longer)["suggested_lanes"])  # not before the road network was asked
            traffic.db().execute("UPDATE volumes_workflows SET suggested_lanes=0 WHERE request_id=?", (longer,))
            traffic.db().commit()
            link_store.apply_stored(longer)
        workflow = self.workflow(longer)
        self.assertIsNone(workflow["lanes"])
        self.assertEqual(workflow["suggested_lanes"], 4)

    def test_lanes_are_not_overwritten_when_a_request_already_has_them(self):
        first, second = self.make_request(), self.make_request()
        with traffic.app.app_context():
            traffic.db().execute("UPDATE volumes_workflows SET lanes=5 WHERE request_id=?", (second,))
            traffic.db().commit()
        self.admin.post(f"/api/requests/{first}/volumes/lanes", json={"lanes": 3})
        self.assertEqual(self.workflow(second)["lanes"], 5)

    # ------------------------------------------------------------ free-flow speed

    def test_a_valid_free_flow_speed_is_saved_for_the_link_before_the_request_finishes(self):
        first = self.make_request(speed=40.0)
        self.assertTrue(self.give_result(first, 80.0))
        stored = self.stored(first)
        self.assertAlmostEqual(stored["freeflow_speed"], 80.0)
        self.assertEqual(stored["source_request_id"], first)

    def test_other_requests_on_the_link_get_it_at_once_whatever_their_hours(self):
        waiting_evening = self.make_request(hours=(16, 17, 18, 19), speed=50.0)
        first = self.make_request(hours=(7, 8), speed=40.0)
        self.assertTrue(self.give_result(first, 80.0))
        evening = self.workflow(waiting_evening)
        self.assertAlmostEqual(evening["freeflow_speed"], 80.0)
        self.assertEqual(evening["freeflow_accepted"], 1)
        self.assertEqual(json.loads(evening["freeflow_result_json"])["reused_from_link"], True)

    def test_a_request_opened_later_reuses_the_stored_value_without_a_new_job(self):
        first = self.make_request(speed=40.0)
        self.give_result(first, 80.0)
        later = self.make_request(hours=(16,), speed=55.0)
        page_state = self.admin.get(f"/api/requests/{later}/volumes").get_json()["workflow"]
        self.assertAlmostEqual(page_state["freeflow_speed"], 80.0)
        self.assertTrue(page_state["freeflow_accepted"])
        self.assertIn("reused", page_state["link_freeflow_hint"].lower())
        self.assertIsNone(page_state["freeflow_job_id"])

    def test_the_reused_value_is_still_checked_against_the_new_requests_own_speeds(self):
        first = self.make_request(speed=40.0)
        self.give_result(first, 80.0)
        faster = self.make_request(hours=(16,), speed=95.0)
        with traffic.app.app_context():
            link_store.apply_stored(faster)
        workflow = self.workflow(faster)
        self.assertEqual(workflow["freeflow_accepted"], 0)
        self.assertIn("Needs re-send", workflow["error"] or "")

    def test_a_value_that_is_not_valid_is_not_stored(self):
        first = self.make_request(speed=90.0)
        self.assertFalse(self.give_result(first, 80.0))
        self.assertIsNone(self.stored(first))

    def test_use_anyway_stores_the_value_but_never_replaces_a_valid_one(self):
        first = self.make_request(speed=40.0)
        self.give_result(first, 80.0)
        override = self.make_request(speed=90.0)
        with traffic.app.app_context():
            result = {"selected_speed_kmh": 85.0, "context": context(day=9), "outscraper_job_id": "job-x"}
            self.assertFalse(link_store.save_freeflow(override, result, override=True))
        self.assertAlmostEqual(self.stored(first)["freeflow_speed"], 80.0)
        other_road = self.make_request(speed=90.0, lat=self.lat + 0.05)
        with traffic.app.app_context():
            self.assertTrue(link_store.save_freeflow(
                other_road, {"selected_speed_kmh": 85.0, "context": context(), "outscraper_job_id": "job-y"}, override=True))
        self.assertEqual(self.stored(other_road)["override"], 1)

    def test_a_different_window_is_its_own_row_and_the_standard_one_stays(self):
        first = self.make_request(speed=40.0)
        self.give_result(first, 80.0)
        custom = self.make_request(speed=40.0, hours=(6,))
        with traffic.app.app_context():
            link_store.save_freeflow(custom, {"selected_speed_kmh": 70.0, "context": context(6, 7), "outscraper_job_id": "j"})
        self.assertAlmostEqual(self.stored(first)["freeflow_speed"], 80.0)
        self.assertAlmostEqual(self.stored(first, "weekly_weekend|06:00-07:00")["freeflow_speed"], 70.0)

    def test_the_weekend_date_is_not_part_of_the_key(self):
        self.assertEqual(link_store.window_key(context(day=16)), link_store.window_key(context(day=9)))
        self.assertEqual(link_store.window_key(context()), link_store.DEFAULT_WINDOW)

    def test_a_request_on_another_road_gets_nothing(self):
        first = self.make_request(speed=40.0)
        elsewhere = self.make_request(speed=40.0, lat=self.lat + 0.05)
        self.give_result(first, 80.0)
        self.assertIsNone(self.workflow(elsewhere)["freeflow_speed"])

    # ------------------------------------------------------------ one-time backfill

    def test_backfill_remembers_what_existing_requests_already_hold_and_runs_only_once(self):
        import sqlite3
        done = self.make_request(speed=40.0)
        valid_context = context()
        result = {"selected_speed_kmh": 77.0, "context": valid_context, "outscraper_job_id": "old-job"}
        overridden = self.make_request(speed=95.0, lat=self.lat + 0.05)
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("UPDATE volumes_workflows SET lanes=3, freeflow_accepted=1, freeflow_override=0, freeflow_speed=77, "
                      "freeflow_result_json=? WHERE request_id=?", (json.dumps(result), done))
            d.execute("UPDATE volumes_workflows SET lanes=2, freeflow_accepted=1, freeflow_override=1, freeflow_speed=77, "
                      "freeflow_result_json=? WHERE request_id=?", (json.dumps(result), overridden))
            d.execute("DELETE FROM link_properties")
            d.execute("DELETE FROM link_freeflow")
            d.commit()
            connection = sqlite3.connect(traffic.app.config["DATABASE"])
            link_store.backfill(connection)
            connection.commit()
            connection.close()
            self.assertEqual(link_store.lanes_for(done)["lanes"], 3)
            self.assertEqual(link_store.lanes_for(overridden)["lanes"], 2)
            self.assertAlmostEqual(link_store.stored_freeflow(done)["freeflow_speed"], 77.0)
            self.assertIsNone(link_store.stored_freeflow(overridden))  # "Use anyway" values are not backfilled
            d.execute("UPDATE link_properties SET lanes=9")
            d.commit()
            connection = sqlite3.connect(traffic.app.config["DATABASE"])
            link_store.backfill(connection)  # tables are not empty any more: nothing is touched
            connection.close()
            self.assertEqual(link_store.lanes_for(done)["lanes"], 9)

    # ------------------------------------------------------------ one job per link

    def add_job(self, rid, status, updated_at=None):
        job_id = f"link-job-{rid}"
        now = common_svc._timestamp_now()
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("INSERT INTO outscraper_jobs(id,created_at,updated_at,config_json,config_hash,approval_token_hash,execution_status) "
                      "VALUES(?,?,?,?,?,?,?)", (job_id, now, updated_at or now, "{}", "h", "t", status))
            d.execute("UPDATE volumes_workflows SET freeflow_job_id=? WHERE request_id=?", (job_id, rid))
            d.commit()

    def test_a_second_job_for_the_same_link_is_refused_while_the_first_runs(self):
        first, second = self.make_request(), self.make_request(hours=(16,))
        self.add_job(first, "running")
        with traffic.app.app_context():
            reason = link_store.freeflow_block_reason(second, context())
            hint = link_store.freeflow_hint(second)
        self.assertIn(f"REQ-{first}", reason)
        self.assertIn(f"REQ-{first}", hint)

    def test_a_job_on_another_road_or_a_stale_one_does_not_block(self):
        first, second = self.make_request(), self.make_request(hours=(16,))
        elsewhere = self.make_request(lat=self.lat + 0.05)
        self.add_job(elsewhere, "running")
        with traffic.app.app_context():
            self.assertIsNone(link_store.freeflow_block_reason(second, context()))
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=link_store.STALE_JOB_HOURS + 1)).isoformat(timespec="seconds")
        self.add_job(first, "running", updated_at=old)
        with traffic.app.app_context():
            self.assertIsNone(link_store.freeflow_block_reason(second, context()))

    def test_a_failed_job_does_not_block_the_next_request(self):
        first, second = self.make_request(), self.make_request(hours=(16,))
        self.add_job(first, "failed")
        with traffic.app.app_context():
            self.assertIsNone(link_store.freeflow_block_reason(second, context()))

    def test_a_new_job_is_refused_when_the_value_is_already_stored(self):
        first, second = self.make_request(speed=40.0), self.make_request(hours=(16,), speed=50.0)
        self.give_result(first, 80.0)
        with traffic.app.app_context():
            reason = link_store.freeflow_block_reason(second, context(), apply=False)
        self.assertIn("already stored", reason)

    # ------------------------------------------------------------ recalculate and pages

    def test_recalculate_forgets_the_stored_value_and_resets_the_request(self):
        first, second = self.make_request(speed=40.0), self.make_request(hours=(16,), speed=50.0)
        self.give_result(first, 80.0)
        with traffic.app.app_context():
            link_store.apply_stored(second)
        response = self.admin.post(f"/api/requests/{second}/volumes/freeflow/recalculate", json={})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.stored(second))
        workflow = self.workflow(second)
        self.assertIsNone(workflow["freeflow_speed"])
        self.assertEqual(workflow["freeflow_accepted"], 0)
        with traffic.app.app_context():
            link_store.apply_stored(second)
        self.assertIsNone(self.workflow(second)["freeflow_speed"])
        self.assertAlmostEqual(self.workflow(first)["freeflow_speed"], 80.0)

    def test_recalculate_is_refused_while_matlab_runs(self):
        first = self.make_request()
        with traffic.app.app_context():
            traffic.db().execute("UPDATE volumes_workflows SET status='running' WHERE request_id=?", (first,))
            traffic.db().commit()
        response = self.admin.post(f"/api/requests/{first}/volumes/freeflow/recalculate", json={})
        self.assertEqual(response.status_code, 409)

    def test_the_admin_page_shows_the_saved_lanes_and_the_stored_speed(self):
        first = self.make_request(speed=40.0)
        self.admin.post(f"/api/requests/{first}/volumes/lanes", json={"lanes": 3})
        self.give_result(first, 80.0)
        later = self.make_request(hours=(16,), speed=55.0)
        page = self.admin.get(f"/admin/requests/{later}")
        self.assertEqual(page.status_code, 200)
        html = page.data.decode()
        self.assertIn("Lane count saved for this link", html)
        self.assertIn("Free-flow speed reused from the value stored for this link", html)
        self.assertIn("80.00", html)
        self.assertIn("recalcFreeflow", html)


if __name__ == "__main__":
    unittest.main()
