"""Results split by the interval the client chose (5, 15 or 30 minutes): Directions, the MATLAB runner,
Traffic volumes, the approved rows and the turning-movement totals."""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook

_database_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("TRAFFICLENS_DB", os.path.join(_database_dir.name, "interval_split.db"))
os.environ.setdefault("OUTSCRAPER_API_KEY", "unit-test-api-key")
os.environ.setdefault("SECRET_KEY", "unit-test-session-secret-that-is-long-enough")
os.environ.setdefault("TRAFFICLENS_OUTSCRAPER_AUTO_POLL", "0")
os.environ.setdefault("TRAFFICLENS_MAINTENANCE", "0")

import app as traffic
import volumes_runner as runner
from trafficlens.services import directions as directions_svc
from trafficlens.services import group_turning_movement as gtm
from trafficlens.services import network_links as network_links_svc
from trafficlens.services import volumes as volumes_svc

KUWAIT = ZoneInfo("Asia/Kuwait")


def ts(hour, minute):
    return int(dt.datetime(2026, 10, 24, hour, minute, tzinfo=KUWAIT).timestamp())


# ------------------------------------------------------------------ Directions
class DirectionsIntervalTests(unittest.TestCase):
    def slots(self, samples, start=(7, 15), end=(8, 15), minutes=15):
        return directions_svc._interval_results(samples, ts(*start), ts(*end), minutes, KUWAIT, 1000.0)

    def test_only_spacings_the_client_can_choose_split_the_study(self):
        self.assertEqual([directions_svc._interval_minutes(v) for v in (5, 15, "30", 60, 7, None, "x")],
                         [5, 15, 30, 60, 60, 60, 60])

    def test_every_interval_gets_its_own_speed_and_time(self):
        samples = [(ts(7, 15), 100.0), (ts(7, 30), 80.0), (ts(7, 45), 50.0), (ts(8, 0), 125.0)]
        slots = self.slots(samples)
        self.assertEqual([s["label"] for s in slots], ["07:15\u201307:30", "07:30\u201307:45", "07:45\u201308:00", "08:00\u201308:15"])
        self.assertEqual([s["minute"] for s in slots], [435, 450, 465, 480])
        self.assertEqual([s["hour"] for s in slots], [7, 7, 7, 8])
        self.assertEqual([s["time_seconds"] for s in slots], [100.0, 80.0, 50.0, 125.0])
        self.assertAlmostEqual(slots[2]["speed_kmh"], 1000 / 50 * 3.6)
        self.assertAlmostEqual(slots[0]["travel_minutes"], 100 / 60)
        self.assertTrue(all(s["minutes"] == 15 and not s["missing"] for s in slots))

    def test_several_points_in_one_interval_are_averaged_and_the_end_point_is_not_an_interval(self):
        samples = [(ts(7, 15), 100.0), (ts(7, 20), 120.0), (ts(7, 30), 80.0), (ts(8, 15), 999.0)]
        slots = self.slots(samples)
        self.assertEqual(len(slots), 4)
        self.assertEqual(slots[0]["time_seconds"], 110.0)

    def test_an_interval_without_data_is_missing_and_nothing_is_borrowed_for_it(self):
        slots = self.slots([(ts(7, 15), 100.0), (ts(7, 45), 50.0)])
        self.assertEqual([s["missing"] for s in slots], [False, True, False, True])
        for gap in (slots[1], slots[3]):
            self.assertIsNone(gap["speed_kmh"])
            self.assertIsNone(gap["time_seconds"])
            self.assertIsNone(gap["travel_minutes"])
        self.assertEqual(slots[0]["time_seconds"], 100.0)           # its neighbours are untouched
        self.assertEqual(slots[2]["time_seconds"], 50.0)

    def test_a_whole_hour_spacing_adds_nothing_and_the_last_interval_can_be_shorter(self):
        self.assertEqual(self.slots([], minutes=60), [])
        slots = self.slots([(ts(7, 0), 100.0), (ts(7, 30), 100.0)], start=(7, 0), end=(7, 40), minutes=30)
        self.assertEqual([s["minutes"] for s in slots], [30, 10])

    def test_travel_and_speed_rows_carry_the_intervals(self):
        result = {"interval_minutes": 15, "intervals": self.slots([(ts(7, 15), 100.0)], start=(7, 15), end=(7, 45)),
                  "hourly": []}
        speed = directions_svc.interval_payload(result, "speed_kmh")
        self.assertEqual(speed["interval_minutes"], 15)
        self.assertEqual([r["label"] for r in speed["interval_rows"]], ["07:15\u201307:30", "07:30\u201307:45"])
        self.assertEqual([r["missing"] for r in speed["interval_rows"]], [False, True])
        self.assertEqual(speed["interval_rows"][0]["value"], 36.0)
        self.assertIsNone(speed["interval_rows"][1]["value"])
        self.assertEqual(directions_svc.interval_payload({"intervals": []}, "speed_kmh"), {})
        self.assertEqual(directions_svc.interval_payload({}, "speed_kmh"), {})


