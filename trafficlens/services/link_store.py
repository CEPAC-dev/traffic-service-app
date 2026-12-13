"""Lanes and free-flow speed remembered per link, shared by every request on that link.

A link is the road from point A to point B of a request (the same two points the requests store in ``coords``).
Two points count as the same when they are within ``COORD_TOLERANCE`` degrees, the tolerance ``result_reuse``
already uses for "the same point picked twice on the map".

* Lanes are saved the moment the admin saves them for one request. Every other request on the same link that
  still has no lane count gets it at once; a longer or shorter part of the road (same point A, another point B)
  only gets it as a suggestion.
* The free-flow speed is saved the moment a result is valid (or the admin accepts it with "Use anyway"), without
  waiting for the request to finish. It is stored for the standard window (a weekly weekend day, 07:00 to 08:00);
  a different window is stored next to it as its own row and never replaces it. The day's date is not part of the
  key, so the value is calculated once and reused by every request on the link, whatever hours they ask for.
* A request is never charged twice: while another request's job for the same link is running, a new job is refused
  and the value is applied automatically when that job finishes.
"""
import datetime as dt
import json
import sqlite3
from zoneinfo import ZoneInfo

from trafficlens.db import db
from trafficlens.services import common as common_svc

COORD_TOLERANCE = 3e-5  # degrees, about 3 metres (same as result_reuse)
DEFAULT_WINDOW = "weekly_weekend|07:00-08:00"
ACTIVE_JOB_STATUSES = ("submitting", "running", "unknown")
LOCKED_STATUSES = ("running", "ready_for_review", "sent")
STALE_JOB_HOURS = 6  # a job that has not been updated for this long no longer blocks the link


def _volumes():
    # Imported late: the volumes service saves into this module when a free-flow result is valid.
    from trafficlens.services import volumes as volumes_svc
    return volumes_svc


def _begin(d):
    if not d.in_transaction:
        d.execute("BEGIN IMMEDIATE")


def link_points(request_row):
    """((lat, lng) of A, (lat, lng) of B) for a request row, or None when it has no two points."""
    try:
        coords = json.loads(request_row["coords"] or "[]")
        if len(coords) < 2:
            return None
        first, last = coords[0], coords[-1]
        return (float(first[0]), float(first[1])), (float(last[0]), float(last[1]))
    except (TypeError, ValueError, KeyError, IndexError):
        return None


def _same(first, second):
    return (abs(first[0] - second[0]) <= COORD_TOLERANCE and abs(first[1] - second[1]) <= COORD_TOLERANCE)


def _request(request_id):
    return db().execute("SELECT id,coords,status FROM requests WHERE id=?", (request_id,)).fetchone()


def _points_of(request_id):
    row = _request(request_id)
    return link_points(row) if row else None


def _near(prefix, point):
    return (f"{prefix}_lat BETWEEN ? AND ? AND {prefix}_lng BETWEEN ? AND ?",
            [point[0] - COORD_TOLERANCE, point[0] + COORD_TOLERANCE,
             point[1] - COORD_TOLERANCE, point[1] + COORD_TOLERANCE])


def _link_clause(points):
    a_sql, a_args = _near("a", points[0])
    b_sql, b_args = _near("b", points[1])
    return f"{a_sql} AND {b_sql}", a_args + b_args


def _same_link_requests(request_id, points, where, args=()):
    """Ids of the other open volumes requests on the same link that match an extra workflow condition."""
    rows = db().execute(
        "SELECT w.request_id AS id, r.coords AS coords FROM volumes_workflows w "
        "JOIN requests r ON r.id=w.request_id "
        f"WHERE w.request_id!=? AND r.status!='Rejected' AND w.status NOT IN ('running','ready_for_review','sent') AND {where}",
        (request_id, *args),
    ).fetchall()
    found = []
    for row in rows:
        other = link_points(row)
        if other and _same(other[0], points[0]) and _same(other[1], points[1]):
            found.append(row["id"])
    return found


