# DDS 預判驗證迴圈：規劃文件（建案 → 快照 → 比對 → 檢討）

狀態：**僅規劃，尚無實作程式碼**。範圍：`adapters/weather-collector/**`。
基準：`origin/main` @ `c49a6ec`（#11、#12 已合併）。現有測試 46 個全過
（`python3 -m unittest discover -s adapters/weather-collector/tests -t adapters/weather-collector`）。
Owner 決策權在偉偉：合併、部署、Render 設定、環境變數、付費或新授權都不在本規劃內自行拍板。

---

## 0. 結論摘要

1. 現況是「單一案例寫死」：POI、窗口、CWA 縣市資料集、預期配對都綁在 `config.py` 預設值與 `app.py` 的 `F-D0047-013`（苗栗縣）。要做通用建案，新增「案例層」，**不改動**既有 `/health /forecast /decision /backtest …` 的行為。
2. 可重用既有邏輯：WP-02 `select_representative_stations`、WP-07 `run_backtest_report`（配對）、WP-08 `guarded_decision` 與 `evaluate_calibration_guard`、WP-03 `run_backfill`、`CWAClient`。`backtest.py`、`stations.py`、`decision.py` 計畫零修改。
3. **最大風險：Render 免費層無法可靠撐完 7 天迴圈。** 檔案系統暫時、15 分鐘無流量就休眠，休眠中不會觸發，重啟後本機檔案消失。預設「本機檔案＋可替換 storage 介面」只能在本機或有持久碟時成立。持久化選項見 §8，需偉偉決定。
4. **第二大風險：雲量沒有可配對的實測來源。** WP-07 的可配對變數只有溫度、濕度、風速、降水（`PAIRABLE_NUMERIC_VARS`），CWA 測站觀測沒有雲量。雲量評分的真值來源需偉偉決定（§8 D3）。在決定前，雲量評分一律標 `N/A`，不偽造。
5. 範例案例「拉拉山巴陵鐵塔 2026-12-27」：窗口開始 12-27 20:00，7 天前時點 12-20 20:00 **已經過去**（今天 2026-12-21），所以這案的 7 天前快照只能是「補抓（LATE）」並如實標記，正好是 catch-up 的第一個真實驗證。
6. 準確度目標（7 天前 ≥60、3 天前 ≥80、當天 ≥95）只當「目標值」。報告可寫 `target_met` 於單案，但**聚合宣稱需 ≥30 個獨立、準時、已驗證案例**；未滿一律 `INSUFFICIENT_CASES`，不寫達標。

---

## 1. 現況盤點（已讀檔案與重用點）

| 既有元件 | 位置 | 本任務如何用 | 是否修改 |
| --- | --- | --- | --- |
| `TargetLocation`、`load_config` | `config.py` | 每個案例自建 `TargetLocation`，不經環境變數 | 不改 |
| `select_representative_stations(target, observations)` | `stations.py` | 建案選站；觀測清單來自 `CWAClient.fetch_station_observations` | 不改 |
| `run_backtest_report(...)` | `backtest.py` | 比對配對（case_id、valid_time、location_key、變數）；`PointPairingPolicy` 規則 | 不改 |
| `guarded_decision`、`evaluate_calibration_guard`、`MIN_CALIBRATION_CASES=30` | `decision.py` | 快照內決策；校準門檻 | 不改 |
| `run_backfill`（C-B0024-001/002） | `backfill.py` | 事後取實際觀測 | 不改 |
| `CWAClient.fetch_dataset_json / fetch_township_forecast` | `cwa.py` | 取 CWA 鄉鎮預報；S3 路徑表只有 `F-D0047-013/015` | **小改**：S3 路徑表需擴充縣市資料集（見風險 R3） |
| `AppendOnlyStore` | `storage.py` | 既有 SQLite 證據庫維持原樣 | 不改 |
| HTTP handler、`WeatherCollectorService` | `app.py` | 新增 `/cases*` 路由；背景排程迴圈掛上 tick | **小改**（只加路由與 tick，不動既有路由） |

寫死點（要繞開，不是修改）：`config.py:20-36`（預設模型、配對、窗口）、`app.py:101`（`forecast_days: 7`，7 天前時點需要更長）、`app.py:336-393`（CWA 資料集 `F-D0047-013`）。