# ------------------------------------------------------------------ MATLAB runner
class RunnerIntervalTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.template, self.models, self.app_dir = root / "Inquiries.xlsx", root / "Models.mat", root / "app"
        self.app_dir.mkdir()
        self.models.write_bytes(b"x")
        book = Workbook()
        book.active.title = "Inqueries"
        book.active.append(["R", "Lanes", "FFS", "Actual Speed"])
        book.save(self.template)
        self.patches = [mock.patch.object(runner, "APP_DIR", self.app_dir), mock.patch.object(runner, "INPUT_TEMPLATE", self.template),
                        mock.patch.object(runner, "MODELS_FILE", self.models)]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp_dir.cleanup()

    @staticmethod
    def slot_rows():
        return [{"minute": 435, "lanes": 2, "freeflow_speed": 60, "actual_speed": 40.0},
                {"minute": 450, "lanes": 2, "freeflow_speed": 60, "actual_speed": 35.5},
                {"minute": 480, "lanes": 2, "freeflow_speed": 60, "actual_speed": 30.0}]

    def test_interval_rows_are_recognised_and_validated(self):
        self.assertTrue(runner.is_slot_rows(self.slot_rows()))
        self.assertFalse(runner.is_slot_rows([{"hour": 7, "lanes": 1, "freeflow_speed": 1, "actual_speed": 1}]))
        normalized, keys = runner._normalize_rows(7, self.slot_rows())
        self.assertEqual(keys, [435, 450, 480])
        self.assertEqual(normalized[0], (7, 2, 60, 40.0))
        for bad in ([dict(self.slot_rows()[0], minute=1440)], [dict(self.slot_rows()[0], minute=-1)],
                    self.slot_rows() + [dict(self.slot_rows()[0])],
                    [self.slot_rows()[0], {"hour": 7, "lanes": 2, "freeflow_speed": 60, "actual_speed": 40.0}]):
            with self.assertRaises(ValueError):
                runner._normalize_rows(7, bad)

    def test_the_hour_column_carries_the_interval_start_and_results_come_back_per_interval(self):
        prepared = runner.prepare_volume_run(7, self.slot_rows(), 5)
        self.assertTrue(prepared["slot_mode"])
        self.assertEqual(prepared["hours"], [435, 450, 480])
        book = load_workbook(prepared["input_workbook"], read_only=True, data_only=True)
        rows = list(book["Inqueries"].iter_rows(values_only=True))
        book.close()
        self.assertEqual(rows[0], ("R", "Lanes", "FFS", "Actual Speed", "Hour"))
        self.assertEqual([r[4] for r in rows[1:]], [435, 450, 480])

        def fake_matlab(command, **kwargs):
            out = Workbook()
            sheet = out.active
            sheet.title = "Volumes"
            sheet.append(["R", "Lanes", "FFS", "Actual Speed", "Hour", "Estimated Volume", "RMSE Tolerance"])
            for (r, lanes, ffs, speed), minute, volume in zip(runner._normalize_rows(7, self.slot_rows())[0], (435, 450, 480), (800, 900, 1000)):
                sheet.append([r, lanes, ffs, speed, minute, volume, volume / 10])
            out.save(prepared["result_workbook"])
            out.close()
            process = mock.Mock(returncode=0)
            process.communicate.return_value = ("", "")
            process.poll.return_value = 0
            return process

        with mock.patch.object(runner, "_matlab_executable", return_value="matlab"), \
                mock.patch.object(runner.subprocess, "Popen", side_effect=fake_matlab):
            result = runner.run_prepared_volume_estimation(prepared)
        self.assertTrue(result["slot_mode"])
        self.assertNotIn("hourly", result)
        self.assertEqual([(s["minute"], s["hour"], s["value"]) for s in result["slots"]], [(435, 7, 800), (450, 7, 900), (480, 8, 1000)])
        again = runner.find_existing_volume_result(7, self.slot_rows(), 5)
        self.assertEqual(again["slots"], result["slots"])

    def test_hourly_runs_work_as_before(self):
        rows = [{"hour": 8, "lanes": 2, "freeflow_speed": 40, "actual_speed": 25.5}]
        prepared = runner.prepare_volume_run(7, rows, 5)
        self.assertFalse(prepared["slot_mode"])
        self.assertEqual(prepared["hours"], [8])


