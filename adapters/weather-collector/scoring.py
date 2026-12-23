from __future__ import annotations
import math
from datetime import date

SCORED_VARIABLES = ("precipitation_mm", "wind_speed_ms", "temperature_c", "relative_humidity_pct")
TOLERANCES = {"cloud_cover_pct": 20.0, "precipitation_mm": .5, "wind_speed_ms": 1.5, "temperature_c": 2.0, "relative_humidity_pct": 10.0}
WEIGHTS = {"cloud_cover_pct": .35, "precipitation_mm": .25, "wind_speed_ms": .15, "temperature_c": .10, "relative_humidity_pct": .15}

def _number(value):
    if value is None or isinstance(value, bool): return None
    try:
        x = float(value)
        return x if math.isfinite(x) and x > -90 else None
    except (TypeError, ValueError): return None

def variable_score(mae, tol):
    if mae is None: return None
    if mae <= tol: return 100.0
    return max(0.0, 100 * (1 - (mae - tol) / (2 * tol)))

def _key(row): return (row.get("valid_time") or row.get("time"), row.get("station_id") or row.get("location_key"))
def _aligned(forecast, observed):
    fk, ok = [_key(x) for x in forecast], [_key(x) for x in observed]
    if any(k[0] is not None for k in fk + ok):
        om = {k: i for i, k in enumerate(ok) if k[0] is not None}
        return [(f, observed[om[k]]) for f, k in zip(forecast, fk) if k in om]
    return list(zip(forecast, observed)) if len(forecast) == len(observed) == 1 else []

def score_pairs(forecast, observed, *, weights=None, tolerances=None, timeliness="ON_TIME", cloud_outcome=None):
    weights, tolerances = dict(weights or WEIGHTS), dict(tolerances or TOLERANCES)
    pairs, by, un = _aligned(forecast, observed), {}, []
    for var in SCORED_VARIABLES:
        vals = [(_number((f.get("variables") or {}).get(var)), _number((o.get("variables") or {}).get(var))) for f, o in pairs]
        vals = [x for x in vals if x[0] is not None and x[1] is not None]
        if not vals: un.append(var); continue
        errs = [a - b for a, b in vals]; mae = sum(abs(x) for x in errs) / len(errs)
        by[var] = {"mae": mae, "bias": sum(errs) / len(errs), "score": variable_score(mae, tolerances[var]), "n_paired": len(vals)}
    coverage = sum(weights.get(v, 0) for v in by) / sum(weights.get(v, 0) for v in SCORED_VARIABLES) if weights else 0
    total = sum(weights.get(v, 0) * by[v]["score"] for v in by) / sum(weights.get(v, 0) for v in by) if by else None
    return {"score": total, "variables": by, "unscored_variables": un + ["cloud_cover_pct"], "cloud_cover": {"status": "N/A", "source": None if cloud_outcome is None else "USER_OUTCOME", "value": cloud_outcome}, "weight_coverage": coverage, "status": "COMPLETE" if by and coverage >= .70 else "INCOMPLETE", "timeliness": timeliness, "paired_rows": len(pairs)}

def decision_outcome(decision_class, verified_outcome):
    if not verified_outcome: return "UNVERIFIED"
    if decision_class == "HOLD": return "HELD"
    return "HIT" if ((decision_class == "GO" and verified_outcome == "FAVORABLE") or (decision_class == "NO-GO" and verified_outcome == "UNFAVORABLE")) else "MISS"

def aggregate_scores(records):
    valid = [r for r in records if r.get("timeliness") == "ON_TIME" and r.get("status") == "COMPLETE"]
    by_case = {}
    for r in valid: by_case.setdefault(r.get("case_id"), r)
    independent = []
    def place_of(row): return row.get("place_key") or row.get("town")
    for r in sorted(by_case.values(), key=lambda x: str(x.get("target_date", ""))):
        d, place = r.get("target_date"), place_of(r)
        comparable = [x for x in independent if x.get("target_date") and place is not None and place_of(x) == place]
        if d is None or all(abs((date.fromisoformat(str(d)) - date.fromisoformat(str(x.get("target_date")))).days) >= 3 for x in comparable): independent.append(r)
    buckets = {s: sum(1 for r in independent if r.get("slot") == s) for s in ("D-7", "D-3", "D-0")}; count = len(independent)
    return {"records": len(records), "independent_case_count": count, "buckets": buckets, "status": "INSUFFICIENT_CASES" if count < 30 else "READY", "target_met": False if count < 30 else None}