---

## 2. 模組切分（新增檔案，皆在 `adapters/weather-collector/`）

| 模組 | 職責 | 依賴 |
| --- | --- | --- |
| `geo.py` | 地名解析：`GeoResolver` 介面、`GazetteerResolver`（使用者提供的 JSON 地名表）、`NominatimResolver`（線上，可注入 `urlopen_fn`）、`ElevationProvider`（Open-Meteo Elevation）、`resolve_place()`；解析不到或歧義就丟 `GeoResolutionError`，**不猜** | `reliability.fetch_with_retry` |
| `cases.py` | `CaseSpec`、建案流程 `create_case(place, date, ...)`、案例 ID 規則、代表站選擇（呼叫 WP-02）、CWA 資料集對照 | `geo`、`stations`、`cwa` |
| `snapshots.py` | 快照資料模型、`content_hash`、`SnapshotStore` 介面、`FileSnapshotStore`、事件帳本（ledger）、完整性驗證 | `reliability.compute_content_hash` |
| `scheduler.py` | `due_slots()`、`tick(now, clock)`：到期判斷、補抓、MISSED 墓碑、比對觸發。純函式為主，時鐘可注入 | `cases`、`snapshots`、`app` 的取數函式 |
| `capture.py` | 單一時點的取數與組快照：Open-Meteo（GFS、ECMWF）、CWA 鄉鎮預報、`guarded_decision`；`forecast_days` 依領先時間動態決定 | `app.WeatherCollectorService` 的取數方法（以參數化呼叫，不依賴全域 config） |
| `scoring.py` | 0–100 評分：每變數、加權、領先時間桶、決策對錯（另計） | `backtest.run_backtest_report` 的輸出 |
| `review.py` | 固定格式檢討報告、模型比較、改善建議、`CalibrationAdvisor`（未滿 30 只建議） | `scoring`、`decision.evaluate_calibration_guard` |
| `cases_cli.py` | 本機 CLI：`create / show / tick / compare / review / export`（離線可用） | 以上全部 |
| `docs/` | 本規劃、評分定義、營運與限制 | |
| `evidence/` | 離線 fixture 產出的可重現證據（不含真實座標） | |

`app.py` 新路由（既有路由保持原狀）：
`POST /cases`、`GET /cases`、`GET /cases/{id}`、`GET /cases/{id}/snapshots`、`GET /cases/{id}/score`、`GET /cases/{id}/review`、`POST /cases/{id}/outcome`、`POST /cases/tick`、`GET /cases/{id}/export`。
寫入類路由預設**停用**，需 `DDS_ADMIN_TOKEN`（新環境變數，見 §8 D6）。

---

## 3. 資料模型

### 3.1 CaseSpec（建案後固定，寫入帳本）

```
case_id            DDS-PJ-<YYYYMMDD>-<place_hash6>      # 由地名與日期決定，可重現
place_query        "拉拉山巴陵鐵塔"                       # 原始輸入
target_date        2026-12-27
window_start/end   預設 target_date 20:00 → 次日 05:00 (+08:00)   # 與 BT-0001 同型，可在建案時覆寫並記錄
resolved:
  latitude, longitude, elevation_m
  county, town, township_geocode        # 鄉鎮必須存在於 CWA 鄉鎮預報資料集，否則建案失敗
  geo_source { resolver, query_url_redacted, retrieved_at, raw_sha256, license_note }
  elevation_source { provider, dem, retrieved_at }
  confidence: "EXACT" | "AMBIGUOUS_REJECTED"   # AMBIGUOUS 直接報錯，不入庫
representative_stations: WP-02 selected_stations（含 role、distance_km、elevation_diff_m）
cwa_datasets { short: <3天資料集>, week: <1週資料集>, county_resolution: ... }
expected_models, expected_location_keys, expected_pairings   # 每案自建，不用 config 預設
schedule: [ {slot:"D-7", lead_h:168}, {slot:"D-3", lead_h:72}, {slot:"D-0", lead_h:8} ]
spec_hash          # 上列內容的 sha256
```

座標屬私人資料：`GET` 回應與證據檔只輸出四捨五入座標（沿用 `TargetLocation.public_metadata()` 規則）；完整座標只存在案例檔。

