# 本機營運

使用 `cases_cli.py create --data-dir DATA --stations stations.json` 建案、`tick` 迭代 DATA 下全部案例、`compare` 執行窗口後比對、`review` 產生九段報告、`export` 匯出含雜湊的完整包。每次 tick 先驗證 spec、快照與 ledger 完整性；偵測異常即 `INTEGRITY_FAIL`，且會跳過已有 `SNAPSHOT_MISSED` 的時點。launchd 範例使用絕對路徑，每 30 分鐘執行一次；本機電腦需保持開機並自行提供取數 callback。Render 免費層會休眠且檔案系統非持久，故不能當作七天快照儲存。私有 repo 備份僅保留可替換介面與手動匯出，尚未接 token 或遠端寫入。