# ---------------------------------------------------------------- lanes

def lanes_for(request_id):
    """Saved lane count for this request's link: {'lanes', 'source_request_id', 'exact'} or None.

    ``exact`` is False when it comes from another part of the same road (same point A, another point B).
    """
    points = _points_of(request_id)
    if not points:
        return None
    clause, args = _link_clause(points)
    row = db().execute(
        f"SELECT lanes,lanes_request_id FROM link_properties WHERE lanes IS NOT NULL AND {clause} "
        "ORDER BY lanes_updated_at DESC LIMIT 1", args).fetchone()
    if row:
        return {"lanes": row["lanes"], "source_request_id": row["lanes_request_id"], "exact": True}
    a_sql, a_args = _near("a", points[0])
    row = db().execute(
        f"SELECT lanes,lanes_request_id FROM link_properties WHERE lanes IS NOT NULL AND {a_sql} "
        "ORDER BY lanes_updated_at DESC LIMIT 1", a_args).fetchone()
    if row:
        return {"lanes": row["lanes"], "source_request_id": row["lanes_request_id"], "exact": False}
    return None


def _write_lanes(d, points, lanes, request_id, now):
    clause, args = _link_clause(points)
    existing = d.execute(f"SELECT id FROM link_properties WHERE {clause} ORDER BY id LIMIT 1", args).fetchone()
    if existing:
        d.execute("UPDATE link_properties SET lanes=?,lanes_request_id=?,lanes_updated_at=? WHERE id=?",
                  (int(lanes), request_id, now, existing["id"]))
    else:
        d.execute(
            "INSERT INTO link_properties(a_lat,a_lng,b_lat,b_lng,lanes,lanes_request_id,lanes_updated_at,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (round(points[0][0], 6), round(points[0][1], 6), round(points[1][0], 6), round(points[1][1], 6),
             int(lanes), request_id, now, now))


def save_lanes(request_id, lanes):
    """Remember the lane count for the link at once and give it to the other requests still waiting for it."""
    points = _points_of(request_id)
    if not points or lanes is None:
        return False
    now = common_svc._timestamp_now()
    d = db()
    _begin(d)
    _write_lanes(d, points, lanes, request_id, now)
    d.commit()
    for other_id in _same_link_requests(request_id, points, "w.lanes IS NULL"):
        d.execute("UPDATE volumes_workflows SET lanes=?, updated_at=? WHERE request_id=? AND lanes IS NULL",
                  (int(lanes), now, other_id))
        d.commit()
        _volumes()._start_volume_calculation(other_id)
    return True


def apply_lanes(request_id):
    """Fill a request's empty lane count from its link; another part of the road only becomes a suggestion."""
    d = db()
    workflow = d.execute(
        "SELECT lanes,suggested_lanes,status FROM volumes_workflows WHERE request_id=?", (request_id,)).fetchone()
    if not workflow or workflow["lanes"] is not None or workflow["status"] in LOCKED_STATUSES:
        return False
    found = lanes_for(request_id)
    if not found:
        return False
    now = common_svc._timestamp_now()
    if found["exact"]:
        d.execute("UPDATE volumes_workflows SET lanes=?, updated_at=? WHERE request_id=? AND lanes IS NULL",
                  (found["lanes"], now, request_id))
        d.commit()
        _volumes()._start_volume_calculation(request_id)
        return True
    if workflow["suggested_lanes"] == 0:  # the road network had no count; None means it has not been asked yet
        d.execute("UPDATE volumes_workflows SET suggested_lanes=?, updated_at=? WHERE request_id=?",
                  (found["lanes"], now, request_id))
        d.commit()
    return False


