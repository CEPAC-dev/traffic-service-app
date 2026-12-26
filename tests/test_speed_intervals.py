"""Speed (and Travel) results split by the client's Data Interval, from the Scraper response to the client's Excel file.

The Scraper (Outscraper) answers A -> C. The results are worked out at A -> B only: the time at the saved A -> B road
distance is interpolated from every record's road_distance_timing profile, the records are grouped into the intervals of
the study period, and each interval's speed is A -> B distance / the interval's average travel time."""
import dataclasses
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

_database_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("TRAFFICLENS_DB", os.path.join(_database_dir.name, "speed_intervals.db"))
os.environ.setdefault("OUTSCRAPER_API_KEY", "unit-test-api-key")
os.environ.setdefault("SECRET_KEY", "unit-test-session-secret-that-is-long-enough")
os.environ.setdefault("TRAFFICLENS_OUTSCRAPER_AUTO_POLL", "0")
os.environ.setdefault("TRAFFICLENS_MAINTENANCE", "0")

import app as traffic
from trafficlens.config import DATA_INTERVALS, DEFAULT_DATA_INTERVAL
from trafficlens.services import directions as directions_svc
from trafficlens.services import network_links as network_links_svc

CAIRO = ZoneInfo("Africa/Cairo")
LINK = {"coords": [[30.138239, 31.395698], [30.137423, 31.393946]],
        "path": [[30.138239, 31.395698], [30.137423, 31.393946]], "road_km": 0.19, "junctions": 0,
        "no_junctions": True, "point_c": [30.129997, 31.383281], "point_c_distance_km": 1.7}
AB_METERS = 190.0            # the saved A -> B road distance; the A -> C profile below runs on to 1,900 m
START = int(dt.datetime(2026, 10, 24, 7, 0, tzinfo=CAIRO).timestamp())


def speed_kmh(seconds):
    return AB_METERS / seconds * 3.6


def record(timestamp, seconds_at_b):
    """One Scraper record: the profile of A -> C, which reaches B (190 m) after `seconds_at_b` and C (1,900 m) later."""
    return {"timestamp": timestamp, "road_distance_timing(meters:seconds)": {
        "0": 0, "190": seconds_at_b, "1900": seconds_at_b * 10}}


