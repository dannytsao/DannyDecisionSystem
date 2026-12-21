from __future__ import annotations
import json
from scoring import aggregate_scores
def build_review(case, scores, *, outcomes=None):
    outcomes=outcomes or {}; sections=["案例摘要","分數表","誤差明細","錯最多的變數","模型比較","決策對錯","資料品質與缺口","改善建議","校準狀態"]
    report={"case_id":case.get("case_id"),"summary":{"window_start":case.get("window_start"),"window_end":case.get("window_end")},"scores":scores,"outcomes":outcomes,"calibration":{"independent_case_count":0,"threshold":30,"weights_changed":False,"status":"BLOCKED_INSUFFICIENT_EVIDENCE"},"sections":sections}
    md="\n".join([f"# 檢討報告: {report['case_id']}",*[f"## {x}" for x in sections],"\n```json",json.dumps(report,ensure_ascii=False,sort_keys=True,indent=2),"```"]); report["markdown"]=md; return report
class CalibrationAdvisor:
    def advise(self, records):
        count=len({r.get("case_id") for r in records if r.get("status")=="COMPLETE"})
        return {"independent_case_count":count,"weights_changed":False,"status":"BLOCKED_INSUFFICIENT_EVIDENCE" if count<30 else "ELIGIBLE_REQUIRES_OWNER_APPROVAL"}
