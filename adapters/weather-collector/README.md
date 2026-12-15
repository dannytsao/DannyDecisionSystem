# DDS Weather Collector (`adapters/weather-collector`)

Owner: Antigravity (building on PR #9 ChatGPT pilot)  
Scope: `adapters/weather-collector/**` only. No modifications to DDS Runtime, LINE Bot (`astro-bot`), Skills, or `main`.

## Architecture & Work Packages (Issue #10)

| WP | Module | Capability |
| --- | --- | --- |
| WP-01 | `cwa.py`, `config.py` | CWA API credential check (never exposes key values); `opendata.cwa.gov.tw` REST primary when `CWA_API_KEY`/`CWA_AUTHORIZATION` is set, automatic fallback to official CWA public S3 OpenData (`O-A0001-001`, `O-A0003-001`, `F-D0047-013`, `F-D0047-015`). |
| WP-02 | `stations.py` | Target POI parameterization via private runtime config (`DDS_POI_CONFIG_PATH` or env vars; never commits private addresses); representative station ranking by Haversine distance, elevation delta, and sentinel-filtered variables. |
| WP-03 | `backfill.py` | Official CWA 31-day rolling archive backfill (`C-B0024-001` manned, `C-B0024-002` automatic) + non-intrusive CODiS status probe; marks publication delays (`MISSING_PUBLICATION_DELAY`) and sensor gaps explicitly. Never substitutes forecasts for observations. |
| WP-04 | `storage.py` | Append-only SQLite store (`WAL`, `synchronous=FULL`) with `BEFORE UPDATE`/`BEFORE DELETE` immutability triggers, content-hash deduplication, and full provenance (`issue_time`, `run_time`, `valid_time`, `acquired_at`, `payload_sha256`). |
| WP-05 | `satellite.py` | Official CWA satellite products (`O-B0028-003` Taiwan IR Color, `O-B0032-004` High-Res East Asia Enhanced IR) + companion `.json` `ObsTime`/`GeoInfo` metadata; preserves raw image bytes on disk, validates dimensions/integrity/entropy/freshness, and explicitly distinguishes observation metadata from unverified visual inference. |
| WP-06 | `reliability.py`, `app.py` | Freshness thresholds, CWA sentinel normalization (`-99`, `-998`, `-999`, `T`), schema range validation, bounded exponential retries, HTTP 429 `Retry-After` cooldowns, secret redaction, and 7-day Gate 2 reliability metrics (`/metrics/reliability`). |
| WP-07 | `backtest.py` | Strict pre-event forecast vs `OBSERVED` station pairing by `(valid_time, station, variable)`, MAE/bias/RMSE/coverage/decision hit-miss computation, explicit `N/A` when evidence is missing, and immutable decision preservation. |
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

## Running Locally & Testing

```bash
# Run unit, integration, redaction, and restart-persistence tests
python3 -m unittest discover -s adapters/weather-collector/tests -v

# Capture fresh redacted live evidence artifacts (WP-01/02/03/05/07/08)
python3 adapters/weather-collector/cli.py

# Start HTTP server
python3 adapters/weather-collector/app.py
```

## Privacy & Deployment Notes

- **Secrets & Private Data**: Configure `CWA_API_KEY` (optional, for `opendata.cwa.gov.tw` REST API) and `DDS_POI_CONFIG_PATH` (optional private local JSON) via environment variables. Never commit secrets, raw logs, or private POI/itinerary details.
- **Render Free-Tier Persistence Constraint**: Local/container process-restart persistence is verified via SQLite (`WAL` + `synchronous=FULL`). However, **Render's free web service filesystem is ephemeral across redeploys/sleep restarts**. Achieving production persistence across Render redeploys requires Product Owner approval of either (a) a zero-cost external persistent database/storage tier (e.g., Turso/Neon/Supabase/Cloudflare D1) or (b) a paid Render Persistent Disk. No paid resource has been provisioned.
