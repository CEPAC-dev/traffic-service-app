"""Turning-movement studies: saving, reviewing and releasing them.

A study is one intersection with one or more periods (for example AM / MD / PM). There are three
kinds (see KINDS): a four-leg intersection rated per turn type, a three-leg intersection and a
RIRO intersection, both rated per from-leg/to-leg movement. A RIRO period also holds four U-turn
totals. Each period holds what enters and leaves every leg. The estimate is computed whenever the
inputs are saved and is stored next to them, but the client only sees it after an admin
approves the study.

Status flow (same words as the rest of the site):
    Pending     the client (or an admin) just entered it
    Processing  an admin is working on it; the client can no longer edit
    Completed   an admin approved it; results are visible to the client; locked
    Rejected    an admin turned it down with a reply; the owner may fix it and resubmit

Every function here is one unit of work: it validates, writes, and commits.
"""
import datetime as dt
import json

from trafficlens.db import db
from trafficlens.services import audit as audit_svc
from trafficlens.services import common as common_svc
from trafficlens.services import turning_movement as tm
from trafficlens.services import turning_movement_riro as riro

LEG_COUNT = 4
DEFAULT_LEGS = tm.FOUR_LEG_NAMES
THREE_LEG_NAMES = ("Leg 1", "Leg 2", "Leg 3")
KIND_FOUR_LEG, KIND_THREE_LEG, KIND_RIRO = "four_leg", "three_leg", "riro"
DEFAULT_KIND = KIND_FOUR_LEG
# classes: "turn" = one rating per turn type of each leg (four legs only); "matrix" = one rating per
# from-leg/to-leg movement.
KINDS = {
    KIND_FOUR_LEG: {"label": "Four-leg intersection", "short": "4-leg", "legs": 4, "classes": "turn"},
    KIND_THREE_LEG: {"label": "Three-leg intersection", "short": "3-leg", "legs": 3, "classes": "matrix"},
    KIND_RIRO: {"label": "RIRO intersection", "short": "RIRO", "legs": 4, "classes": "matrix"},
}
MAX_PERIODS = 24
# What a client may see of a computed period (never the warnings).
CLIENT_RESULT_KEYS = ("matrix", "rounded", "movements", "inflows", "outflows", "legs", "balanced_by_scaling", "method",
                      "u_turns", "cell_std", "samples_used")
MAX_TITLE = 120
MAX_NAME = 40
METHOD = "ordered"         # the estimation method that produced stored results (older studies say "legacy")
EDITABLE_BY_OWNER = ("Pending", "Rejected")
LOCKED = ("Completed",)


class StudyError(ValueError):
    """The request cannot be carried out; the message is safe to show to the user."""


# ---------------------------------------------------------------- kinds

def kind_info(kind):
    try:
        return KINDS[kind]
    except (KeyError, TypeError):
        raise StudyError("Choose a valid kind of intersection.") from None


def default_legs(kind=DEFAULT_KIND):
    return list(THREE_LEG_NAMES if kind_info(kind)["legs"] == 3 else DEFAULT_LEGS)


def default_classes(kind=DEFAULT_KIND):
    """Starting ratings: per turn type for four legs, a from x to grid for the other kinds."""
    if kind_info(kind)["classes"] == "turn":
        return [dict(tm.CLASS_PRESETS["typical"]) for _ in range(LEG_COUNT)]
    if kind == KIND_RIRO:
        return [list(row) for row in riro.DEFAULT_CLASSES]
    n = kind_info(kind)["legs"]
    return [[1 if i == j else 2 for j in range(n)] for i in range(n)]


# ---------------------------------------------------------------- validation

def _text(value, what, limit, required=True):
    text = " ".join(str(value or "").split())
    if required and not text:
        raise StudyError(f"{what} is required.")
    if len(text) > limit:
        raise StudyError(f"{what} must be at most {limit} characters.")
    return text


def _clean_legs(legs, kind=DEFAULT_KIND):
    count = kind_info(kind)["legs"]
    legs = default_legs(kind) if legs is None else list(legs)
    if len(legs) != count:
        raise StudyError(f"Give exactly {count} leg names.")
    names = [_text(name, "A leg name", MAX_NAME) for name in legs]
    if len({name.lower() for name in names}) != count:
        raise StudyError("Leg names must be different from each other.")
    return names


def _clean_matrix_classes(grid, count):
    if not isinstance(grid, (list, tuple)) or len(grid) != count or \
            any(not isinstance(row, (list, tuple)) or len(row) != count for row in grid):
        raise StudyError(f"The class table must be {count} x {count}.")
    cleaned = []
    for row in grid:
        if any(isinstance(v, bool) or v not in (0, 1, 2, 3) for v in row):
            raise StudyError("Every class must be 0, 1, 2 or 3.")
        cleaned.append([int(v) for v in row])
    return cleaned