class SpeedIntervalTestCase(unittest.TestCase):
    def setUp(self):
        with traffic.app.app_context():
            d = traffic.db()
            for name, email, role in (("Speed admin", "spd-admin@example.test", "admin"), ("Speed client", "spd-client@example.test", "client")):
                d.execute("INSERT OR IGNORE INTO users(name,email,pw,role) VALUES(?,?,'x',?)", (name, email, role))
            ids = {r["email"]: r["id"] for r in d.execute("SELECT id,email FROM users WHERE email LIKE 'spd-%'")}
            d.execute("UPDATE periods SET is_active=1")
            d.commit()
        self.admin = self.login(ids["spd-admin@example.test"], "admin", "Speed admin")
        self.client = self.login(ids["spd-client@example.test"], "client", "Speed client")
        self.jobs = 0

    def login(self, uid, role, name):
        client = traffic.app.test_client()
        with client.session_transaction() as session:
            session.update(uid=uid, role=role, name=name)
        return client

    def order(self, interval=15, services=("speed",), start="07:00:00", end="08:00:00"):
        body = {"mode": "multi_period", "services": list(services), "date": "2026-10-24", "links": [LINK],
                "periods": [{"label": "AM", "start_time": start, "end_time": end}]}
        if interval is not None:
            body["data_interval"] = interval
        with mock.patch.object(network_links_svc, "apply_network", return_value=None):
            response = self.client.post("/api/request-groups", json=body)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["request_ids"][0]

    def scraper_response(self, rid, records, interval, minutes_long=60):
        """Stores a finished Scraper job for the request and lets the app extract its result, as the poller does."""
        self.jobs += 1
        job_id = f"speed-job-{rid}-{self.jobs}"
        config = {"departure_time": START, "finish_time": START + minutes_long * 60, "interval": interval,
                  "trafficlens_request": {"point_a": "30.138239, 31.395698", "point_b": "30.137423, 31.393946",
                                          "point_c": "30.129997, 31.383281", "timezone": "Africa/Cairo",
                                          "road_ab_meters": AB_METERS}}
        now = "2026-10-24 06:00:00"
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("INSERT INTO outscraper_jobs(id,created_at,updated_at,config_json,config_hash,approval_token_hash) VALUES(?,?,?,?,?,?)",
                      (job_id, now, now, json.dumps(config), f"hash-{job_id}", "token"))
            d.execute("INSERT INTO outscraper_job_routes(job_id,route_index,origin,destination,execution_status,raw_response_json) "
                      "VALUES(?,1,'A','C','completed',?)", (job_id, json.dumps({"status": "Success", "data": [records]})))
            d.execute("INSERT INTO request_directions_workflows(job_id,request_id,status,interval_seconds,created_at,updated_at) "
                      "VALUES(?,?,'running',?,?,?)", (job_id, rid, interval * 60, now, now))
            d.commit()
            directions_svc._extract_request_directions_result(job_id)
        return job_id

    def result_of(self, job_id):
        with traffic.app.app_context():
            row = traffic.db().execute("SELECT status,result_json FROM request_directions_workflows WHERE job_id=?", (job_id,)).fetchone()
        return row["status"], json.loads(row["result_json"])

    def confirm(self, rid, job_id):
        return self.admin.post(f"/api/requests/{rid}/directions/confirm", json={"job_id": job_id})

    def data_of(self, rid):
        with traffic.app.app_context():
            return json.loads(traffic.db().execute("SELECT data FROM requests WHERE id=?", (rid,)).fetchone()["data"] or "{}")

    def split_run(self, interval, seconds, services=("speed",)):
        """A one-hour study with one record every `interval` minutes (the Scraper's own spacing), confirmed."""
        rid = self.order(interval=interval, services=services)
        records = [record(START + i * interval * 60, value) for i, value in enumerate(seconds)]
        job_id = self.scraper_response(rid, records, interval)
        self.assertEqual(self.confirm(rid, job_id).status_code, 200)
        return rid, job_id


class DataIntervalTests(SpeedIntervalTestCase):
    def test_1_every_15_minutes_gives_four_independent_results(self):
        rid, job_id = self.split_run(15, [10, 12, 19, 9.5])
        _, result = self.result_of(job_id)
        self.assertEqual([s["label"] for s in result["intervals"]],
                         ["07:00\u201307:15", "07:15\u201307:30", "07:30\u201307:45", "07:45\u201308:00"])
        rows = self.data_of(rid)["speed"]["interval_rows"]
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["minute"] for r in rows], [420, 435, 450, 465])
        self.assertEqual(self.data_of(rid)["speed"]["interval_minutes"], 15)

    def test_2_every_30_minutes_gives_two_results(self):
        rid, _ = self.split_run(30, [10, 12])
        rows = self.data_of(rid)["speed"]["interval_rows"]
        self.assertEqual([r["label"] for r in rows], ["07:00\u201307:30", "07:30\u201308:00"])

    def test_3_every_60_minutes_gives_one_result(self):
        rid, job_id = self.split_run(60, [10])
        speed = self.data_of(rid)["speed"]
        self.assertEqual(len(speed["rows"]), 1)
        self.assertEqual(speed["rows"][0]["hour"], 7)
        self.assertNotIn("interval_rows", speed)                       # the hour is the interval
        self.assertEqual(self.result_of(job_id)[1]["intervals"], [])

    def test_every_allowed_interval_is_supported(self):
        for interval in DATA_INTERVALS:
            if interval >= 60:
                continue
            rid = self.order(interval=interval)
            count = 60 // interval
            job_id = self.scraper_response(rid, [record(START + i * interval * 60, 10 + i) for i in range(count)], interval)
            self.assertEqual(len(self.result_of(job_id)[1]["intervals"]), count, interval)

    def test_the_chosen_interval_is_saved_with_the_request_and_old_requests_get_the_default(self):
        rid = self.order(interval=30)
        rid_default = self.order(interval=None)
        with traffic.app.app_context():
            d = traffic.db()
            self.assertEqual(d.execute("SELECT data_interval FROM requests WHERE id=?", (rid,)).fetchone()[0], 30)
            self.assertEqual(d.execute("SELECT data_interval FROM requests WHERE id=?", (rid_default,)).fetchone()[0], DEFAULT_DATA_INTERVAL)
            d.execute("UPDATE requests SET data_interval=NULL WHERE id=?", (rid_default,))     # a request from before the option existed
            d.commit()
            row = d.execute("SELECT * FROM requests WHERE id=?", (rid_default,)).fetchone()
        self.assertEqual(directions_svc._interval_minutes(row["data_interval"] or DEFAULT_DATA_INTERVAL), DEFAULT_DATA_INTERVAL)


