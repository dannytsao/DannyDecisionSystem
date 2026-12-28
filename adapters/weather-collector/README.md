# DDS Weather Collector (`adapters/weather-collector`)

Owner: Antigravity (building on PR #9 ChatGPT pilot)  
Scope: `adapters/weather-collector/**` only. No modifications to DDS Runtime, LINE Bot (`astro-bot`), Skills, or `main`.

## Architecture & Work Packages (Issue #10)

| WP | Module | Capability |
| --- | --- | --- |
| WP-01 | `cwa.py`, `config.py` | CWA API credential check (never exposes key values); authenticated `opendata.cwa.gov.tw` REST for station observations, including recent automatic station `O-A0001-001` and rolling historical automatic archive `C-B0024-002` (about 31 days). Station observation/backfill calls fail closed when `CWA_API_KEY` or `CWA_AUTHORIZATION` is absent; public S3 remains available only for non-station forecast fixtures. |
| WP-02 | `stations.py` | Target POI parameterization via private runtime config (`DDS_POI_CONFIG_PATH` or env vars; never commits private addresses); representative station ranking by Haversine distance, elevation delta, and sentinel-filtered variables. |
| WP-03 | `backfill.py` | Official CWA 31-day rolling archive backfill (`C-B0024-001` manned, `C-B0024-002` automatic) + non-intrusive CODiS status probe; marks publication delays (`MISSING_PUBLICATION_DELAY`) and sensor gaps explicitly. Never substitutes forecasts for observations. |
| WP-04 | `storage.py` | Append-only SQLite store (`WAL`, `synchronous=FULL`) with `BEFORE UPDATE`/`BEFORE DELETE` immutability triggers, content-hash deduplication, and full provenance (`issue_time`, `run_time`, `valid_time`, `acquired_at`, `payload_sha256`). |
| WP-05 | `satellite.py` | Official CWA satellite products (`O-B0028-003` Taiwan IR Color, `O-B0032-004` High-Res East Asia Enhanced IR) + companion `.json` `ObsTime`/`GeoInfo` metadata; preserves raw image bytes on disk, validates dimensions/integrity/entropy/freshness, and explicitly distinguishes observation metadata from unverified visual inference. |
| WP-06 | `reliability.py`, `app.py` | Freshness thresholds, CWA sentinel normalization (`-99`, `-998`, `-999`, `T`), schema range validation, bounded exponential retries, HTTP 429 `Retry-After` cooldowns, secret redaction, and 7-day Gate 2 reliability metrics (`/metrics/reliability`). |
| WP-07 | `backtest.py` | Strict pre-event forecast vs `OBSERVED` station pairing with hybrid location/station enforcement (`township:<geocode>:<town_name>` exact township matching; point forecasts `case:<case_id>:...` via explicit `location_station_map` or configurable `PointPairingPolicy`; `station:<station_id>` exact match; fail-closed on unmapped/missing/mismatched identifiers), MAE/bias/RMSE/coverage/decision hit-miss computation, explicit `N/A` when evidence is missing, and immutable decision preservation. |
| WP-08 | `decision.py` | `HOLD-DATA` gate on stale/missing obs or incomplete forecast coverage, inter-model spread & CWA-vs-NWP disagreement handling, calibration guard blocking model weight edits below 30 independent cases, and baseline vs guarded comparison suite. |

## Endpoints

- `GET /health` — process status, credential presence boolean (never key value), and SQLite table counts
- `GET /forecast` (and `GET /`) — full collection cycle (Open-Meteo GFS/ECMWF + CWA observations + CWA township forecast + satellite + guarded decision)
- `GET /observations` — latest CWA station observations & representative station selection
- `GET /satellite` — official CWA satellite metadata, quality checks, and explicit inference status
- `GET /image/cwa`, `GET /image/O-B0028-003`, `GET /image/O-B0032-004` — verified official CWA satellite bytes
- `GET /decision` — current WP-08 guarded decision (`GO` / `NO-GO` / `BORDERLINE` / `HOLD-DATA`)
- `GET /backtest` — reproducible backtest report for the configured case window
- `GET /metrics/reliability` — Gate 2 numerator/denominator & observed span metrics

Historical automatic archive endpoint note: authenticated requests use the CWA
REST datastore route `https://opendata.cwa.gov.tw/api/v1/rest/datastore/C-B0024-002`;
the public archive mirror is `https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Climate/C-B0024-002.json`.
The exact CWA `fileapi` versus `datastore` publication shape for C-B0024-002 has
not been live-verified offline; both supported parser envelopes are therefore
documented as unverified until an authenticated capture confirms the shape.

## WP-07 Hybrid Forecast-to-Station Pairing Policy

`backtest.py:run_backtest_report()` enforces fail-closed spatial/station pairing by `(case_id, valid_time, canonical_location_key, variable)`:

1. **CWA township forecasts** (`cwa_F-D0047-*`): derive and preserve canonical identity `township:<geocode>:<town_name>` and enforce `town == town_name` **per observation row/hour** (never resolving a single station-level town across hours). Unrelated townships and observation rows with missing or conflicting `town` are excluded.
2. **Point forecasts** (`case:<case_id>:...`, e.g., Open-Meteo target POI forecasts): require either:
   - an explicit `location_station_map` entry (`{location_key: [station_ids...]}`), **or**
   - an explicit `PointPairingPolicy(max_distance_km, max_abs_elevation_diff_m, allowed_station_roles)` evaluated against target coordinates/elevation and station metadata.
   `run_backtest_report()` never invents thresholds silently; when neither is passed, point forecasts fail closed with `0` paired stations.
3. **Direct station forecasts** (`station:<station_id>`): pair strictly with observations matching `station_id`.
4. **Fail-closed identifiers & diagnostic sanitization**: missing or mismatched `case_id`, missing/malformed `location_key`, missing `station_id`, missing station coordinates/elevation/role in threshold mode, or ambiguous multi-location matches for the same `(model, station_id)` are excluded and reported under `excluded_forecasts`, `excluded_observations`, and `models[*].excluded_stations`. Any coordinate-bearing, secret-bearing, or arbitrary unstructured `location_key` is redacted via `sanitize_location_key()` to a deterministic non-sensitive SHA-256 identity (`redacted_location:<hash>` or `case:<case_id>:redacted_<hash>`) across all diagnostics.
5. **Fallback reference station labeling (strictly opt-in)**: if future analysis passes explicit `FallbackStationReference(location_key, station_id, reference_type)` entries (allowed labels: `nearest_station_reference`, `township_station_reference`, `synoptic_archive_reference`), they are reported solely under `fallback_reference_by_station` and `fallback_reference_summary` with `is_fallback_reference: true`, `included_in_precision_metrics: false`, and `eligible_for_wp08_calibration: false`. Fallback references are never silently enabled, never merged into `by_station` / `total_paired_variable_samples`, never promote report `status` to `PASS`, and never enter WP-08 calibration.
6. **Strict `PASS` vs `PARTIAL` gating (`pass_gate`)**: `status == "PASS"` is emitted **only** when `expected_hours > 0` and **every** evaluated `(model, location)` has 100% pre-event forecast coverage (`pre_event_forecast_hours == expected_hours`), at least one matched precision station, and **every** matched precision station achieves 100% observation, paired-hour, and paired-variable-hour coverage (`observed_hours == paired_hours == paired_hours_with_variables == expected_hours`). Any partial forecast/observation coverage, multi-station split coverage, missing required paired hours, or missing variable pairs withholds `PASS`, emits `status == "PARTIAL"`, and records explicit per-scope diagnostics in `pass_gate.failure_reasons` and `missing_evidence_reasons`.

### Runtime Configuration (`config.py` / `app.py` / `cli.py`)

| Env Var | Default | Purpose |
| --- | --- | --- |
| `DDS_PAIRING_MAX_DISTANCE_KM` | `15.0` | Max horizontal distance (km) from target POI for point-forecast proxy pairing (matches WP-02 elevation-band distance criterion). |
| `DDS_PAIRING_MAX_ELEVATION_DIFF_M` | `300.0` | Max absolute elevation delta (m) from target POI for point-forecast proxy pairing (matches WP-02 `|delta_alt| <= 300m` criterion). |
| `DDS_PAIRING_ALLOWED_ROLES` | `primary_elevation_match,nearest_geographic_station,flanking_reference` | Comma-separated WP-02 station roles allowed for point-forecast threshold pairing (`synoptic_archive_reference` 30–51 km distant stations are excluded by default). |
| `DDS_PAIRING_LOCATION_STATION_MAP` | *(unset)* | Optional JSON object mapping exact `location_key` to an explicit list of allowed `station_id`s (takes precedence for mapped keys). |
| `DDS_TEMPERATURE_LAPSE_RATE_C_PER_KM` | `6.5` | Temperature correction from station elevation to target elevation; 6.5°C/km follows the ICAO standard atmosphere and is configurable for validated alternatives. |

## Running Locally & Testing

### 預判驗證迴圈

`cases_cli.py create "拉拉山巴陵鐵塔" 2026-12-27 --gazetteer evidence/places.example.json --stations stations.json --data-dir data` 會以離線地名表解析座標並填入代表站、`expected_pairings`、`expected_hours` 與一致的 township key；桃園案件使用 `F-D0047-007`（week）資料集。目標夜間請每小時執行 `cases_cli.py capture CASE --data-dir data`，它只抓 `O-A0001-001`、只存 spec 的代表站，並在 `cases/CASE/observations.jsonl` 以 `station_id + obs_time` 去重。需要 `CWA_API_KEY`（或相容的 `CWA_AUTHORIZATION`）；缺少金鑰會 fail closed。時窗外是 exit 0 no-op，時窗結束後不會事後補抓，缺口會保留在輸出中。可用 launchd 每小時觸發該命令（ProgramArguments 指向 `python3`、`cases_cli.py`、`capture`、`CASE`、`--data-dir`），只需安裝到排程器，不在此 repo 自動安裝。

實測限制：`C-B0024-002` REST 回 404；下載到的 `S0001` 存檔只有 31 個有人站、約一年範圍，沒有 `C0C800` 等自動站。`O-A0001-001` 只回最新一筆，因此自動站觀測必須在目標夜間即時 capture；不能依賴事後補抓。REST records 若沒有明示 issue time，parser 會保留 `None`（fixture 可驗證）；這不影響以 station `obs_time` 去重。

`evidence/stations.example.json` 來自 CWA `O-A0001-001` 公開觀測（擷取日期 2026-12-28），包含 C0C800、CAC040、C0UB60、C0UA10、C0UA30 及其權威 TownCode；它不是捏造測站。

窗口結束後可用 `cases_cli.py compare CASE --observations evidence/prejudgment_observations_fixture.json` 執行離線比對，再用 `review` 產生固定九段 JSON/Markdown 檢討。若 forecast rows 帶有 WP-07 的 case/model/location/valid_time 欄位，compare 會保留 `run_backtest_report` 的嚴格配對報告；缺觀測或預報時回 `INCOMPLETE`，絕不以預報代替觀測。雲量沒有可配對的官方測站真值，評分一律 `N/A`，可另存使用者結果做事後補評。

評分使用容忍範圍與加權規則；雲量方案 A 永遠標 `N/A`，不進官方評分分母，只有降雨、風速、溫度、濕度四變數正規化計分。不足 30 個獨立、準時、完整案例時聚合狀態固定為 `INSUFFICIENT_CASES`，不宣稱達標，亦不自動改權重。檢討報告固定九段並可輸出 JSON/Markdown。

本機排程可使用 `launchd/com.dds.weather-cases.tick.plist.example`（請改成絕對路徑）。備份工具目前只有 `cases_cli.py export`，輸出含雜湊的完整包；私有 repo 定期備份介面尚未接線，尚未使用 token 或網路寫入。Render 免費層的檔案系統會在重啟、部署或休眠喚醒後遺失，因此不能保證七天保存；需本機常駐、持久碟或日後經偉偉核准的備份接線。

```bash
# Run unit, integration, redaction, and restart-persistence tests
python3 -m unittest discover -s adapters/weather-collector/tests -v

# Capture fresh redacted live evidence artifacts (WP-01/02/03/05/07/08)
python3 adapters/weather-collector/cli.py

# Start HTTP server
python3 adapters/weather-collector/app.py
```

## Privacy & Deployment Notes

- **Secrets & Private Data**: Configure `CWA_API_KEY` (required for station observations and historical backfill; `CWA_AUTHORIZATION` is the supported alternate env name) and `DDS_POI_CONFIG_PATH` (optional private local JSON) via environment variables. Never commit secrets, raw logs, or private POI/itinerary details. Station observation uses recent `O-A0001-001`; historical automatic observations use `C-B0024-002`, whose official archive is a rolling approximately 31-day dataset. Missing credentials produce a non-zero error naming the missing env variables; there is no silent empty-data or alternate-source downgrade.
- **Render Free-Tier Persistence Constraint**: Local/container process-restart persistence is verified via SQLite (`WAL` + `synchronous=FULL`). However, **Render's free web service filesystem is ephemeral across redeploys/sleep restarts**. Achieving production persistence across Render redeploys requires Product Owner approval of either (a) a zero-cost external persistent database/storage tier (e.g., Turso/Neon/Supabase/Cloudflare D1) or (b) a paid Render Persistent Disk. No paid resource has been provisioned.
