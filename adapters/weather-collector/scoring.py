from __future__ import annotations
import math
TOLERANCES={"cloud_cover_pct":20.0,"precipitation_mm":0.5,"wind_speed_ms":1.5,"temperature_c":2.0,"relative_humidity_pct":10.0}
WEIGHTS={"cloud_cover_pct":.35,"precipitation_mm":.25,"wind_speed_ms":.15,"temperature_c":.10,"relative_humidity_pct":.15}
def variable_score(mae,tol):
    if mae is None:return None
    return 100.0 if mae<=tol else max(0.0,100*(1-(mae-tol)/(2*tol)))
def score_pairs(forecast: list[dict], observed: list[dict], *, weights=None, tolerances=None, timeliness="ON_TIME"):
    weights=weights or WEIGHTS; tolerances=tolerances or TOLERANCES; by={}; un=[]
    for var,tol in tolerances.items():
        pairs=[(f.get("variables",{}).get(var),o.get("variables",{}).get(var)) for f,o in zip(forecast,observed) if f.get("variables",{}).get(var) is not None and o.get("variables",{}).get(var) is not None]
        if not pairs: un.append(var); continue
        errs=[a-b for a,b in pairs]; mae=sum(abs(x) for x in errs)/len(errs); by[var]={"mae":mae,"bias":sum(errs)/len(errs),"score":variable_score(mae,tol),"n_paired":len(pairs)}
    coverage=sum(weights[v] for v in by)/sum(weights.values()) if weights else 0
    total=sum(weights[v]*by[v]["score"] for v in by)/sum(weights[v] for v in by) if by else None
    return {"score":total,"variables":by,"unscored_variables":un,"weight_coverage":coverage,"status":"COMPLETE" if by and coverage>=.70 else "INCOMPLETE","timeliness":timeliness}
def aggregate_scores(records):
    on=[r for r in records if r.get("timeliness")=="ON_TIME"]; return {"records":len(records),"independent_case_count":len({r.get("case_id") for r in on}),"status":"INSUFFICIENT_CASES" if len({r.get('case_id') for r in on})<30 else "READY"}