# ------------------------------------------------------------------ Traffic volumes
def actual_with_intervals(minutes=15):
    slots = []
    for minute in range(7 * 60, 9 * 60, minutes):
        slots.append({"minute": minute, "hour": minute // 60, "minutes": minutes,
                      "label": f"{minute // 60:02d}:{minute % 60:02d}\u2013{(minute + minutes) // 60:02d}:{(minute + minutes) % 60:02d}",
                      "speed_kmh": 40.0 - (minute - 420) / 30, "reused_observation": False})
    return {"interval_minutes": minutes, "intervals": slots,
            "hourly": [{"hour": 7, "speed_kmh": 38.0}, {"hour": 8, "speed_kmh": 34.0}]}


class VolumeIntervalUnitTests(unittest.TestCase):
    def test_intervals_are_used_only_when_they_can_carry_the_model(self):
        actual = actual_with_intervals()
        self.assertEqual(len(volumes_svc.interval_slots(actual, [7, 8])), 8)
        self.assertIsNone(volumes_svc.interval_slots(dict(actual, interval_minutes=60), [7, 8]))
        self.assertIsNone(volumes_svc.interval_slots({"hourly": actual["hourly"]}, [7, 8]))
        self.assertIsNone(volumes_svc.interval_slots(actual, [7, 8, 9]))          # an hour no interval starts in
        broken = actual_with_intervals()
        broken["intervals"][3]["speed_kmh"] = 0
        self.assertIsNone(volumes_svc.interval_slots(broken, [7, 8]))
        gap = actual_with_intervals()
        gap["intervals"][2].update(speed_kmh=None, missing=True)
        self.assertIsNone(volumes_svc.interval_slots(gap, [7, 8]))          # a missing interval is not guessed
        self.assertIn("1 of 8 intervals have no speed data (07:30\u201307:45)", volumes_svc.interval_note(gap))
        self.assertIsNone(volumes_svc.interval_note(actual_with_intervals()))
        self.assertIsNone(volumes_svc.interval_note({"hourly": []}))

    def raw(self, actual):
        slots = [{"minute": s["minute"], "hour": s["hour"], "value": 800.0 + index * 40, "tolerance": 60.0}
                 for index, s in enumerate(actual["intervals"])]
        return {"request_id": 7, "slots": slots, "slot_mode": True, "result_workbook": "r.xlsx", "input_workbook": "i.xlsx"}

    def test_intervals_add_up_to_the_hour(self):
        actual = actual_with_intervals()
        result = volumes_svc._assemble_interval_result(self.raw(actual), actual, [7, 8])
        self.assertNotIn("slots", result)
        self.assertEqual(result["interval_minutes"], 15)
        first = result["intervals"][0]
        self.assertAlmostEqual(first["value"], 800 * 15 / 60)               # vehicles in 15 minutes
        self.assertAlmostEqual(first["tolerance"], 60 * 15 / 60)
        self.assertEqual(first["rate_vph"], 800.0)
        hour7 = [i for i in result["intervals"] if i["hour"] == 7]
        self.assertAlmostEqual(sum(i["value"] for i in hour7), result["hourly"][0]["value"])   # four intervals make the hour
        self.assertEqual([h["hour"] for h in result["hourly"]], [7, 8])
        self.assertAlmostEqual(result["hourly"][1]["tolerance"], 60.0)

    def test_an_hour_no_interval_starts_in_still_gets_a_value(self):
        actual = actual_with_intervals()
        actual["intervals"] = [s for s in actual["intervals"] if s["hour"] == 7]
        result = volumes_svc._assemble_interval_result(self.raw(actual), actual, [7, 8])
        self.assertEqual(len(result["hourly"]), 2)
        self.assertGreater(result["hourly"][1]["value"], 0)

    def test_warnings_name_the_interval(self):
        actual = actual_with_intervals()
        raw = self.raw(actual)
        raw["slots"][1]["value"] = 0.0
        raw["slots"][2]["value"] = 5000.0
        result = volumes_svc._assemble_interval_result(raw, actual, [7, 8])
        result["inputs"] = {"lanes": 2}
        warnings = volumes_svc._volume_result_warnings(result)
        self.assertTrue(any(w.startswith("07:15\u201307:30: the estimated volume is zero") for w in warnings))
        self.assertTrue(any(w.startswith("07:30\u201307:45:") and "per lane" in w for w in warnings))

    def test_period_total_counts_intervals_and_falls_back_to_hours(self):
        self.assertEqual(volumes_svc.volume_in_period({"rows": [{"value": 1000}, {"value": 900}],
                                                       "interval_rows": [{"value": 250}, {"value": 240}]}), 490)
        self.assertEqual(volumes_svc.volume_in_period({"rows": [{"value": 1000}, {"value": 900}]}), 1900)
        self.assertIsNone(volumes_svc.volume_in_period({}))
        self.assertIsNone(volumes_svc.volume_in_period(None))


