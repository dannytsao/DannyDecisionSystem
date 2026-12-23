# 預判評分定義

逐小時以 valid_time 與 location/station identity 配對計算 MAE 與 bias；CWA 哨兵值、NaN、inf 會排除。雲量依方案 A 永遠不進官方分數，標 `N/A`；其餘降水、風速、溫度、濕度四變數以正規化後 100% 作分母，覆蓋率低於 0.70 標記 `INCOMPLETE`。檢討中的 weighted penalty 使用這四變數正規化權重排序。單變數容忍範圍內得 100，超出後線性下降，`3×tol` 得 0。`LATE_CATCHUP` 可產生分數但永遠不列入準時目標聚合；只計 ON_TIME 且 COMPLETE、同地點相隔至少 72 小時的獨立案例，聚合少於 30 固定 `INSUFFICIENT_CASES`。
