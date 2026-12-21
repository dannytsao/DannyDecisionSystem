from __future__ import annotations
import json
from decision import CalibrationRequest, evaluate_calibration_guard
from scoring import aggregate_scores, decision_outcome

SECTIONS=["案例摘要","分數表","誤差明細","錯最多的變數","模型比較","決策對錯","資料品質與缺口","改善建議","校準狀態"]

class CalibrationAdvisor:
    def advise(self, records):
        count=aggregate_scores(records)["independent_case_count"]
        guard=evaluate_calibration_guard(CalibrationRequest(count,{"gfs_seamless":.5,"ecmwf_ifs025":.5},"prejudgment review"))
        return {"independent_case_count":count,"weights_changed":False,"status":guard["status"],"guard":guard}

def build_review(case, scores, *, outcomes=None, model_reports=None):
    outcomes=outcomes or {}; score_rows=scores if isinstance(scores,list) else [scores]
    errors=[]
    for row in score_rows:
        for var, detail in (row.get("variables") or {}).items(): errors.append({"variable":var,"mae":detail.get("mae"),"bias":detail.get("bias"),"weighted_penalty":(100-detail.get("score",0))})
    errors.sort(key=lambda x:x["weighted_penalty"],reverse=True)
    decisions=[]
    for row in score_rows:
        d=row.get("decision_class") or row.get("decision",{}).get("decision_class"); o=row.get("verified_outcome") or outcomes.get(row.get("snapshot_id")); decisions.append({"snapshot_id":row.get("snapshot_id"),"decision_class":d,"verified_outcome":o,"result":decision_outcome(d,o)})
    calibration=CalibrationAdvisor().advise(score_rows)
    report={"case_id":case.get("case_id"),"summary":{"window_start":case.get("window_start"),"window_end":case.get("window_end")},"scores":score_rows,"error_details":errors,"worst_variables":errors[:5],"model_comparison":model_reports or {"GFS":"N/A","ECMWF":"N/A","CWA":"N/A"},"decision_outcomes":decisions,"data_gaps":[r.get("status") for r in score_rows if r.get("status")!="COMPLETE"],"improvement_suggestions":["增加完整且準時案例後再評估權重"],"calibration":calibration,"sections":SECTIONS}
    fields={'案例摘要':'summary','分數表':'scores','誤差明細':'error_details','錯最多的變數':'worst_variables','模型比較':'model_comparison','決策對錯':'decision_outcomes','資料品質與缺口':'data_gaps','改善建議':'improvement_suggestions','校準狀態':'calibration'}
    report["markdown"]="\n".join([f"# 檢討報告: {report['case_id']}"]+[f"## {s}\n{json.dumps(report.get(fields[s],{}),ensure_ascii=False)}" for s in SECTIONS])
    return report
