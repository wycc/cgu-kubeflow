# AGENTS.md

Agent-oriented notes for working in this repo. Keep the project safe by default:
diagnostics are read-only; repairs default to plan mode (no-op until plan=false).

## Skill Routing

排障流程定義在 `.opencode/skills/<name>/SKILL.md`，由 OpenCode 原生 skill 機制按需載入。當使用者描述以下情境時，載入對應 skill：

| 使用者情境 | 載入 skill |
|---|---|
| 單一 Node 異常要檢測並修復：NotReady、GPU／device plugin、Pod 卡在啟動或刪除、NFS 掛載失敗、遺留的維護紀錄 | `node-repair` |
| 已確定要 drain / reboot，或恢復中斷的維護 | `node-maintenance` |
| 全部節點健診、GPU 數量與 device plugin 檢查、定期健診報告、跟上次比較 | `node-health-check` |
| 同一個 namespace 多個 notebook 一起異常 / 需要 namespace 層級掃描 | `namespace-triage` |
| 單一 notebook Pending、CrashLoop、ImagePull、無法存取 | `notebook-triage` |
| PVC Pending、FailedMount、FailedAttachVolume | `pvc-triage` |
| 整個 Kubeflow UI 打不開、登入失敗、dex / centraldashboard 異常、OIDC 重導向失敗、oidc-authservice 降級 | `login-triage` |
| 整個系統 / 所有節點 / 全叢集 Pod 監看、自動修復、修復報告 | `system-pod-repair` |
| 誰在用 GPU、沒有 GPU 可用、閒置 Notebook、釋放 GPU（停止 Notebook） | `gpu-resource-triage` |
| 看某個 Pod 的 log、一直重啟或 OOMKilled 的原因 | `pod-log-triage` |

Skill 之間可以互相轉介（例：`notebook-triage` 發現 PVC 症狀後轉 `pvc-triage`）。`server.py` 只負責 tools，不再內嵌排障流程。

## Diagnostic Policy

- **先觀察、後下結論**：沒有 events / pod status / logs 支撐就不要斷言根因。
- **證據與解讀分離**：診斷工具把 `findings`（證據）與 `suspected_causes`（解讀，含信心分數）分開回傳，agent 在回答時也要保持這個分層。
- **修復需證據在前**：提案 `repair.*` 之前必須先陳述支撐證據；預設 `plan=true`，非 plan 模式需使用者明確同意。
- **使用者語言**：回答使用使用者訊息的語言；證據弱時要明說。

## Execution Policy (Tool-first, Agent Fallback)

目標是「MCP tool 為主，agent 補位」，避免只靠 prompt 限制造成流程卡住。

- **Tool-first**：所有診斷先走 `observe.*`，所有修復先走 `repair.*`。
- **節點維護**：使用 `observe.node_diagnose`、`observe.node_maintenance_preflight` 與 `repair.node_*`。Reboot 必須另取得操作者明確同意；有使用者工作時還需通知、持久 checkpoint 確認與 workload UID 審查。不可用 shell fallback 繞過這些保護。
- **可補位但不可靜默繞過**：若 MCP 缺少對應 repair 能力（`capability_gap`），agent 可改用 `kubectl` 實作修復，但回報必須標示：
  - `fallback_used: true`
  - `fallback_reason: capability_gap`
  - `fallback_actions: [commands...]`
- **低摩擦確認**：使用者已明確表達「修復/自動修復」意圖時，不要每一步重複詢問。
- **高風險單次提醒**：遇到高風險操作前先提示一次影響與回復方式，再執行。

### Risk Levels

- **L0（低風險，可自動）**：單一 Pod delete/restart、Deployment rollout restart。
- **L1（中風險，非阻塞提醒）**：patch image/tag、調整 nodeSelector/tolerations、批次重建同 namespace 工作負載。描述影響與回復方式後，若使用者未反對則繼續執行，不等待明確確認。
- **L2（高風險，需明確同意）**：node drain/reboot/cordon、停止使用者的 Notebook（`repair.notebook_stop`，需先通知使用者）、跨 namespace 大量刪除、PVC/PV 破壞性操作。

### Repair Report Format

每次修復結束，回報至少包含：