### 3.2 Snapshot（不可變）

```
snapshot_id        <case_id>:<slot>
slot               D-7 | D-3 | D-0
nominal_due_at     window_start - lead_h
captured_at        實際抓取時間（UTC，來自注入時鐘）
timeliness         ON_TIME | LATE_CATCHUP          # 另有 MISSED 墓碑，見 §4
lateness_seconds   captured_at - nominal_due_at
actual_lead_hours  window_start - captured_at      # 補抓時如實記錄，不得寫成名義值
variables (視窗彙總 + 逐小時序列):
  cloud_cover_pct, precipitation_mm, wind_speed_ms, temperature_c, relative_humidity_pct
  per_model: gfs_seamless / ecmwf_ifs025 / cwa_<dataset>   # 模型各自一份，CWA 無雲量與降雨量（只有天氣文字與降雨機率），欄位為 null 並註明
  ensemble: 以 DEFAULT_WEIGHTS 對有效模型加權
decision { policy_version, decision, decision_class, confidence, rationale }
   decision_class: GO | HOLD | NO-GO     # HOLD = guarded_decision 的 HOLD-DATA 與 BORDERLINE
data_quality { coverage_ratio, missing_variables[], stale_models[], hold_reasons[] }
provenance { urls_redacted, payload_sha256 per source, spec_hash }
content_hash       sha256(canonical JSON of 上述所有欄位，不含本欄)
```

### 3.3 Ledger（每案一份，附加式，雜湊鏈）

事件：`CASE_CREATED / SNAPSHOT_STORED(hash) / SNAPSHOT_MISSED / OBSERVATIONS_FETCHED / SCORED / OUTCOME_RECORDED / REVIEW_GENERATED`。
每筆含 `prev_event_hash`，用於偵測中途刪檔或竄改；`SNAPSHOT_STORED` 記錄對應檔案雜湊，檔案被換內容或被刪除時 `verify_case()` 回報 `INTEGRITY_FAIL`。

### 3.4 Score 與 Review

`ScoreRecord`：每個快照一份，含各變數誤差（MAE、bias）、各變數分數、權重、缺資料清單、總分、`status`（`COMPLETE | INCOMPLETE | N/A`）。
`ReviewReport`：固定段落，見 §7。

---

## 4. 排程、補抓與儲存設計

### 4.1 時點定義

以 `window_start` 為基準：D-7 = −168h、D-3 = −72h、D-0 = −8h（目標日中午 12:00 TST）。數值為常數，可在建案時記錄但不可事後改。

### 4.2 tick 演算法（純函式，時鐘可注入）

`tick(now)` 對每個進行中案例：

1. 載入並驗證帳本與既有快照（雜湊不符先停並標 `INTEGRITY_FAIL`，不繼續寫入）。
2. 對每個尚無快照也無墓碑的 slot，若 `now >= nominal_due_at`：
   - `now - due <= on_time_grace`（預設 60 分鐘，需大於重新整理週期 30 分鐘）→ `ON_TIME`。
   - 超過 grace 但 `now < 下一個 slot 的 due`（D-0 則為 `now < window_start`）→ **`LATE_CATCHUP`**，快照照常抓「現在」的預報，並寫入 `lateness_seconds` 與 `actual_lead_hours`。不得改寫成名義時點。
   - 否則 → 寫入 **`SNAPSHOT_MISSED` 墓碑**（無預報內容，不計分、不補假資料）。
3. 抓取失敗（網路或上游）：不寫快照，記錄失敗事件，下一輪 tick 重試；重試期間若跨過 slot 上限，同上轉 LATE 或 MISSED。
4. `now > window_end + 發布延遲` 且尚未比對 → 觸發比對（§5）。

冪等：同一 slot 不會寫兩次（`put_if_absent` 失敗即視為已存在）。多執行緒以檔案鎖與 `O_EXCL` 保證。

### 4.3 觸發來源

1. 服務啟動時立即 tick 一次（醒來後補抓）。
2. 既有 `_refresh_loop` 週期呼叫 tick（沿用現有 30 分鐘迴圈模式）。
3. 本機 CLI `cases_cli.py tick`（可交給 launchd/cron）。
4. `POST /cases/tick`（需 token）。