def lanes_hint(request_id):
    """One plain sentence for the admin when the lane count came from the link store, else ''."""
    workflow = db().execute(
        "SELECT lanes,suggested_lanes FROM volumes_workflows WHERE request_id=?", (request_id,)).fetchone()
    found = lanes_for(request_id)
    if not workflow or not found or found["source_request_id"] in (None, request_id):
        return ""
    source = f"REQ-{found['source_request_id']}"
    if found["exact"] and workflow["lanes"] == found["lanes"]:
        return f"Lane count saved for this link ({source}). Change it if this road section has a different number of lanes."
    if not found["exact"] and workflow["lanes"] is None and workflow["suggested_lanes"] == found["lanes"]:
        return f"Suggested from another part of the same road ({source}, same start point). Confirm it or change it before saving."
    return ""


# ---------------------------------------------------------------- free-flow speed

def window_key(context):
    """'weekly_weekend|07:00-08:00': the reference type and local clock window, without the day's date."""
    try:
        zone = ZoneInfo(context["timezone"])
        start = dt.datetime.fromtimestamp(int(context["departure_time"]), zone)
        finish = dt.datetime.fromtimestamp(int(context["finish_time"]), zone)
        return f"{context.get('reference_type') or 'weekly_weekend'}|{start:%H:%M}-{finish:%H:%M}"
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def stored_freeflow(request_id, key=DEFAULT_WINDOW):
    points = _points_of(request_id)
    if not points or not key:
        return None
    clause, args = _link_clause(points)
    row = db().execute(
        f"SELECT * FROM link_freeflow WHERE window_key=? AND {clause} ORDER BY updated_at DESC LIMIT 1",
        (key, *args)).fetchone()
    return dict(row) if row else None


def _write_freeflow(d, points, key, speed, context, request_id, job_id, override, now):
    clause, args = _link_clause(points)
    existing = d.execute(
        f"SELECT id,override FROM link_freeflow WHERE window_key=? AND {clause} ORDER BY id LIMIT 1",
        (key, *args)).fetchone()
    if existing and override and not existing["override"]:
        return False
    if existing:
        d.execute(
            "UPDATE link_freeflow SET freeflow_speed=?,context_json=?,source_request_id=?,source_job_id=?,"
            "override=?,updated_at=? WHERE id=?",
            (float(speed), json.dumps(context, ensure_ascii=False), request_id, job_id,
             int(bool(override)), now, existing["id"]))
    else:
        d.execute(
            "INSERT INTO link_freeflow(a_lat,a_lng,b_lat,b_lng,window_key,freeflow_speed,context_json,"
            "source_request_id,source_job_id,override,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (round(points[0][0], 6), round(points[0][1], 6), round(points[1][0], 6), round(points[1][1], 6),
             key, float(speed), json.dumps(context, ensure_ascii=False), request_id, job_id,
             int(bool(override)), now, now))
    return True


def backfill(c):
    """One time, while both tables are empty: remember the lanes and valid free-flow speeds existing requests hold."""
    previous_factory = c.row_factory
    c.row_factory = sqlite3.Row
    try:
        if (c.execute("SELECT 1 FROM link_properties LIMIT 1").fetchone()
                or c.execute("SELECT 1 FROM link_freeflow LIMIT 1").fetchone()):
            return
        rows = c.execute(
            "SELECT w.request_id AS id, w.lanes AS lanes, w.freeflow_accepted AS accepted, w.freeflow_override AS override, "
            "w.freeflow_result_json AS result_json, w.updated_at AS updated_at, r.coords AS coords "
            "FROM volumes_workflows w JOIN requests r ON r.id=w.request_id WHERE r.status!='Rejected' "
            "ORDER BY w.updated_at, w.request_id").fetchall()
        for row in rows:
            points = link_points(row)
            if not points:
                continue
            stamp = row["updated_at"] or common_svc._timestamp_now()
            if row["lanes"] is not None:
                _write_lanes(c, points, row["lanes"], row["id"], stamp)
            if row["accepted"] and not row["override"] and row["result_json"]:
                try:
                    result = json.loads(row["result_json"])
                except ValueError:
                    continue
                context = result.get("context") or {}
                key = window_key(context)
                if (key and result.get("selected_speed_kmh") is not None and not result.get("reused_from_link")
                        and context.get("reference_type") in (None, "weekly_weekend")):
                    _write_freeflow(c, points, key, result["selected_speed_kmh"], context, row["id"],
                                    result.get("outscraper_job_id"), False, stamp)
    finally:
        c.row_factory = previous_factory