class InterpolationTests(SpeedIntervalTestCase):
    def test_4_the_time_at_b_is_interpolated_from_the_a_to_c_profile(self):
        profile = {"0": 0, "100": 5, "300": 25, "1900": 400}           # no point at exactly 190 m
        self.assertAlmostEqual(directions_svc._interpolate_route_seconds(profile, 190.0), 14.0)   # 5 + 90/200 * 20
        self.assertEqual(directions_svc._interpolate_route_seconds(profile, 100.0), 5.0)
        with self.assertRaises(ValueError):
            directions_svc._interpolate_route_seconds({"0": 0, "100": 5}, 190.0)        # a profile that stops before B

        rid = self.order(interval=60)
        records = [{"timestamp": START, "road_distance_timing(meters:seconds)": profile}]
        job_id = self.scraper_response(rid, records, 60)
        _, result = self.result_of(job_id)
        self.assertAlmostEqual(result["hourly"][0]["time_seconds"], 14.0)
        self.assertEqual(self.confirm(rid, job_id).status_code, 200)

    def test_5_speed_uses_the_a_to_b_distance_not_a_to_c(self):
        rid = self.order(interval=60)
        job_id = self.scraper_response(rid, [{"timestamp": START, "road_distance_timing(meters:seconds)": {"0": 0, "100": 5, "300": 25, "1900": 400}}], 60)
        _, result = self.result_of(job_id)
        item = result["hourly"][0]
        self.assertEqual(item["distance_m"], AB_METERS)
        self.assertAlmostEqual(item["speed_kmh"], speed_kmh(14.0))               # 48.86 km/h
        self.assertLess(item["speed_kmh"], 100)                                   # A -> C would have given 488 km/h
        self.assertAlmostEqual(item["travel_minutes"], 14 / 60)

    def test_the_saved_a_to_b_distance_must_match_the_request(self):
        rid = self.order(interval=60)
        job_id = f"speed-bad-{rid}"
        config = {"departure_time": START, "finish_time": START + 3600, "interval": 60,
                  "trafficlens_request": {"point_a": "30.138239, 31.395698", "point_b": "30.137423, 31.393946",
                                          "point_c": "30.129997, 31.383281", "timezone": "Africa/Cairo", "road_ab_meters": 1900.0}}
        now = "2026-10-24 06:00:00"
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("INSERT INTO outscraper_jobs(id,created_at,updated_at,config_json,config_hash,approval_token_hash) VALUES(?,?,?,?,?,?)",
                      (job_id, now, now, json.dumps(config), "h-bad", "t"))
            d.execute("INSERT INTO outscraper_job_routes(job_id,route_index,origin,destination,execution_status,raw_response_json) "
                      "VALUES(?,1,'A','C','completed',?)", (job_id, json.dumps({"status": "Success", "data": [[record(START, 10)]]})))
            d.execute("INSERT INTO request_directions_workflows(job_id,request_id,status,interval_seconds,created_at,updated_at) "
                      "VALUES(?,?,'running',3600,?,?)", (job_id, rid, now, now))
            d.commit()
            with self.assertRaises(ValueError):                                # the A -> C distance was passed as A -> B
                directions_svc._extract_request_directions_result(job_id)
        with traffic.app.app_context():
            row = traffic.db().execute("SELECT status FROM request_directions_workflows WHERE job_id=?", (job_id,)).fetchone()
        self.assertNotEqual(row["status"], "ready")                               # never offered to the admin for approval