def _clean_turn_classes(turn_classes, kind=DEFAULT_KIND):
    if turn_classes is None:
        turn_classes = default_classes(kind)
    if kind_info(kind)["classes"] == "matrix":
        return _clean_matrix_classes(turn_classes, kind_info(kind)["legs"])
    if not isinstance(turn_classes, (list, tuple)) or len(turn_classes) != LEG_COUNT:
        raise StudyError("Give the turn classes of all four legs.")
    cleaned = []
    for leg in turn_classes:
        if not isinstance(leg, dict) or set(leg) != set(tm.TURN_TYPES):
            raise StudyError("Each leg needs a class for U-turn, left, through and right.")
        cleaned.append({kind: leg[kind] for kind in tm.TURN_TYPES})
    try:
        tm.classes_from_turn_classes(cleaned)
    except tm.TurningMovementError as exc:
        raise StudyError(str(exc)) from None
    return cleaned


def _normal_number(value):
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _class_matrix(turn_classes, kind):
    if kind_info(kind)["classes"] == "matrix":
        return turn_classes
    return tm.classes_from_turn_classes(turn_classes)


def _estimate(kind, label, inflows, outflows, classes, legs, raw_u_turns):
    """Run the estimator of this kind. Returns (stored result dict, U-turn totals or None)."""
    u_turns = None
    try:
        if kind == KIND_RIRO:
            if not isinstance(raw_u_turns, (list, tuple)) or len(raw_u_turns) != riro.LEGS:
                raise StudyError(f'Period "{label}": enter the four U-turn totals.')
            u_turns = [_normal_number(v) for v in raw_u_turns]
            result, method = riro.estimate_riro(inflows, outflows, classes, u_turns, legs=legs), riro.METHOD_RIRO
        else:
            result, method = tm.estimate_turning_movements(inflows, outflows, classes, legs=legs), METHOD
    except tm.TurningMovementError as exc:
        raise StudyError(f'Period "{label}": {exc}') from None
    stored = result.to_dict()
    stored["method"] = method
    if len(legs) == 4:
        stored["movements"] = tm.movements_by_leg(result)
    return stored, u_turns


def _clean_periods(periods, legs, turn_classes, kind=DEFAULT_KIND):
    if not isinstance(periods, (list, tuple)) or not periods:
        raise StudyError("Add at least one period.")
    if len(periods) > MAX_PERIODS:
        raise StudyError(f"A study can have at most {MAX_PERIODS} periods.")
    classes = _class_matrix(turn_classes, kind)
    cleaned, seen = [], set()
    for number, period in enumerate(periods, start=1):
        if not isinstance(period, dict):
            raise StudyError(f"Period {number} is not valid.")
        label = _text(period.get("label"), f"The name of period {number}", MAX_NAME)
        if label.lower() in seen:
            raise StudyError(f'Two periods are both called "{label}".')
        seen.add(label.lower())
        raw_in, raw_out = period.get("inflows"), period.get("outflows")
        if not isinstance(raw_in, (list, tuple)) or not isinstance(raw_out, (list, tuple)):
            raise StudyError(f'Period "{label}": enter the inflow and outflow of every leg.')
        inflows = [_normal_number(v) for v in raw_in]
        outflows = [_normal_number(v) for v in raw_out]
        if len(inflows) != len(legs) or len(outflows) != len(legs):
            raise StudyError(f'Period "{label}": enter the inflow and outflow of all {len(legs)} legs.')
        stored, u_turns = _estimate(kind, label, inflows, outflows, classes, legs, period.get("u_turns"))
        cleaned.append({"label": label, "inflows": inflows, "outflows": outflows, "u_turns": u_turns,
                        "source": period.get("source"), "result": stored})
    return cleaned


def _clean_date(value):
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise StudyError("Choose a valid study date.") from None


# ---------------------------------------------------------------- reading

def _period_dict(row):
    return {"id": row["id"], "label": row["label"], "sort_order": row["sort_order"],
            "inflows": json.loads(row["inflows_json"]), "outflows": json.loads(row["outflows_json"]),
            "source": json.loads(row["source_json"]) if row["source_json"] else None,
            "u_turns": json.loads(row["u_turns_json"]) if row["u_turns_json"] else None,
            "result": json.loads(row["result_json"]) if row["result_json"] else None}