def save_freeflow(request_id, result, override=False):
    """Remember a valid free-flow speed for the link at once and give it to the other requests waiting for it.

    A value the admin accepted with "Use anyway" never replaces a valid one that is already stored.
    """
    context = (result or {}).get("context") or {}
    speed = (result or {}).get("selected_speed_kmh")
    key = window_key(context)
    points = _points_of(request_id)
    if not points or key is None or speed is None or result.get("reused_from_link"):
        return False
    if context.get("reference_type") not in (None, "weekly_weekend"):
        return False
    now = common_svc._timestamp_now()
    d = db()
    _begin(d)
    if not _write_freeflow(d, points, key, speed, context, request_id, result.get("outscraper_job_id"), override, now):
        d.rollback()
        return False
    d.commit()
    if key == DEFAULT_WINDOW:
        for other_id in _same_link_requests(
                request_id, points,
                "w.freeflow_accepted=0 AND w.freeflow_speed IS NULL AND w.freeflow_result_json IS NULL"):
            apply_freeflow(other_id, key)
    return True


def _own_job_active(workflow):
    if not workflow["freeflow_job_id"]:
        return False
    job = db().execute("SELECT execution_status FROM outscraper_jobs WHERE id=?",
                       (workflow["freeflow_job_id"],)).fetchone()
    return bool(job and job["execution_status"] in ACTIVE_JOB_STATUSES)


def apply_freeflow(request_id, key=DEFAULT_WINDOW):
    """Give a request the stored free-flow speed of its link, then run the normal check against its own speeds."""
    d = db()
    workflow = d.execute("SELECT * FROM volumes_workflows WHERE request_id=?", (request_id,)).fetchone()
    if (not workflow or workflow["freeflow_accepted"] or workflow["freeflow_speed"] is not None
            or workflow["freeflow_result_json"] or workflow["status"] in LOCKED_STATUSES
            or _own_job_active(workflow)):
        return False
    stored = stored_freeflow(request_id, key)
    if not stored:
        return False
    result = {
        "hourly": [], "selected_speed_kmh": stored["freeflow_speed"], "selection_rule": "stored_link_value",
        "context": json.loads(stored["context_json"] or "{}"), "outscraper_job_id": stored["source_job_id"],
        "reused_from_link": True, "source_request_id": stored["source_request_id"],
    }
    d.execute(
        "UPDATE volumes_workflows SET freeflow_speed=?, freeflow_result_json=?, freeflow_accepted=0, "
        "freeflow_validation_json=NULL, freeflow_override=0, freeflow_accepted_at=NULL, "
        "status='waiting_for_inputs', error=NULL, updated_at=? "
        "WHERE request_id=? AND freeflow_accepted=0 AND freeflow_result_json IS NULL",
        (stored["freeflow_speed"], json.dumps(result, ensure_ascii=False), common_svc._timestamp_now(), request_id))
    d.commit()
    volumes_svc = _volumes()
    if volumes_svc._evaluate_volume_freeflow(request_id):
        volumes_svc._start_volume_calculation(request_id)
    return True


def apply_stored(request_id):
    """Everything the link store can give a request that is missing it: lanes and the free-flow speed."""
    apply_lanes(request_id)
    apply_freeflow(request_id)


def active_freeflow_job(request_id):
    """(request id, job id) of another request's free-flow job that is running for the same link, or None."""
    points = _points_of(request_id)
    if not points:
        return None
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=STALE_JOB_HOURS)).isoformat(timespec="seconds")
    rows = db().execute(
        "SELECT w.request_id AS id, w.freeflow_job_id AS job_id, r.coords AS coords FROM volumes_workflows w "
        "JOIN outscraper_jobs j ON j.id=w.freeflow_job_id JOIN requests r ON r.id=w.request_id "
        "WHERE w.request_id!=? AND j.execution_status IN (?,?,?) AND j.updated_at>=?",
        (request_id, *ACTIVE_JOB_STATUSES, cutoff)).fetchall()
    for row in rows:
        other = link_points(row)
        if other and _same(other[0], points[0]) and _same(other[1], points[1]):
            return row["id"], row["job_id"]
    return None