class IntervalContentTests(SpeedIntervalTestCase):
    SECONDS = [10, 12, 19, 9.5]

    def test_6_every_interval_has_its_own_data_not_the_hour_average(self):
        rid, job_id = self.split_run(15, self.SECONDS)
        rows = self.data_of(rid)["speed"]["interval_rows"]
        expected = [round(speed_kmh(s), 2) for s in self.SECONDS]
        self.assertEqual([r["value"] for r in rows], expected)
        self.assertEqual(len(set(expected)), 4)                                   # four different speeds
        hour = self.data_of(rid)["speed"]["rows"][0]["value"]
        self.assertAlmostEqual(hour, speed_kmh(sum(self.SECONDS) / 4))            # the hour is the average of its times
        self.assertNotIn(round(hour, 2), expected)
        travel = self.result_of(job_id)[1]["intervals"]
        self.assertEqual([round(s["time_seconds"], 2) for s in travel], self.SECONDS)

    def test_several_readings_inside_one_interval_are_averaged_for_that_interval_only(self):
        rid = self.order(interval=15)
        records = [record(START, 10), record(START + 300, 20), record(START + 900, 12), record(START + 1800, 19), record(START + 2700, 9.5)]
        job_id = self.scraper_response(rid, records, 15)
        slots = self.result_of(job_id)[1]["intervals"]
        self.assertEqual([round(s["time_seconds"], 2) for s in slots], [15.0, 12.0, 19.0, 9.5])

    def test_travel_gets_the_same_split(self):
        rid, _ = self.split_run(15, self.SECONDS, services=("travel",))
        rows = self.data_of(rid)["travel"]["interval_rows"]
        self.assertEqual([r["value"] for r in rows], [round(s / 60, 2) for s in self.SECONDS])

    def test_8_an_interval_without_data_is_missing_and_nothing_is_invented(self):
        rid = self.order(interval=15)
        records = [record(START, 10), record(START + 1800, 19)]                    # nothing for 07:15 and 07:45
        job_id = self.scraper_response(rid, records, 15)
        status, result = self.result_of(job_id)
        self.assertEqual(status, "ready")
        self.assertEqual(result["missing_intervals"], ["07:15\u201307:30", "07:45\u201308:00"])
        self.assertEqual(self.confirm(rid, job_id).status_code, 200)
        rows = self.data_of(rid)["speed"]["interval_rows"]
        self.assertEqual([r["missing"] for r in rows], [False, True, False, True])
        self.assertEqual([r["value"] for r in rows], [round(speed_kmh(10), 2), None, round(speed_kmh(19), 2), None])
        shown = self.client.get(f"/results/{rid}")
        self.assertEqual(shown.status_code, 200)
        book = load_workbook(io.BytesIO(self.client.get(f"/results/{rid}/export.xlsx").data))
        cells = [row for row in book["Service Details"].iter_rows(min_row=2, values_only=True) if row[0] == "Speed"]
        self.assertEqual([row[2] for row in cells], [round(speed_kmh(10), 2), "Missing data", round(speed_kmh(19), 2), "Missing data"])