def get_study(study_id):
    """Everything about a study, including drafts and warnings (admin view). None when missing."""
    row = db().execute(
        "SELECT s.*, u.name AS owner_name, u.email AS owner_email FROM turning_movement_studies s "
        "JOIN users u ON u.id=s.user_id WHERE s.id=?", (study_id,)).fetchone()
    if not row:
        return None
    periods = db().execute(
        "SELECT * FROM turning_movement_periods WHERE study_id=? ORDER BY sort_order,id", (study_id,)).fetchall()
    study = {key: row[key] for key in row.keys() if not key.endswith("_json")}
    study["legs"] = json.loads(row["legs_json"])
    study["turn_classes"] = json.loads(row["classes_json"])
    study["periods"] = [_period_dict(p) for p in periods]
    study["warning_count"] = sum(len((p["result"] or {}).get("warnings") or []) for p in study["periods"])
    return study


def client_view(study):
    """What the owner may see: inputs always; estimates and warnings only once the study is Completed."""
    released = study["status"] == "Completed"
    view = {key: study[key] for key in ("id", "title", "study_date", "mode", "kind", "status", "legs", "turn_classes",
                                        "created_at", "updated_at", "sent_at")}
    view["reply"] = study["reply"] if study["status"] in ("Completed", "Rejected") else None
    view["results_visible"] = released
    view["periods"] = [
        {"label": p["label"], "inflows": p["inflows"], "outflows": p["outflows"], "u_turns": p["u_turns"],
         "result": {k: p["result"][k] for k in CLIENT_RESULT_KEYS if k in p["result"]}
         if released and p["result"] else None}
        for p in study["periods"]]
    return view


def list_studies(user_id=None, status=None):
    sql = ("SELECT s.id,s.title,s.status,s.mode,s.kind,s.study_date,s.created_at,s.updated_at,s.user_id,u.name AS owner_name,"
           "(SELECT COUNT(*) FROM turning_movement_periods p WHERE p.study_id=s.id) AS period_count "
           "FROM turning_movement_studies s JOIN users u ON u.id=s.user_id")
    clauses, args = [], []
    if user_id is not None:
        clauses.append("s.user_id=?"); args.append(user_id)
    if status:
        clauses.append("s.status=?"); args.append(status)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return [dict(row) for row in db().execute(sql + " ORDER BY s.id DESC", args).fetchall()]


# ---------------------------------------------------------------- writing

def _write_periods(study_id, periods):
    db().execute("DELETE FROM turning_movement_periods WHERE study_id=?", (study_id,))
    for order, period in enumerate(periods):
        db().execute(
            "INSERT INTO turning_movement_periods(study_id,label,sort_order,inflows_json,outflows_json,source_json,result_json,"
            "u_turns_json) VALUES(?,?,?,?,?,?,?,?)",
            (study_id, period["label"], order, json.dumps(period["inflows"]), json.dumps(period["outflows"]),
             json.dumps(period["source"]) if period["source"] else None, json.dumps(period["result"]),
             json.dumps(period["u_turns"]) if period.get("u_turns") is not None else None))


def create_study(user_id, title, periods, turn_classes=None, legs=None, study_date=None, mode="manual",
                 kind=DEFAULT_KIND):
    """Save a new study as Pending and return its id. Nothing is saved when anything is invalid."""
    if mode != "manual":
        raise StudyError("Only manually entered studies are available for now.")
    kind_info(kind)
    title = _text(title, "The title", MAX_TITLE)
    legs = _clean_legs(legs, kind)
    turn_classes = _clean_turn_classes(turn_classes, kind)
    cleaned = _clean_periods(periods, legs, turn_classes, kind)
    study_date = _clean_date(study_date)
    now = common_svc._timestamp_now()
    try:
        cursor = db().execute(
            "INSERT INTO turning_movement_studies(user_id,title,study_date,mode,kind,legs_json,classes_json,status,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,'Pending',?,?)",
            (user_id, title, study_date, mode, kind, json.dumps(legs, ensure_ascii=False), json.dumps(turn_classes),
             now, now))
        _write_periods(cursor.lastrowid, cleaned)
        audit_svc.audit("turning_movement_created", None, study_id=cursor.lastrowid, periods=len(cleaned), kind=kind)
        db().commit()
    except Exception:
        db().rollback()
        raise
    return cursor.lastrowid


def _require_study(study_id):
    study = get_study(study_id)
    if not study:
        raise StudyError("This study does not exist.")
    return study