- `findings`：觀察證據（events/status/logs）
- `suspected_causes`：根因推測（可附信心）
- `actions`：實際執行的修復動作
- `risk`：風險等級（L0 / L1 / L2）與影響說明
- `result`：修復後狀態
- `fallback_used`：是否有繞過 MCP tool（若有需附原因）

## Project Snapshot

- Python: 3.10.x (see `.python-version`, currently 3.10.14)
- Package: `kubeflow-mcp` (PEP 621 `pyproject.toml`, setuptools)
- Entry point: `kubeflow-mcp` -> `kubeflow_mcp.server:main`
- Main code: `src/kubeflow_mcp/server.py`

## Setup / Install

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
pip install -e .
```

Quick sanity checks:

```bash
python -c "import kubeflow_mcp; print('ok')"
kubeflow-mcp
```

## Run

Local kubeconfig:

```bash
kubeflow-mcp
```

In-cluster:

```bash
KUBEFLOW_MCP_INCLUSTER=true kubeflow-mcp
```

Key env vars (see `README.md`):

- `KUBEFLOW_MCP_INCLUSTER=true`
- `KUBEFLOW_MCP_AUTO_REPAIR=true`
- `KUBEFLOW_MCP_MONITOR_INTERVAL=30`

## Build

No dedicated build tooling is pinned in this repo. If you have `build`:

```bash
python -m build
```

Otherwise, use editable installs (`pip install -e .`) during development.

## Lint / Format / Types

This repo does not currently include ruff/black/mypy/pytest configuration.
`.gitignore` already ignores `.ruff_cache/` and `.mypy_cache/`.

Suggested ad-hoc commands (install tools as needed):

```bash
python -m pip install ruff mypy
ruff check src
ruff format src
mypy src
```

## Tests

Node maintenance tests are in `tests/test_node_ops.py`; they mock API/SSH and never touch a cluster.

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest tests/test_node_ops.py -q
```

If/when tests are added, prefer `pytest` and keep "single test" execution fast:

```bash
python -m pip install pytest
pytest
pytest tests/test_server.py::test_notebook_overview
pytest -k notebook_overview
pytest -k "diagnose and not logs" -q
```

## Code Style (Follow Existing `server.py` Conventions)

### Imports

- Keep `from __future__ import annotations` first.
- Group imports: stdlib, third-party, local; one blank line between groups.
- Prefer explicit imports; avoid unused imports.

### Formatting

- 4-space indentation; keep diffs minimal.
- Aim for readable line lengths (~100), but do not contort code to satisfy a
  strict limit that is not enforced by tooling.
- Keep return payloads consistently shaped and easy to diff.

### Types

- MCP tools must return JSON-serializable values.
- Match existing typing style: `Optional[T]`, `List[T]`, `Dict[str, Any]`.
- Avoid introducing a new typing style mid-file without updating consistently.

### Naming

- Constants: `UPPER_SNAKE_CASE`.
- Internal helpers: `_leading_underscore`, verb-based names.
- Tool IDs: `@mcp.tool("observe.*"|"repair.*")`; treat names as API surface.

### Error Handling

- Kubernetes operations can raise `kubernetes.client.ApiException`.
- Catch `ApiException` and return structured responses; avoid raising from tool
  functions.
- Use the established status pattern: `OK`, `FAIL`, `PLAN`.
- When denying/failing: include `reason`/`error` and a clear `target`.

### Kubernetes API Usage

- Use the official Kubernetes Python client; do not parse `kubectl` output.
- Scope list calls to a namespace when possible; avoid expensive cluster-wide
  operations unless explicitly needed.

### Safety / Repairs

- Repair tools must default to `plan=True` and describe what would happen.
- Never return or log secrets (tokens, kubeconfig contents, env dumps).
- If fallback via `kubectl` is used, avoid destructive cluster-wide commands unless explicitly requested.

### Concurrency / Monitor

- Monitor runs in a daemon thread; stop via `threading.Event`.
- Keep `MONITOR_STATE` updates simple and predictable.

### Tool Design

- Prefer idempotent reads.
- For diagnoses: separate evidence (`findings`) from interpretation
  (`suspected_causes`).
- Additive payload changes are preferred over breaking renames.

## Cursor / Copilot Rules

No `.cursor/rules/`, `.cursorrules`, or `.github/copilot-instructions.md` were
found in this repository when generating this file.