**限制**：Render 免費層休眠時沒有任何東西會喚醒服務。要在休眠時準時觸發，需要外部喚醒者（外部 cron、UptimeRobot、GitHub Actions cron 等），那是新外部服務或新授權，**不自行接**，列為選項（§8 D2）。沒有外部喚醒者時，行為是：任何請求喚醒服務 → 啟動 tick → 以 LATE_CATCHUP 或 MISSED 如實記錄。

### 4.4 儲存介面

```
class SnapshotStore(Protocol):
    put_if_absent(snapshot) -> PutResult        # 已存在則拒絕，不覆寫
    get(snapshot_id) -> Snapshot                 # 讀取時重算 content_hash，不符丟 IntegrityError
    list(case_id) -> list[SnapshotRef]
    append_event(case_id, event) -> None         # 帳本，附加式
    read_events(case_id) -> list[Event]
```

預設 `FileSnapshotStore`：`$DDS_DATA_DIR/cases/<case_id>/{spec.json, snapshots/<slot>.json, ledger.jsonl}`。`O_EXCL` 建檔、寫完 `chmod 0444`、讀取驗雜湊。檔案權限只是防誤改，真正的完整性檢查是雜湊與帳本鏈。可換實作：GitHub 私有 repo、外部 DB 等，都只需實作這個介面。

**Render 免費層下的限制（必須寫進 README 與 PR）**：
- 檔案系統在重啟、重新部署、休眠喚醒後都會回到映像初始狀態，`data/` 下的案例、快照、帳本全部消失。
- 所以「本機檔案儲存」在 Render 免費層**不能**滿足 7 天保存。它適用於：本機開發、測試、本機常駐、或掛了持久碟的環境。
- 緩解（不需新服務）：`GET /cases/{id}/export` 輸出含雜湊的完整包，供手動備份；`import` 時重新驗證雜湊。這降低但不消除遺失風險。

---

## 5. 實際比對與評分

### 5.1 取得實際觀測

窗口結束後延遲 `publication_delay`（預設 24 小時，待實測）才比對。來源：`run_backfill`（C-B0024-001 有人站；C-B0024-002 自動站，約 104 MB）。觀測寫入該案例自己的 SQLite（既有 `AppendOnlyStore` 實例，每案一個 db 檔），再呼叫 `run_backtest_report`。缺資料時回報 `MISSING_PUBLICATION_DELAY` 之類既有標記，**不以預報代替觀測**。

### 5.2 配對

快照轉成 forecast rows（`case_id`、`model`、`location_key`、`valid_time`、`acquired_at = captured_at`）餵給 `run_backtest_report`，沿用 WP-07 的失敗即關閉規則。另外加一個合成模型 `dds_ensemble`（以權重合成的逐小時序列，當作點預報）一起配對，這樣不必改 `backtest.py`。`expected_models`、`expected_location_keys`、`expected_pairings` 由案例自建，缺任何一項 `status` 不是 `PASS`，評分標 `INCOMPLETE`。

### 5.3 評分定義（提案值，D4 需偉偉確認）

每變數誤差用逐小時 MAE（與 WP-07 一致）。單變數分數：

```
score_v = 100                                     若 MAE_v <= tol_v
        = 100 * max(0, 1 - (MAE_v - tol_v) / (2 * tol_v))   若 MAE_v > tol_v   # 線性遞減，MAE = 3*tol 時為 0
總分 = Σ w_v * score_v / Σ w_v   （僅對有可用觀測的變數；被排除的變數與其權重一併回報）
```

| 變數 | 容忍 tol | 權重 w（提案，偏向天文攝影） | 觀測來源 |
| --- | --- | --- | --- |
| 雲量 cloud_cover_pct | 20 個百分點 | 0.35 | **目前無**（D3） |
| 降水 precipitation_mm | 0.5 mm/小時 | 0.25 | CWA 測站 |
| 風速 wind_speed_ms | 1.5 m/s | 0.15 | CWA 測站 |
| 溫度 temperature_c | 2.0 °C | 0.10 | CWA 測站 |
| 濕度 relative_humidity_pct | 10 個百分點 | 0.15 | CWA 測站 |

