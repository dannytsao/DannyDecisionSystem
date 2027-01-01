# Danny Decision System (DDS)

DDS 是 Danny 的版本控制決策系統。它保存可重複使用的決策能力，讓 Codex、Hermes、Claude、Kimi、OpenCode 或未來其他 Agent 使用同一套證據、風險與決策規則。

> Make good decisions. Keep it simple. Learn only what is worth keeping.

## 平台定位

DDS 是一個 **AI Decision & Execution Platform**。

DDS Runtime 是長期核心；LINE、Chat、Web、Voice、LLM、知識庫與外部工具都是可替換的 Adapter。

> Build the Runtime once. Connect multiple interfaces.

完整邊界見 `docs/DDS-RUNTIME-AND-INTERFACES.md`。

## 專案關係

這個 Repository 最初名為 **DannyOS**，先完成了 Skill、Workflow、測試和跨 Agent 基礎建設。專案方向後來收斂為 **Danny Decision System (DDS)**。

現在的主從關係是：

```text
DDS（主專案）
├── 接收 DannyOS 已完成的基礎資產
├── 保存已完成的 DannyOS／Hermes 歷史證據
└── 以決策能力為核心繼續發展
```

DannyOS 只保留為歷史階段名稱，不是 DDS 的上層系統，也不再擁有獨立 Roadmap。完整整理見 `docs/DANNYOS-TO-DDS-TRANSITION.md`。

## DDS 做什麼

```text
任務
→ 證據
→ 限制
→ 風險
→ 決策
→ 備案
→ 執行
→ 結果校準
```

DDS 不以累積 Prompt、答案或工具數量為目標。新能力必須先通過 `standards/skill-admission.md`。

## Repository 結構

| Component | Purpose |
| --- | --- |
| `docs/` | DDS 架構、遷移與 Sprint 計畫 |
| `skills/` | 可重複使用的 Decision 或 Supporting Skills |
| `workflows/` | 組合 Skills 的完整工作流程 |
| `standards/` | Skill、Checkpoint、Git、命名與多 Agent 協作規範 |
| `templates/` | Skill 提案與知識卡模板 |
| `knowledge/` | 經查證、值得長期保存的知識 |
| `adapters/` | 實測證明必要的 Agent 接合與隔離方式 |
| `tests/` | Acceptance、回歸與跨 Agent 證據 |
| `checkpoints/` | 歷史與現行的里程碑決策紀錄 |
| `AGENTS.md` | 所有 AI Agent 共同遵循的入口指令 |

## 多 Agent 協作

Codex、Claude Code、Kimi、Hermes 與其他 Agent 都可參加，但必須遵守同一套 Repository contract：

1. 一個任務只有一個 Owner。
2. 一個任務使用一個 Branch。
3. 開始前先聲明檔案與決策範圍。
4. 不允許兩個 Agent 同時修改相同範圍。
5. Builder 與 Reviewer 分離，透過 PR 合併；Danny 保留重大決策與驗收權。

開始工作前先讀 `AGENTS.md` 與 `standards/multi-agent-collaboration.md`。

## 已接收的 DannyOS 資產

- Production-ready YouTube Knowledge Extractor
- YouTube Learning Workflow
- Skill Specification 與 Templates
- Knowledge Card 格式
- Checkpoint Gate
- Codex 真實影片測試
- Hermes 隔離 Adapter 與跨 Agent 測試證據

第一個 Skill 位於 `skills/youtube-knowledge-extractor/`。它已成為 DDS 的參考實作，不需要為改名而重寫。

## 目前狀態

- DDS Sprint 0：治理與轉換，完成。
- DDS Sprint 1：DannyOS 遺留工作收尾，完成。
- DDS Sprint 2：Documentation Maintenance 與 Project Planning Pilots，完成。
- DDS Sprint 3：Midpoint Checkpoint，完成；Danny 決定 `continue`。
- DDS Sprint 4：GitHub readiness Pilot 與 AI Development Admission，完成。
- DDS Sprint 5：Astro Photography Decision Pilot，完成。
- Astro Photography：Pilot Skill 已建立，並通過官方依據查證與六個合成案例。
- Post-Sprint-5 Astro Advisory extension：implementation 已完成並達到 Pilot-ready，但 2026-08-08 reconciliation review 仍為 **verification gate blocked**；舊 hash artifacts 不算目前 behavioral approval，Case 04 的 image-generation end-to-end proof、current-hash evidence reconciliation 與 private-pin runtime proof 尚未完成。
- DDS Sprint 6：尚未開始，仍是下一個跨領域 specialist Pilot；Astro Advisory extension 不完成也不取代 Sprint 6。

執行順序以 `ROADMAP.md` 和 `docs/DDS-SPRINT-PLAN.md` 為準。

## Weather collector 夜間觀測存檔

CWA `C-B0024-002` REST 實測回 404；`S0001` 存檔只含 31 個有人站，且 `O-A0001-001` 只回最新一筆自動站觀測。因此自動站資料必須在目標夜間即時存檔，不能事後補抓。使用 `adapters/weather-collector/cases_cli.py capture CASE --data-dir data`（建議每小時由外部 launchd 觸發；本專案不代為安裝）會以 `CWA_API_KEY` 讀取 `O-A0001-001`，只保留案件代表站，並以站號與 `obs_time` 去重寫入案件的 `observations.jsonl`；缺金鑰 fail closed，時窗外 no-op。

目前的 DDS Skills：

- `skills/youtube-knowledge-extractor/`
- `skills/documentation-maintenance/`
- `skills/project-planning/`
- `skills/review-github-change/`
- `skills/plan-astro-photo-session/`
- `skills/advise-taiwan-astro-trip/`（post-Sprint-5 Supporting/Advisory extension，Pilot-ready）
- `skills/monitor-astro-opportunity/`（排程與 Email 交付 Supporting Skill）
- `skills/task-spec-normalizer/`（需求正規化與 Preflight Supporting Skill；Pilot candidate）

## 建立新 Skill

1. 填寫 `templates/skill-proposal.md`。
2. 通過 `standards/skill-admission.md`。
3. 閱讀 `standards/skill-specification.md`。
4. 使用 Codex `skill-creator` 的 `init_skill.py` 初始化。
5. 以 `templates/skill-template.md` 檢查內容。
6. 通過結構驗證、Happy Path 與 Failure Path。

## Checkpoint

每個 Sprint 在指定位置停止，讓 Danny 選擇 `continue`、`adjust` 或 `stop`。規則見 `standards/checkpoint-gates.md`。
