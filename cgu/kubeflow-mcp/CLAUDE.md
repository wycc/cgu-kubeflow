# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 專案說明

這是一個 MCP（Model Context Protocol）伺服器，用於 Kubeflow Notebook 的故障排查。透過 MCP stdio transport 提供唯讀診斷工具與受控修復工具，直接使用 Kubernetes Python client（不解析 kubectl 輸出）。

## 安裝與執行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .
kubeflow-mcp                              # 本地 kubeconfig
KUBEFLOW_MCP_INCLUSTER=true kubeflow-mcp  # 叢集內執行
```

需要 Python 3.10+，依賴：`kubernetes>=29.0.0`、`mcp>=1.2.0`。

## 無測試與 Lint 設定

目前沒有 pytest/ruff/mypy 設定。如需新增，使用 `pytest` 和 `ruff`。

## 架構

MCP server 在 `src/kubeflow_mcp/server.py`，只負責 tools；排障流程則在 `.opencode/skills/<name>/SKILL.md`，由 OpenCode 原生 skill 機制按需載入。入口點：`kubeflow_mcp.server:main`。

**工具命名慣例：** 工具以點號命名註冊在 `FastMCP` 實例上 — `observe.*` 為唯讀診斷，`repair.*` 為修改操作。Skill 名稱（`notebook-triage` 等）走 OpenCode skill 系統，不再以 `@mcp.prompt()` 暴露。

**Observe 工具**（唯讀）：
- `observe.notebook_overview` — 列出所有 notebook 及其 pod/PVC 狀態
- `observe.notebook_diagnose` — 深度診斷單一 notebook（pod、service、VirtualService、logs、PVCs），回傳 `findings` + `suspected_causes`
- `observe.pvc_diagnose` — PVC 健康狀態、PV 後端、掛載問題
- `observe.namespace_recent_events` — 去重後的 k8s 事件，支援時間/嚴重性過濾
- `observe.kubeflow_login_diagnose` — 檢查 Istio gateway spec、oidc-authservice（Deployment/StatefulSet 自動偵測）、OIDC ConfigMap、dex issuer/connectors、RequestAuthentication、AuthorizationPolicy、oidc-authservice service endpoints，回傳 `findings` + `suspected_causes`
- `observe.account_info` — 查詢指定 Kubeflow Profile 的帳號資料（owner email、群組、manager 權限、cpu/gpu/memory 配額、delete_date）
- `observe.group_accounts` — 列出指定群組內所有帳號，依 manager_group 分為 managers（可寫入）與 members（唯讀）兩類；群組名稱大小寫不敏感
- `observe.monthly_report` — 查詢指定 namespace 月度資源使用報告（CPU/GPU billable 用量與費用 NTD），資料來源 Prometheus v71；預設查上個月，可指定 `year` + `month`。費率讀自 `cgu` namespace 的 `node-resource-monitor-config-v71` ConfigMap
- `observe.gpu_usage` — 每台 Node 的 GPU 總數／已配置／剩餘，占用 GPU 的 Pod／Notebook 與 CPU 平均、尖峰（Prometheus cAdvisor）。叢集沒有 DCGM exporter，沒有 GPU 使用率
- `observe.idle_notebooks` — 以 CPU 推測閒置的 Notebook（同一 `notebook-name` 的 Pod 加總，含 KubeVirt VM），`confidence_basis: cpu_heuristic`
- `observe.pod_logs` — 任一 Pod 的 log（≤1000 行、256KB，可讀 previous），遮蔽明顯的密碼／token

**OpenCode Skills**（`.opencode/skills/<name>/SKILL.md`，引導 agent 按標準流程排障）：
- `namespace-triage` — namespace 層級事件掃描與多 notebook 診斷
- `notebook-triage` — 單一 notebook 深度排障（pod → PVC → ingress）
- `pvc-triage` — PVC 儲存問題分類（provisioning / attach / mount）
- `login-triage` — Kubeflow UI 登入路徑排查（Istio → oidc-authservice → dex → centraldashboard），含 OIDC 設定診斷
- `system-pod-repair` — 全叢集 Pod 監看與自動修復報告
- `gpu-resource-triage` — 誰占用 GPU、可能閒置的 Notebook，經同意後停止 Notebook 釋放 GPU
- `pod-log-triage` — 讀任一 Pod 的 log，解釋錯誤與重啟原因
- `node-repair` — 單一 Node 的檢測與修復：依症狀判斷原因，從最小的修復開始（`repair.node_auto_repair`、`repair.delete_pod`、`repair.node_resume`），需要重啟時交給 `node-maintenance`
- `node-maintenance` — 經同意的 cordon／drain／reboot／uncordon 與維護恢復
- `node-health-check` — 唯讀 Node / GPU 定期健診報告的執行、解讀與歷史比較（程式：`kubeflow-node-health`，`src/kubeflow_mcp/node_health/`；部署：`deploy/node-health/`）

Skill 路由規則寫在專案根目錄的 `AGENTS.md`。新增或修改流程請編輯 `SKILL.md`，**不要**寫回 `server.py`。

**Repair 工具**（修改操作，受保護）：
- `repair.rollout_restart` / `repair.delete_pod` — 預設 `plan=True`（不實際執行）
- `repair.notebook_stop` / `repair.notebook_start` — Kubeflow `kubeflow-resource-stopped` annotation 停止／恢復 Notebook（保留 Notebook 與 PVC）。預設 plan；停止需 `confirm_stop=true` 與 `stop_reason`，屬 L2
- `repair.monitor_start/stop/status` — daemon thread 定期檢查 deployment 健康，可選自動修復
- `repair.purge_image` — 建立臨時 DaemonSet 跨所有節點清除 image cache（透過 `nsenter` 進 host mount namespace 呼叫 `crictl`/`docker rmi`）。**只清快取，不重啟 workload**

**安全模型：** 所有修復工具預設 `plan=True`，僅預覽不執行。自動修復需設定 `KUBEFLOW_MCP_AUTO_REPAIR=true`。

**`repair.purge_image` 範圍限制（重要）：**
- 僅刪除節點上的 image cache，**不會**重啟 Pod、Deployment 或 Notebook CR。
- Running 中的 Pod 不會自動換成新版 image — 需另外呼叫 `repair.delete_pod` 觸發 kubelet 重拉。
- 完整 image refresh 流程（清快取 → 刪 Pod → 驗證 imageID/digest）由 OpenCode skill 編排，**不在此工具內處理**。
- 參數：`image_ref`（完整 reference，如 `registry.example.org/team/image:tag`）、`plan`（預設 `true`）、`timeout_seconds`（預設 180）。
- 每節點狀態：`removed` / `already_absent` / `failed` / `pending` / `running_no_status` / `pod_failed` / `timed_out`。

**Kubernetes client 初始化：** 懶加載 — `_ensure_client()` 在第一次 API 呼叫時載入 kubeconfig。

**Event 收集：** 先嘗試 `EventsV1Api`，失敗則 fallback 至 `CoreV1Api`。以 `(type, reason, message, involved_kind, involved_name)` 去重。

**Pod 解析順序：** 直接名稱查詢 → label selector（`notebook-name=`、`notebook=`）→ owner reference 遍歷。

## 程式慣例

- 狀態回應使用 `OK`、`FAIL`、`PLAN`，保持一致。
- 診斷工具將 `findings`（證據）與 `suspected_causes`（解讀，含信心分數）分開。
- 在 tool function 內捕捉 `ApiException` 並回傳結構化錯誤，不 raise。
- Tool ID（`observe.*`、`repair.*`）為 API 介面，只能新增，不可改名。
- 排障流程屬於 OpenCode skill 範疇，新增請寫 `.opencode/skills/<name>/SKILL.md`，不要在 server.py 加 `@mcp.prompt()`。
- Monitor 狀態存於模組層級的 `MonitorState` dataclass，透過 `threading.Event` 停止。

## 環境變數

| 變數 | 用途 |
|---|---|
| `KUBEFLOW_MCP_INCLUSTER` | 使用叢集內 kubeconfig |
| `KUBEFLOW_MCP_AUTO_REPAIR` | 啟用 monitor 自動修復 |
| `KUBEFLOW_MCP_MONITOR_INTERVAL` | monitor 檢查間隔秒數（預設 30） |
| `PROMETHEUS_URL` | MCP 月報、GPU 占用者與 Notebook CPU 統計使用的 Prometheus 基底網址。收集器另支援 `watch --prometheus-url`。未設定時不查詢 Prometheus，詳見 [設定說明](deploy/NODE_MANAGEMENT.md#gpu-與閒置-notebook)。 |