規則：
- 任一變數缺觀測 → 該變數 `N/A`，不以 0 或 100 補；總分以剩餘權重正規化，並在記錄中寫 `unscored_variables` 與 `weight_coverage`。`weight_coverage < 0.70`（沿用 `MIN_COVERAGE_RATIO`）→ 總分 `status=INCOMPLETE`，不得進入目標達標統計。
- 決策對錯**另外記**：`decision_class` 對照 `verified_outcome`（`FAVORABLE | UNFAVORABLE`，由使用者透過 `POST /cases/{id}/outcome` 或 CLI 提供）。沒有真值則 `UNVERIFIED`。HOLD 不計入對或錯，另列 `held`。沿用 `evaluate_decision_outcomes` 的語意。
- 領先時間桶：D-7、D-3、D-0 分別聚合。`LATE_CATCHUP` 快照照算分、單獨標示，但**不計入**目標達標聚合（避免用較短領先時間灌水）。
- 目標值（7 天前 60、3 天前 80、當天 95）：單案輸出 `target` 與 `target_met`；聚合輸出在 `N < 30` 時固定 `INSUFFICIENT_CASES`，不寫「達標」。

---

## 6. 地理解析（建案入口）

流程：`resolve_place(query)` → 候選清單 → 驗證 → `ResolvedPlace`。

1. 解析鏈（依序）：使用者提供的地名表 JSON（每筆必須有 `source` 欄位與座標，否則載入時拒絕）→ 線上地名服務。
2. 歧義處理：候選超過一個且彼此距離 > 2 km → 丟 `GeoResolutionError(AMBIGUOUS, candidates=[...])`，不選第一個。
3. 鄉鎮驗證：解析出的 `county/town` 必須存在於 CWA 鄉鎮預報資料集的 `LocationName` 清單，否則 `GeoResolutionError(TOWNSHIP_NOT_IN_CWA)`。
4. 海拔：由海拔服務取得；取不到就報錯，不使用預設值（現有 `DEFAULT_ELEVATION_M=750` 是 BT-0001 專用，不可沿用）。
5. 全部來源與回應雜湊寫進 `geo_source`，可稽核。
6. **專案不內建任何手寫座標。** 測試用 fixture 明確標 `FIXTURE_ONLY`，座標只用於離線測試，不當作真實位置。

驗收案例「拉拉山巴陵鐵塔 2026-12-27」：離線以 fixture（模擬地名服務回應、海拔回應、CWA 測站與鄉鎮清單）證明建案、解析結果與代表站選擇；真實網路解析標示 **未驗證**。

---

## 7. 檢討報告（固定格式）

固定標題與順序，機器可讀 JSON＋人讀 Markdown 兩版，同一份資料產生：

1. 案例摘要（case_id、地點公開精度、窗口、三個快照的 timeliness）
2. 分數表（每時點總分、各變數分數、MAE、bias、`weight_coverage`、目標與 `target_met`）
3. 誤差明細（逐變數逐模型 MAE、bias、n_paired）
4. 錯最多的變數（以「加權扣分」排序，非單看誤差大小）
5. 模型比較（GFS、ECMWF、CWA：只在各自有輸出的變數上比；CWA 無雲量與降水量，明載比較範圍）
6. 決策對錯（每時點 decision_class、真值、HIT/MISS/HELD/UNVERIFIED）
7. 資料品質與缺口（MISSED、LATE、缺觀測、`INCOMPLETE` 原因）
8. 改善建議（規則式產生，附依據欄位；只建議不執行）
9. 校準狀態（`independent_case_count / 30`；`BLOCKED_INSUFFICIENT_EVIDENCE` 時只列建議權重，`weights_changed=false`）

### 校準規則（WP-08）

- `CalibrationAdvisor` 永遠只輸出建議權重（反比於各模型加權 MAE）。
- 實際生效權重只讀 `calibration_state.json`，且只有 `evaluate_calibration_guard` 回 `allowed=True` **並且**有偉偉的核准記錄時才會被寫入；程式不提供自動套用路徑。
- 「獨立案例」定義（需 D5 確認）：`status=COMPLETE`、至少一個準時快照、同一地點的案例目標日期相隔 ≥ 72 小時、不同案例 ID。同一天氣系統內的相鄰日期不算獨立。
- 測試證明：29 個案例時呼叫校準 → `weights_changed=false` 且 `calibration_state.json` 內容與時間戳不變。