# ------------------------------------------------------------------ the whole flow
LINK = {"coords": [[30.138239, 31.395698], [30.137423, 31.393946]],
        "path": [[30.138239, 31.395698], [30.137423, 31.393946]], "road_km": 0.19, "junctions": 0,
        "no_junctions": True, "point_c": [30.129997, 31.383281], "point_c_distance_km": 1.7}


class VolumeIntervalFlowTests(unittest.TestCase):
    def setUp(self):
        with traffic.app.app_context():
            d = traffic.db()
            for name, email, role in (("Int admin", "int-admin@example.test", "admin"), ("Int client", "int-client@example.test", "client")):
                d.execute("INSERT OR IGNORE INTO users(name,email,pw,role) VALUES(?,?,'x',?)", (name, email, role))
            ids = {r["email"]: r["id"] for r in d.execute("SELECT id,email FROM users WHERE email LIKE 'int-%'")}
            d.execute("UPDATE periods SET is_active=1")
            d.commit()
        self.admin = self.login(ids["int-admin@example.test"], "admin", "Int admin")
        self.client = self.login(ids["int-client@example.test"], "client", "Int client")
        body = {"mode": "multi_period", "services": ["volumes"], "date": "2026-10-24", "links": [LINK], "data_interval": 15,
                "periods": [{"label": "AM", "start_time": "07:00:00", "end_time": "09:00:00"}]}
        with mock.patch.object(network_links_svc, "apply_network", return_value=None):
            data = self.client.post("/api/request-groups", json=body).get_json()
        self.gid, self.rid = data["group_id"], data["request_ids"][0]
        self.actual = actual_with_intervals()
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("UPDATE volumes_workflows SET status='waiting_for_inputs', lanes=2, freeflow_speed=60, freeflow_accepted=1, "
                      "actual_result_json=? WHERE request_id=?", (json.dumps(self.actual), self.rid))
            d.commit()

    def login(self, uid, role, name):
        client = traffic.app.test_client()
        with client.session_transaction() as session:
            session.update(uid=uid, role=role, name=name)
        return client

    def fake_model_result(self, rows):
        slots = [{"minute": r["minute"], "hour": r["minute"] // 60, "value": 800.0 + 10 * index, "tolerance": 50.0}
                 for index, r in enumerate(rows)]
        return {"request_id": self.rid, "slots": slots, "slot_mode": True, "input_workbook": "in.xlsx",
                "result_workbook": "out-results.xlsx", "reused_existing_result": True}

    def start(self):
        seen = {}

        def find_existing(request_id, rows, client_id):
            seen["rows"] = rows
            return self.fake_model_result(rows)

        with traffic.app.app_context(), mock.patch.object(runner, "find_existing_volume_result", side_effect=find_existing), \
                mock.patch.object(runner, "prepare_volume_run", side_effect=AssertionError("must reuse")):
            self.assertTrue(volumes_svc._start_volume_calculation(self.rid))
        return seen

    def test_the_model_runs_on_every_interval_and_the_result_keeps_both_splits(self):
        seen = self.start()
        self.assertEqual([r["minute"] for r in seen["rows"]], list(range(420, 540, 15)))
        self.assertTrue(all("hour" not in r and r["lanes"] == 2 and r["freeflow_speed"] == 60 for r in seen["rows"]))
        self.assertEqual(seen["rows"][0]["actual_speed"], self.actual["intervals"][0]["speed_kmh"])
        with traffic.app.app_context():
            row = traffic.db().execute("SELECT status,result_json FROM volumes_workflows WHERE request_id=?", (self.rid,)).fetchone()
        result = json.loads(row["result_json"])
        self.assertEqual(row["status"], "ready_for_review")
        self.assertEqual(len(result["intervals"]), 8)
        self.assertEqual([h["hour"] for h in result["hourly"]], [7, 8])
        self.assertEqual(len(result["inputs"]["actual_speed_by_interval"]), 8)
        self.assertEqual([i["hour"] for i in result["inputs"]["actual_speed_by_hour"]], [7, 8])

    def test_without_intervals_the_model_still_runs_by_the_hour(self):
        with traffic.app.app_context():
            actual = {"hourly": self.actual["hourly"]}
            d = traffic.db()
            d.execute("UPDATE volumes_workflows SET actual_result_json=? WHERE request_id=?", (json.dumps(actual), self.rid))
            d.commit()
        seen = {}

        def find_existing(request_id, rows, client_id):
            seen["rows"] = rows
            return {"request_id": request_id, "hourly": [{"hour": r["hour"], "value": 900.0, "tolerance": 40.0} for r in rows],
                    "input_workbook": "in.xlsx", "result_workbook": "out-results.xlsx"}

        with traffic.app.app_context(), mock.patch.object(runner, "find_existing_volume_result", side_effect=find_existing):
            self.assertTrue(volumes_svc._start_volume_calculation(self.rid))
        self.assertEqual([r["hour"] for r in seen["rows"]], [7, 8])
        self.assertTrue(all("minute" not in r for r in seen["rows"]))

    def test_the_real_extraction_of_an_api_response_keeps_every_interval(self):
        cairo = ZoneInfo("Africa/Cairo")
        start = int(dt.datetime(2026, 10, 24, 7, 0, tzinfo=cairo).timestamp())
        finish = int(dt.datetime(2026, 10, 24, 9, 0, tzinfo=cairo).timestamp())
        seconds = [10, 10, 12, 12, 10, 10, 19, 19]                          # one data point every 15 minutes, 190 m route
        response = {"status": "Success", "data": [[
            {"timestamp": start + 900 * i, "road_distance_timing(meters:seconds)": {"0": 0, "190": value}}
            for i, value in enumerate(seconds)]]}
        config = {"departure_time": start, "finish_time": finish, "interval": 15,
                  "trafficlens_request": {"point_a": "30.138239, 31.395698", "point_b": "30.137423, 31.393946",
                                 "point_c": "30.129997, 31.383281", "timezone": "Africa/Cairo", "road_ab_meters": 190}}
        job_id = f"interval-job-{self.rid}"
        with traffic.app.app_context():
            d = traffic.db()
            now = "2026-10-24 06:00:00"
            d.execute("UPDATE volumes_workflows SET lanes=2, freeflow_result_json=?, actual_result_json=NULL WHERE request_id=?",
                      (json.dumps({"selected_speed_kmh": 80, "context": {}}), self.rid))
            d.execute("INSERT INTO outscraper_jobs(id,created_at,updated_at,config_json,config_hash,approval_token_hash) VALUES(?,?,?,?,?,?)",
                      (job_id, now, now, json.dumps(config), "hash", "token"))
            d.execute("INSERT INTO outscraper_job_routes(job_id,route_index,origin,destination,execution_status,raw_response_json) "
                      "VALUES(?,1,'A','C','completed',?)", (job_id, json.dumps(response)))
            d.execute("INSERT INTO request_directions_workflows(job_id,request_id,status,interval_seconds,created_at,updated_at) "
                      "VALUES(?,?,'running',900,?,?)", (job_id, self.rid, now, now))
            d.commit()
            with mock.patch.object(volumes_svc, "_start_volume_calculation"):
                directions_svc._extract_request_directions_result(job_id)
            actual = json.loads(d.execute("SELECT actual_result_json FROM volumes_workflows WHERE request_id=?", (self.rid,)).fetchone()[0])
            result = json.loads(d.execute("SELECT result_json FROM request_directions_workflows WHERE job_id=?", (job_id,)).fetchone()[0])
        self.assertEqual(actual["interval_minutes"], 15)
        self.assertEqual([i["minute"] for i in actual["intervals"]], list(range(420, 540, 15)))
        self.assertEqual([round(i["speed_kmh"], 1) for i in actual["intervals"]], [68.4, 68.4, 57.0, 57.0, 68.4, 68.4, 36.0, 36.0])
        self.assertEqual(actual["intervals"][0]["label"], "07:00\u201307:15")
        self.assertFalse(any(i["missing"] for i in actual["intervals"]))
        self.assertEqual([h["hour"] for h in actual["hourly"]], [7, 8])        # the hourly speeds are still there
        self.assertEqual(result["interval_minutes"], 15)
        self.assertEqual(len(result["intervals"]), 8)
        payload = directions_svc.interval_payload(result, "speed_kmh")
        self.assertEqual(len(payload["interval_rows"]), 8)

    def test_approval_sends_the_hours_and_the_intervals_and_turning_movements_count_the_intervals(self):
        self.start()
        response = self.admin.post(f"/api/requests/{self.rid}/volumes/confirm", json={})
        self.assertEqual(response.status_code, 200, response.get_json())
        with traffic.app.app_context():
            row = traffic.db().execute("SELECT data FROM requests WHERE id=?", (self.rid,)).fetchone()
            volumes = json.loads(row["data"])["volumes"]
            total = gtm._link_volumes([{"id": self.rid, "link_no": 1}])[0]["volume"]
        self.assertEqual([r["hour"] for r in volumes["rows"]], [7, 8])
        self.assertEqual(volumes["interval_minutes"], 15)
        rows = volumes["interval_rows"]
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0]["label"], "07:00\u201307:15")
        self.assertEqual(rows[0]["value"], 200)                    # 800 veh/h over 15 minutes
        self.assertEqual(rows[0]["rate_vph"], 800)
        self.assertEqual([r["value"] for r in rows], [int((800 + 10 * i) / 4 + 0.5) for i in range(8)])   # each interval rounded on its own
        self.assertAlmostEqual(total, sum((800 + 10 * i) / 4 for i in range(8)))
        self.assertAlmostEqual(volumes_svc.volume_in_period(volumes), sum(r["value"] for r in rows))