class SameValuesEverywhereTests(SpeedIntervalTestCase):
    SECONDS = [10, 12, 19, 9.5]

    def test_7_admin_client_and_excel_show_the_same_values(self):
        rid, _ = self.split_run(15, self.SECONDS)
        expected = [(label, round(speed_kmh(s), 2)) for label, s in zip(
            ["07:00\u201307:15", "07:15\u201307:30", "07:30\u201307:45", "07:45\u201308:00"], self.SECONDS)]
        saved = [(r["label"], r["value"]) for r in self.data_of(rid)["speed"]["interval_rows"]]
        self.assertEqual(saved, expected)

        admin_page = self.admin.get(f"/admin/requests/{rid}").get_data(as_text=True)        # Service data of the admin
        self.assertIn("intervalTable", admin_page)
        for label, value in expected:
            self.assertIn(json.dumps(label), admin_page)                                      # REQ.data carries every interval
            self.assertIn(str(value), admin_page)

        client_page = self.client.get(f"/results/{rid}").get_data(as_text=True)               # Client result page data
        for label, value in expected:
            self.assertIn(json.dumps(label), client_page)
            self.assertIn(str(value), client_page)
        self.assertIn("interval_rows", client_page)

        book = load_workbook(io.BytesIO(self.client.get(f"/results/{rid}/export.xlsx").data))   # Excel
        details = [row for row in book["Service Details"].iter_rows(values_only=True)]
        self.assertEqual(details[0][1], "Hour / interval")
        self.assertEqual([(row[1], row[2]) for row in details[1:] if row[0] == "Speed"], expected)
        hourly = [row for row in book["Hourly Summary"].iter_rows(min_row=2, values_only=True)]
        self.assertEqual([row[1] for row in hourly], ["07:00-08:00"])


class ConfirmTests(SpeedIntervalTestCase):
    def test_9_confirm_saves_once_without_duplicates_or_loss(self):
        rid = self.order(interval=15, services=("speed", "travel"))
        other = self.order(interval=15, services=("speed",))
        keep = {"freeflow_time": {"rows": [{"value": 3.5}], "note": "keep me"}}
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("UPDATE requests SET data=? WHERE id=?", (json.dumps(keep), rid))
            d.commit()
            before_other = d.execute("SELECT data,status FROM requests WHERE id=?", (other,)).fetchone()
            before_other = (before_other["data"], before_other["status"])
        records = [record(START + i * 900, s) for i, s in enumerate([10, 12, 19, 9.5])]
        job_id = self.scraper_response(rid, records, 15)

        self.assertNotIn("speed", self.data_of(rid))                             # nothing is released before the confirmation
        first = self.confirm(rid, job_id)
        self.assertEqual(first.status_code, 200, first.get_json())
        saved = self.data_of(rid)
        again = self.confirm(rid, job_id)
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.data_of(rid), saved)                              # the second click changed nothing
        self.assertEqual(len(saved["speed"]["interval_rows"]), 4)
        self.assertEqual(len(saved["travel"]["interval_rows"]), 4)
        self.assertEqual(saved["freeflow_time"], keep["freeflow_time"])         # another service is not replaced
        with traffic.app.app_context():
            d = traffic.db()
            after_other = d.execute("SELECT data,status FROM requests WHERE id=?", (other,)).fetchone()
            self.assertEqual((after_other["data"], after_other["status"]), before_other)       # another request is untouched
            notes = d.execute("SELECT COUNT(*) FROM notifications WHERE request_id=? AND kind='directions_result'", (rid,)).fetchone()[0]
        self.assertEqual(notes, 1)                                               # the client is told once

    def test_an_unconfirmed_result_is_never_shown_to_the_client(self):
        rid = self.order(interval=15)
        self.scraper_response(rid, [record(START + i * 900, 10) for i in range(4)], 15)
        data = self.data_of(rid)
        self.assertNotIn("speed", data)
        page = self.client.get(f"/results/{rid}")
        if page.status_code == 200:
            self.assertNotIn("interval_rows", page.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