---

## 8. 需偉偉決定的事項（選項、好處、代價、建議）

**D1 地名與座標來源**

| 選項 | 好處 | 代價 |
| --- | --- | --- |
| A. 使用者自備地名表 JSON ＋ OSM Nominatim 線上備援 | 免金鑰、可立即離線測試；來源可稽核 | OSM 非官方；Nominatim 有使用條款與頻率限制；山區 POI 覆蓋度未驗證 |
| B. 國土測繪中心（NLSC）或 TGOS 地名服務 | 官方資料 | 可能需申請金鑰（新授權）；端點與條款我未驗證 |
| C. 下載官方地名／地標開放資料做本機離線表 | 官方、離線、可重現 | 檔案大小與格式未驗證；需一次性匯入工具 |

建議：**A 起步，C 作為正式來源**；B 若需金鑰則等偉偉申請。

**D2 7 天迴圈的持久化與喚醒（最重要）**

| 選項 | 好處 | 代價 |
| --- | --- | --- |
| O1. 只用本機檔案＋手動匯出 | 零成本、零新授權 | Render 免費層休眠或重啟就遺失；不能保證 7 天保存 |
| O2. 快照存到私有 GitHub repo（透過 GitHub API 寫入） | 免費、版本化、與現有 PR 流程一致、天然審計軌跡 | 需新的 fine-grained token（新授權）與 Render 環境變數；私有座標進入私有 repo；API 頻率限制 |
| O3. 免費外部資料庫（Turso、Neon、Supabase、Cloudflare D1 等） | 真正持久、可查詢 | 新帳號與新服務；憑證要設定；個資（座標）上雲 |
| O4. Render 持久碟 | 無新供應商 | 付費；可能需升級執行個體 |
| O5. 排程改在偉偉本機（launchd/cron 跑 `cases_cli.py tick`），Render 只當唯讀儀表板 | 零成本、本機磁碟持久、不需新授權 | 需電腦在觸發時點開機並連網；單點 |
| O6. 外部喚醒者（外部 cron 或 GitHub Actions cron 打 `POST /cases/tick`） | 解決休眠不觸發 | 新外部服務或新工作流程（`.github/` 在本任務範圍外）；仍需搭配 O2–O4 才能保存 |

建議：**O5 先跑第一個真實案例**（零授權），同步實作 storage 介面；正式上 Render 時選 **O2**（成本最低、可稽核），並搭配 O6 喚醒。這個選擇需偉偉核准後才接。

**D3 雲量真值來源**

| 選項 | 好處 | 代價 |
| --- | --- | --- |
| A. 使用者事後回報（`FAVORABLE/UNFAVORABLE` 或雲量等級） | 最貼近攝影結果；無新資料源 | 需人工；主觀 |
| B. 官方衛星雲圖（WP-05）推估 | 自動 | WP-05 明文「視覺推論未驗證」；方法需另行驗證 |
| C. 有人站目測雲量資料 | 官方 | 資料集與覆蓋度未驗證；夜間站點稀少 |
| D. 暫不評雲量，其餘 4 變數評分 | 誠實、可立即實作 | 總分不含最重要的變數 |

建議：**D＋A**（預設 D，使用者提供 A 時才補評）；B、C 另開研究任務驗證。

**D4 評分容忍範圍與權重**：§5.3 表格為提案值。選項：照提案、偏重雲量與降水、或全部等權。建議照提案先上線，累積案例後依 WP-08 規則再討論調整。

**D5「獨立案例」定義**：§7 提案（相隔 ≥72 小時、同地點）。選項：放寬到不同日期即可，或加上「不同地點」。建議照提案。

**D6 寫入端點的保護**：Render 服務是公開網址，`POST /cases` 會觸發外部 API 呼叫與寫入。選項：A. 新增 `DDS_ADMIN_TOKEN` 環境變數（需偉偉在 Render 設定）；B. 寫入端點預設停用，只能用本機 CLI；C. 不設保護（不建議）。建議：**預設走 B，偉偉要在 Render 開啟時再做 A**。本任務不會碰 Render 設定。

**D7 時點定義**：D-0 設為 −8 小時（目標日中午）。選項：目標日早上、或 −3 小時。建議維持 −8 小時，讓當天仍有時間決定。