class IntervalOutputTests(VolumeIntervalFlowTests):
    """What the admin reviews and what the client downloads, once the model has run on every interval."""
    # the class above brings its own tests along; only the ones below are new
    def approved(self):
        self.start()
        self.assertEqual(self.admin.post(f"/api/requests/{self.rid}/volumes/confirm", json={}).status_code, 200)

    def test_the_admin_sees_every_interval_before_approving(self):
        self.start()
        html = self.admin.get(f"/admin/requests/{self.rid}").get_data(as_text=True)
        self.assertIn("Results for each 15-minute interval", html)
        self.assertIn("07:00\u201307:15", html)
        self.assertIn("Volume in the interval (veh)", html)

    def test_the_client_excel_lists_intervals_and_an_hourly_summary(self):
        self.approved()
        response = self.admin.get(f"/results/{self.rid}/export.xlsx")
        self.assertEqual(response.status_code, 200)
        import io
        book = load_workbook(io.BytesIO(response.data))
        details = [row for row in book["Service Details"].iter_rows(values_only=True)]
        self.assertEqual(details[0][1], "Hour / interval")
        volume_rows = [row for row in details[1:] if row[0] and "olume" in str(row[0])]
        self.assertEqual(len(volume_rows), 8)
        self.assertEqual(volume_rows[0][1], "07:00\u201307:15")
        self.assertEqual(volume_rows[0][2], 200)
        self.assertEqual(volume_rows[0][4], "veh per 15 min")
        hourly = [row for row in book["Hourly Summary"].iter_rows(min_row=2, values_only=True)]
        self.assertEqual([row[1] for row in hourly], ["07:00-08:00", "08:00-09:00"])

    def test_the_group_excel_lists_intervals_too(self):
        body = {"mode": "multi_period", "services": ["volumes"], "date": "2026-10-24", "links": [LINK], "data_interval": 15,
                "periods": [{"label": "AM", "start_time": "07:00:00", "end_time": "09:00:00"},
                            {"label": "PM", "start_time": "16:00:00", "end_time": "17:00:00"}]}
        with mock.patch.object(network_links_svc, "apply_network", return_value=None):
            data = self.client.post("/api/request-groups", json=body).get_json()
        self.gid, self.rid = data["group_id"], data["request_ids"][0]
        self.assertIsNotNone(self.gid)
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("UPDATE volumes_workflows SET status='waiting_for_inputs', lanes=2, freeflow_speed=60, freeflow_accepted=1, "
                      "actual_result_json=? WHERE request_id=?", (json.dumps(self.actual), self.rid))
            d.commit()
        self.approved()
        response = self.admin.get(f"/groups/{self.gid}/export.xlsx")
        self.assertEqual(response.status_code, 200)
        import io
        book = load_workbook(io.BytesIO(response.data))
        details = [row for row in book["Service Details"].iter_rows(values_only=True)]
        self.assertEqual(details[0][4], "Hour / interval")
        self.assertEqual([row[4] for row in details[1:9]][:2], ["07:00\u201307:15", "07:15\u201307:30"])
        self.assertEqual(details[1][7], "veh per 15 min")
        self.assertEqual(len([row for row in book["Hourly Summary"].iter_rows(min_row=2, values_only=True)]), 2)

    def test_an_hourly_study_exports_exactly_as_before(self):
        with traffic.app.app_context():
            d = traffic.db()
            d.execute("UPDATE requests SET data=? WHERE id=?",
                      (json.dumps({"volumes": {"rows": [{"hour": 7, "value": 1000, "tolerance": 50.0}], "source": "matlab"}}), self.rid))
            d.commit()
        import io
        book = load_workbook(io.BytesIO(self.admin.get(f"/results/{self.rid}/export.xlsx").data))
        self.assertNotIn("Hourly Summary", book.sheetnames)
        details = list(book["Service Details"].iter_rows(values_only=True))
        self.assertEqual(details[0][1], "Hour")
        self.assertEqual(details[1][1], "07:00-08:00")


if __name__ == "__main__":
    unittest.main()