def update_study(study_id, actor_id, actor_is_admin, title=None, periods=None, turn_classes=None, legs=None,
                 study_date=None, change_date=False):
    """Change a study's inputs and recompute every estimate.

    Admins can edit anything that is not Completed; an admin edit moves a Pending study to Processing.
    The owner can edit only while it is Pending or Rejected (a Rejected study goes back to Pending).
    """
    study = _require_study(study_id)
    if study["status"] in LOCKED:
        raise StudyError("A completed study cannot be edited. Reopen it first.")
    if not actor_is_admin and not (study["user_id"] == actor_id and study["status"] in EDITABLE_BY_OWNER):
        raise StudyError("This study can no longer be edited.")
    new_title = _text(title, "The title", MAX_TITLE) if title is not None else study["title"]
    kind = study["kind"]
    new_legs = _clean_legs(legs if legs is not None else study["legs"], kind)
    new_classes = _clean_turn_classes(turn_classes if turn_classes is not None else study["turn_classes"], kind)
    new_periods = _clean_periods(
        periods if periods is not None else [{"label": p["label"], "inflows": p["inflows"], "outflows": p["outflows"],
                                              "u_turns": p["u_turns"], "source": p["source"]} for p in study["periods"]],
        new_legs, new_classes, kind)
    new_date = _clean_date(study_date) if change_date else study["study_date"]
    if actor_is_admin:
        new_status = "Processing"            # an admin who touches it is working on it
    else:
        new_status = "Pending"               # the owner fixed a rejected study: back in the queue
    try:
        changed = db().execute(
            "UPDATE turning_movement_studies SET title=?,study_date=?,legs_json=?,classes_json=?,status=?,updated_at=? "
            "WHERE id=? AND status=?",
            (new_title, new_date, json.dumps(new_legs, ensure_ascii=False), json.dumps(new_classes), new_status,
             common_svc._timestamp_now(), study_id, study["status"])).rowcount
        if not changed:
            raise StudyError("The study changed while you were editing it. Reload and try again.")
        _write_periods(study_id, new_periods)
        audit_svc.audit("turning_movement_edited", None, study_id=study_id, by_admin=bool(actor_is_admin))
        db().commit()
    except Exception:
        db().rollback()
        raise


def _transition(study_id, allowed_from, set_clause, args, audit_action, **audit_details):
    placeholders = ",".join("?" for _ in allowed_from)
    changed = db().execute(
        f"UPDATE turning_movement_studies SET {set_clause} WHERE id=? AND status IN ({placeholders})",
        (*args, study_id, *allowed_from)).rowcount
    if not changed:
        db().rollback()
        raise StudyError("The study is no longer in a state where this can be done. Reload and check its status.")
    audit_svc.audit(audit_action, None, study_id=study_id, **audit_details)
    db().commit()


def approve_study(study_id, admin_id, reply=None, acknowledge_warnings=False):
    """Release the results to the client. Warnings must be acknowledged explicitly."""
    study = _require_study(study_id)
    if study["status"] == "Completed":
        raise StudyError("This study has already been approved.")
    if not study["periods"] or any(not p["result"] for p in study["periods"]):
        raise StudyError("Every period needs a computed result before approval.")
    if study["warning_count"] and not acknowledge_warnings:
        raise StudyError(f"This study has {study['warning_count']} warning(s). Review them and confirm before approving.")
    now = common_svc._timestamp_now()
    reply = _text(reply, "The reply", 2000, required=False) or None
    _transition(study_id, ("Pending", "Processing", "Rejected"),
                "status='Completed',reviewed_by=?,reviewed_at=?,sent_at=?,reply=?,reply_at=?,updated_at=?",
                (admin_id, now, now, reply, now if reply else None, now),
                "turning_movement_approved", warnings=study["warning_count"])


def reject_study(study_id, admin_id, reply):
    reply = _text(reply, "The reason", 2000)
    now = common_svc._timestamp_now()
    _transition(study_id, ("Pending", "Processing"),
                "status='Rejected',reviewed_by=?,reviewed_at=?,reply=?,reply_at=?,updated_at=?",
                (admin_id, now, reply, now, now), "turning_movement_rejected")


def reopen_study(study_id, admin_id):
    """Take an approved study back for corrections: results are hidden from the client again."""
    now = common_svc._timestamp_now()
    _transition(study_id, ("Completed",), "status='Processing',sent_at=NULL,updated_at=?", (now,),
                "turning_movement_reopened", by=admin_id)


def delete_study(study_id):
    if not db().execute("SELECT 1 FROM turning_movement_studies WHERE id=?", (study_id,)).fetchone():
        raise StudyError("This study does not exist.")
    db().execute("DELETE FROM turning_movement_periods WHERE study_id=?", (study_id,))
    db().execute("DELETE FROM turning_movement_studies WHERE id=?", (study_id,))
    audit_svc.audit("turning_movement_deleted", None, study_id=study_id)
    db().commit()