**D8 比對在哪裡跑**：C-B0024-002 約 104 MB，在 Render 免費層（記憶體小）解析有 OOM 風險。選項：本機比對、串流解析、只用有人站。建議：**比對與檢討預設在本機 CLI 跑**，直到記憶體用量實測。

---

## 9. 風險清單

| # | 風險 | 影響 | 緩解 |
| --- | --- | --- | --- |
| R1 | Render 免費層檔案暫時、休眠不觸發 | 快照遺失、時點錯過 | §4 補抓與墓碑、匯出包、D2 選項；README 明講限制 |
| R2 | 雲量無觀測真值 | 最重要變數無法自動評分 | D3；缺資料標 N/A，不偽造 |
| R3 | CWA 鄉鎮預報資料集依縣市而異，現有 S3 路徑表只有 013/015（苗栗）；縣市與資料集編號對照我未驗證 | 非苗栗案例取不到 CWA 預報 | 建案時以資料集內 `LocationsName` 與鄉鎮清單驗證對照，找不到就報錯；對照表附驗證證據；實作階段需線上確認，離線只能用 fixture |
| R4 | CWA 預報無雲量、降水量（只有天氣文字與降雨機率），且 7 天資料集為 12 小時間隔 | 模型比較範圍受限、逐小時配對不齊 | 比較只限共同變數；時間粒度不同時以區間對齊並標註 |
| R5 | Open-Meteo `forecast_days: 7`（`app.py:101`）涵蓋不到 7 天前時點的目標日 | D-7 快照缺窗口 | `capture.py` 依領先時間動態設定（上限 16），並驗證窗口覆蓋率，不足則 `HOLD` |
| R6 | 地名解析歧義或山區 POI 找不到 | 建錯地點 | 歧義與找不到都報錯，附候選；不猜 |
| R7 | 觀測發布延遲、C-B0024 滾動 31 天 | 窗口後太久比對不到 | 比對在窗口後固定延遲執行；逾 31 天標 `OBSERVATION_EXPIRED` |
| R8 | C-B0024-002 約 104 MB 的記憶體壓力 | Render OOM | D8 |
| R9 | 補抓快照被當成準時快照灌高準確度 | 虛增 7 天前準確度 | `timeliness`、`actual_lead_hours` 寫入雜湊內容；目標聚合只算 ON_TIME；有專門測試 |
| R10 | 座標屬私人資料外洩 | 隱私 | 對外輸出四捨五入；證據檔只用 fixture；沿用 `sanitize_location_key` |
| R11 | 時區與夏令時間錯誤 | 窗口錯位 | 全程 UTC 儲存、台灣時區固定 +08:00，測試涵蓋 |
| R12 | 與 `main` 其他 PR 的檔案衝突 | 合併困難 | 只新增檔案；`app.py`、`cwa.py` 只做小幅加法 |
| R13 | 單機檔案鎖在多執行緒或多程序下的競態 | 重複或損毀快照 | `O_EXCL`、鎖檔、並發測試 |

---

## 10. 預計測試清單（全部離線：fixture、mock、假時鐘）

測試檔：`tests/test_geo_and_case_creation.py`、`test_snapshots_and_scheduler.py`、`test_scoring_and_review.py`、`test_calibration_guard.py`、`test_cases_http_and_regression.py`、`test_mutation_probes.py`。

**建案**
- 拉拉山巴陵鐵塔 fixture：解析座標、鄉鎮、海拔、代表站（斷言 role、distance、elevation_diff）。
- 解析不到 → `GeoResolutionError`；歧義 → 報錯並附候選；鄉鎮不在 CWA 清單 → 報錯；海拔取不到 → 報錯（不使用預設 750 m）。
- 建案不需要也不讀取任何 `DDS_POI_*` 環境變數（以清空環境變數執行驗證）。
- 地名表缺 `source` 欄位 → 拒絕載入。