def freeflow_block_reason(request_id, context, apply=False):
    """Why a new free-flow job must not be sent for this request, or None when it may go ahead.

    With ``apply`` a stored value is also given to the request, so the admin only has to reload the page.
    """
    other = active_freeflow_job(request_id)
    if other:
        return (f"The free-flow speed for this link is already being calculated in REQ-{other[0]}. "
                "It will be applied to this request automatically when it finishes.")
    key = window_key(context or {})
    if key and stored_freeflow(request_id, key):
        if apply:
            apply_freeflow(request_id, key)
        return ("A free-flow speed is already stored for this link and time window, so no new request is sent. "
                "Reload the page to see it, or press Recalculate FFS to replace it.")
    return None


def freeflow_hint(request_id):
    """One plain sentence about where this request's free-flow speed comes from or is waiting for, else ''."""
    workflow = db().execute(
        "SELECT freeflow_speed,freeflow_result_json FROM volumes_workflows WHERE request_id=?", (request_id,)).fetchone()
    if not workflow:
        return ""
    if workflow["freeflow_result_json"]:
        try:
            result = json.loads(workflow["freeflow_result_json"])
        except ValueError:
            return ""
        if result.get("reused_from_link"):
            source = result.get("source_request_id")
            return ("Free-flow speed reused from the value stored for this link"
                    + (f" (REQ-{source})" if source else "") + ".")
        return ""
    other = active_freeflow_job(request_id)
    if workflow["freeflow_speed"] is None and other:
        return (f"The free-flow speed for this link is being calculated in REQ-{other[0]}. "
                "It will appear here automatically when it finishes.")
    return ""


def recalculate_freeflow(request_id):
    """Forget the stored value for this request's link and window and reset the request, so a new one is requested.

    Returns an error text, or None when done.
    """
    d = db()
    workflow = d.execute("SELECT * FROM volumes_workflows WHERE request_id=?", (request_id,)).fetchone()
    if not workflow:
        return "This request does not include Traffic volumes."
    if workflow["status"] in LOCKED_STATUSES:
        return "The free-flow speed cannot be changed while MATLAB is running or after a result is ready for review."
    if _own_job_active(workflow) or active_freeflow_job(request_id):
        return "A free-flow speed request for this link is already in progress."
    points = _points_of(request_id)
    if not points:
        return "This request has no road points."
    key = DEFAULT_WINDOW
    if workflow["freeflow_result_json"]:
        try:
            key = window_key(json.loads(workflow["freeflow_result_json"]).get("context") or {}) or DEFAULT_WINDOW
        except ValueError:
            pass
    clause, args = _link_clause(points)
    d.execute(f"DELETE FROM link_freeflow WHERE window_key=? AND {clause}", (key, *args))
    d.execute(
        "UPDATE volumes_workflows SET freeflow_speed=NULL, freeflow_result_json=NULL, freeflow_validation_json=NULL, "
        "freeflow_accepted=0, freeflow_override=0, freeflow_accepted_at=NULL, freeflow_job_id=NULL, "
        "status='waiting_for_inputs', error=NULL, updated_at=? WHERE request_id=?",
        (common_svc._timestamp_now(), request_id))
    row = d.execute("SELECT services,data FROM requests WHERE id=?", (request_id,)).fetchone()
    if row and "freeflow_speed" in json.loads(row["services"] or "[]"):
        data = json.loads(row["data"] or "{}")
        if (data.get("freeflow_speed") or {}).get("source") == "outscraper":
            data.pop("freeflow_speed", None)
            d.execute("UPDATE requests SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), request_id))
    return None