**快照與排程（假時鐘）**
- 三時點準時：D-7、D-3、D-0 各產生一份且 `ON_TIME`。
- 休眠錯過 D-7 後醒來 → `LATE_CATCHUP`，`lateness_seconds`、`actual_lead_hours` 正確，且 `timeliness` 不被改寫。
- 跨過下一時點 → `SNAPSHOT_MISSED` 墓碑，不產生假快照。
- 冪等：同一 slot 重複 tick 不產生第二份。
- 不可變：對既有快照 `put` → 被拒；直接改檔內容後 `get` → `IntegrityError`；刪檔後 `verify_case` → `INTEGRITY_FAIL`；帳本鏈斷裂被偵測。
- 抓取失敗不寫半成品快照，下一輪重試。
- `forecast_days` 依領先時間設定，窗口覆蓋不足 → `HOLD`。
- 重啟（重新建立 service 與 store）後狀態一致。

**比對與評分**
- 用既有 `evidence/` 與新增 fixture：同輸入重複計算分數完全相同（可重現）。
- 誤差在容忍內得 100；剛超出得分遞減；`3×tol` 得 0；邊界值（等於 tol、等於 3×tol）。
- 加權平均手算對照；缺變數 → `N/A` 並正規化；`weight_coverage < 0.70` → `INCOMPLETE`。
- 完整性反向探針：缺觀測、缺預報模型、缺 expected pairing、全部觀測為哨兵值 → 不得回 `COMPLETE` 或高分；空輸入不得靜默通過。
- 決策對錯：HIT、MISS、HELD、UNVERIFIED 四種；無真值不得計入命中率。
- LATE 快照不計入目標達標聚合。

**檢討與校準**
- 報告段落順序固定（以標題清單斷言）；JSON 與 Markdown 內容一致。
- 錯最多變數、模型比較結果與手算一致；CWA 缺的變數明確標註。
- 29 案例：只有建議，`weights_changed=false`，`calibration_state.json` 不變；30 案例：`ELIGIBLE_REQUIRES_OWNER_APPROVAL`，仍不自動套用；無核准記錄寫入失敗。
- 非獨立案例（相隔 <72 小時）不計入 30。

**HTTP 與迴歸**
- `/health`、`/forecast`、`/decision`、`/observations`、`/satellite`、`/backtest`、`/metrics/reliability`、`/image/*`、HEAD 回應與修改前相同（以既有測試加上回應鍵集合快照比對）。
- 新路由：寫入端點未設 token 時回 403；設 token 後可建案；`GET /cases/{id}` 不洩漏精確座標。
- 既有 46 個測試全過。

**暫時破壞驗證（mutation probes）**：以 monkeypatch 注入下列破壞，斷言對應測試會失敗，結束後還原，並在 PR 留言貼輸出：
1. 讓 `put_if_absent` 允許覆寫。
2. 關閉讀取時的雜湊驗證。
3. 把 LATE 快照標成 `ON_TIME`。
4. 讓未滿 30 案例也能調整權重。
5. 選站改壞（排序反向或移除距離過濾）。
6. 地名解析找不到時回傳第一個候選或預設座標。
7. 缺觀測變數以 0 分補入。
8. 把 `weight_coverage` 門檻移除。

---

## 11. 預計實作順序（合併成少數幾次 patch）

1. **Patch A**：`geo.py`、`cases.py`、`snapshots.py` ＋ 對應測試與 fixture。
2. **Patch B**：`capture.py`、`scheduler.py`、`scoring.py`、`review.py`、`cases_cli.py` ＋ 測試。
3. **Patch C**：`app.py` 路由與 tick、`cwa.py` 資料集對照擴充、README、`docs/SCORING.md`、`docs/OPERATIONS.md`、`test_mutation_probes.py`、證據檔。
4. 測試與證據以單一指令串接只跑一次；失敗先讀輸出再修，修完才重跑。

### PR 交付表格格式（預留）

| 宣稱 | diff 行號 | 測試名 | 斷言行 |
| --- | --- | --- | --- |
| 例：快照寫入後不可修改 | `snapshots.py:Lxx-Lyy` | `test_...::test_put_existing_snapshot_rejected` | `test_snapshots_and_scheduler.py:Lnn` |

---

## 12. 明確不做（本任務界線）

- 不合併、不部署、不改 Render 設定、不新增或修改環境變數。
- 不接任何新外部服務、不使用付費資源、不申請新授權。
- 不宣稱準確度達標。
- 不修改 `backtest.py`、`stations.py`、`decision.py`；不碰 `astro-bot`、Runtime、Skills。
