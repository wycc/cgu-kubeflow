# Kubeflow MCP Dashboard 與 MCP Server

> 要在新叢集安裝 Node 健診網站，請看 [INSTALL_NEW_CLUSTER.md](INSTALL_NEW_CLUSTER.md)。

Dashboard 由唯讀收集器取得節點、GPU 和工作負載狀態。團隊帳號可查看健診與叢集告警，管理員另可使用節點管理、工作負載審查和終端機。具有操作權限的執行器需另行設定。詳見 [管理功能與權限](deploy/NODE_MANAGEMENT.md)。

MCP Server 透過 Kubernetes API 提供 Notebook 故障排查、唯讀診斷與受控修復。參考 [開發與測試流程](docs/MCP_DEVELOPMENT.md) 及 [早期維運功能開發紀錄](docs/K8S_MCP_PROGRESS_REPORT.md)。

## 功能特色
- Notebook 總覽與單一 notebook 深度診斷
- Node / GPU / 主機服務診斷、受控自動修復與 checkpoint 保護的節點維護，見 [節點維護設定](deploy/NODE_MAINTENANCE.md)
- 每 4 小時唯讀 Node / GPU 健診（CronJob）、JSON/Markdown 報告與歷史比較，見 [Node 健診](deploy/NODE_HEALTH.md)
- PVC 診斷，含掛載／provisioning 訊號
- Namespace 近期事件（去重）
- Kubeflow 登入路徑檢查（Istio gateway spec、oidc-authservice Deployment/StatefulSet、OIDC 設定、dex issuer、RequestAuthentication、AuthorizationPolicy）
- 透過 Kubeflow Profile CR annotations 查詢帳號資料與群組成員
- 月度 CPU/GPU billable 用量與費用報告（資料來源 Prometheus v71 指標）
- 受控修復工具（rollout restart、delete pod、image cache 清除）— 全部預設 `plan=true`
- 可重用的排障流程，以 OpenCode skill 形式放在 `.opencode/skills/`
- 可選的背景監控，支援受控自動修復（plan 模式）

## 架構與運作邏輯

工具註冊在 `src/kubeflow_mcp/server.py`，節點維護實作在 `node_ops.py`，分三層：

```
MCP tools（@mcp.tool 註冊）   ← 對外 API，薄薄一層
   ↓ 呼叫
私有 helper（_xxx 函式）        ← 真正的診斷／修復邏輯
   ↓ 呼叫
Kubernetes Python client       ← 直接打 API，不解析 kubectl
```

排障「流程」不在 server 裡，而是放在 `.opencode/skills/<name>/SKILL.md`，由 OpenCode agent 按需載入後再去呼叫對應的 `observe.*` / `repair.*` 工具。也就是說 **server 只提供「動作」，skill 負責「順序與判斷」**。

### 核心設計

**唯讀／修改分離。** 工具 ID 以前綴區分職責：`observe.*` 絕不改動叢集狀態，`repair.*` 才會。Tool ID 是對外 API，只能新增不可改名（[CLAUDE.md](CLAUDE.md) 程式慣例）。

**修復預設不執行（plan mode）。** 所有 `repair.*` 預設 `plan=true`，只回傳「將會做什麼」的預覽，不動真格。要實際執行必須明確傳 `plan=false`。monitor 的自動修復另需 `KUBEFLOW_MCP_AUTO_REPAIR=true` 才會開啟。

**findings 與 suspected_causes 分離。** 診斷工具把「客觀證據」（`findings`）和「推測原因」（`suspected_causes`，含信心分數）分成兩塊回傳，讓 agent／使用者能自己判斷可信度，而不是只給一個黑箱結論。

**狀態碼一致。** 所有回應用 `OK` / `FAIL` / `PLAN` 三種狀態。工具內部捕捉 `ApiException` 後回傳結構化錯誤，不向外 raise，確保 agent 永遠拿得到可解析的 JSON。

### 關鍵機制

**懶加載 client。** kubeconfig 不在啟動時載入，而是第一次 API 呼叫時由 `_ensure_client()` 載入（雙重檢查鎖，thread-safe）。依 `KUBEFLOW_MCP_INCLUSTER` 決定走 in-cluster 還是本地 kubeconfig。

**Pod 解析有 fallback 鏈。** 找 notebook 對應的 pod 依序嘗試：① 直接用同名查詢 → ② label selector（`notebook-name=`、`notebook=`）→ ③ 遍歷 owner reference。任一步成功就回傳，全失敗才放棄。

**事件收集有 fallback 與去重。** 先試新版 `EventsV1Api`，失敗則退回 `CoreV1Api`；再以 `(type, reason, message, involved_kind, involved_name)` 為 key 去重，避免同一事件洗版。

**Login 診斷自動偵測部署型態。** `oidc-authservice` 可能是 Deployment 也可能是 StatefulSet，工具會自動偵測兩者並檢查健康狀態。

**月度報告以 billable 時間點計費。** `observe.monthly_report` 向 Prometheus（v71 指標）查 CPU/GPU 用量與每分鐘費率兩組 time series，只把「費率 > 0」的時間點視為計費區間，再乘上 `cgu/node-resource-monitor-config-v71` ConfigMap 的單價算出費用（NTD）。

**Monitor 是背景 daemon thread。** `repair.monitor_start` 啟動一條 daemon thread，每 `KUBEFLOW_MCP_MONITOR_INTERVAL` 秒檢查 `DEFAULT_PROFILE` 內的核心 deployment；發現 `Degraded` 且開了自動修復就 rollout restart。狀態存在模組層級的 `MonitorState`，透過 `threading.Event` 停止。

**purge_image 用臨時 DaemonSet。** 跨節點清 image cache 的做法是建立一個臨時 DaemonSet，每個 pod 透過 `nsenter` 進 host namespace 呼叫 `crictl`/`docker rmi`，輪詢各節點結果後再刪掉 DaemonSet。**只清快取，不重啟任何 workload** — 要讓 Running pod 換新 image 需另外 `repair.delete_pod`。

## 工具參考

所有工具透過 MCP stdio transport 註冊在 `FastMCP` 上。Tool ID 為 API 介面，只能新增不可改名。

### Observe（唯讀診斷）

| 工具 | 參數 | 說明 |
|---|---|---|
| `observe.notebook_overview` | — | 列出所有 notebook 及其 pod/PVC 狀態 |
| `observe.notebook_diagnose` | `namespace`, `notebook` | 深度診斷單一 notebook（pod、service、VirtualService、logs、PVCs），回傳 `findings` + `suspected_causes` |
| `observe.pvc_diagnose` | `namespace`, `pvc` | PVC 健康狀態、PV 後端、掛載問題 |
| `observe.namespace_recent_events` | `namespace`, `since_minutes`, `severity` | 去重後的 k8s 事件，支援時間／嚴重性過濾 |
| `observe.kubeflow_login_diagnose` | — | 檢查 Istio gateway、oidc-authservice、OIDC ConfigMap、dex、RequestAuthentication、AuthorizationPolicy 等登入路徑 |
| `observe.account_info` | `profile_name` | 查詢 Kubeflow Profile 帳號資料（owner、群組、配額、delete_date） |
| `observe.group_accounts` | `group_name`（大小寫不敏感） | 列出群組內帳號，分 managers（可寫）與 members（唯讀） |
| `observe.monthly_report` | `namespace`, `year?`, `month?` | 月度 CPU/GPU billable 用量與費用（NTD），預設查上個月；資料來源 Prometheus v71 |
| `observe.node_diagnose` | `node_name` | Node conditions/events、GPU 註冊、SSH nvidia-smi 與主機服務檢查 |
| `observe.node_maintenance_preflight` | `node_name` | 受影響工作、checkpoint 提醒、本地資料／替代節點與 drain 阻擋檢查 |

### Repair（修改操作，預設 `plan=true` 僅預覽）

| 工具 | 參數 | 說明 |
|---|---|---|
| `repair.rollout_restart` | `namespace`, `deployment`, `plan=true` | 重啟 deployment |
| `repair.delete_pod` | `namespace`, `pod_name`, `plan=true` | 刪除 pod 觸發 kubelet 重建 |
| `repair.purge_image` | `image_ref`, `plan=true`, `timeout_seconds=180` | 建立臨時 DaemonSet 跨所有節點清除 image cache（透過 `nsenter` 進 host 呼叫 `crictl`/`docker rmi`）。**只清快取，不重啟 workload** |
| `repair.monitor_start` | `profile="kubeflow-core"` | 啟動背景 daemon 定期檢查 deployment 健康，可選自動修復 |
| `repair.monitor_stop` | — | 停止監控 |
| `repair.monitor_status` | — | 查詢監控狀態 |
| `repair.node_auto_repair` | `node_name`, `plan=true`, `timeout_seconds=60` | 允許清單內的故障服務／device-plugin 修復；不會 reboot |
| `repair.node_reboot` | `node_name`, `plan=true`, 確認欄位及 `timeout_seconds=600` | 維護預檢 → cordon → PDB eviction → 替代 Pod 驗證 → reboot → 健康驗證 → 恢復排程 |
| `repair.node_resume` | `node_name`, `plan=true`, `confirm_resume=false` | 失敗後驗證健康並恢復維護前的排程狀態，不會再次 reboot |

**安全模型：** 所有 repair 工具預設 `plan=true`，僅預覽不執行。自動修復需設定 `KUBEFLOW_MCP_AUTO_REPAIR=true`。

## 安裝
```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

## 執行（本地 kubeconfig）
```bash
kubeflow-mcp
```

## 執行（叢集內 in-cluster）
```bash
KUBEFLOW_MCP_INCLUSTER=true kubeflow-mcp
```

## 本機回歸測試

在 `cgu/kubeflow-mcp/` 安裝專案相依套件、pytest 與 websocket-client。以下測試使用模擬 Kubernetes 與 SSH。瀏覽器測試另需 Node.js、Playwright、Chromium、nginx 與 OpenSSL，使用本機回環介面及暫存目錄。非預設安裝可設定 `NODE_PATH` 及 `CHROMIUM_PATH`。

```bash
python -m pytest -q tests
python -m pytest -q tests/browser_overview.py tests/browser_workloads.py tests/browser_reboot.py tests/browser_terminal.py
```

## 測試 MCP 工具

以下範例會使用目前的 Kubernetes 連線設定，請在獲授權的測試環境執行。

### 1) 快速本地呼叫（Python）
```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
source .venv/bin/activate
python - <<'PY'
from kubeflow_mcp.server import (
    notebook_overview,
    namespace_recent_events,
    notebook_diagnose,
    pvc_diagnose,
    kubeflow_login_diagnose,
)
import json

print(json.dumps(notebook_overview(), ensure_ascii=False, indent=2)[:2000])
print(json.dumps(namespace_recent_events("kubeflow", since_minutes=120, severity=["Warning"]), ensure_ascii=False, indent=2)[:2000])
print(json.dumps(kubeflow_login_diagnose(), ensure_ascii=False, indent=2)[:2000])
PY
```

### 2) 啟動 MCP server（stdio）
```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
source .venv/bin/activate
kubeflow-mcp
```
接著在 OpenCode 中：
```
呼叫 observe.notebook_overview
```

### 2.1) 排障 skills（OpenCode SKILL.md）

排障流程不再寫進 MCP server，改放在 `.opencode/skills/<name>/SKILL.md`，由 OpenCode 原生 skill 機制按需發現與載入。每個 skill 描述「何時使用」與「呼叫哪些 `observe.*` / `repair.*` tools」。

可用 skills：

| Skill | 何時使用 |
|---|---|
| `node-maintenance` | Node / GPU / 主機服務異常、自動修復、節點重啟與維護恢復 |
| `namespace-triage` | 同一個 namespace 多個 notebook 一起異常 |
| `notebook-triage` | 單一 notebook Pending / CrashLoop / 無法存取 |
| `pvc-triage` | PVC Pending / FailedMount / FailedAttachVolume |
| `login-triage` | Kubeflow UI 打不開、登入或 ingress 異常、OIDC 重導向失敗 |
| `system-pod-repair` | 整個系統 / 全叢集 Pod 監看、自動修復、修復報告 |

OpenCode agent 會自動把這些 skill 列在 `<available_skills>` 並按需載入。路由規則寫在專案根目錄的 `AGENTS.md`。

建議排障順序：
1. 讓 agent 依使用者描述自動載入合適的 skill。
2. 執行 skill 內建議的 `observe.*` tools 並驗證證據。
3. 若需要修復，先以 `repair.*` `plan=true` 預覽。
4. 只有在使用者確認後才執行非 plan 模式修復。

### 3) 單一 Notebook + PVC 診斷
```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
source .venv/bin/activate
python - <<'PY'
from kubeflow_mcp.server import notebook_diagnose, pvc_diagnose
import json

print(json.dumps(notebook_diagnose("kubeflow-user-example-com", "default-template-groupshare"), ensure_ascii=False, indent=2)[:3000])
print(json.dumps(pvc_diagnose("kubeflow-user-example-com", "default-template-groupshare-workspace"), ensure_ascii=False, indent=2)[:3000])
PY
```

### 4) Repair 工具 plan 模式（安全）
```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
source .venv/bin/activate
python - <<'PY'
from kubeflow_mcp.server import repair_rollout_restart
import json

print(json.dumps(repair_rollout_restart("kubeflow", "centraldashboard", plan=True), ensure_ascii=False, indent=2))
PY
```

## OpenCode MCP Client 設定

請將下列設定存放在執行帳號的 `~/.config/opencode/opencode.json`，並使用本機專案的絕對路徑。請將真實環境設定、kubeconfig 和金鑰留在版本庫之外。

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "kubeflow-mcp": {
      "type": "local",
      "command": ["/path/to/kubeflow-mcp/.venv/bin/python", "-m", "kubeflow_mcp.server"],
      "enabled": true,
      "timeout": 2100000
    }
  }
}
```

將 `/path/to/kubeflow-mcp` 換成實際的 repo 路徑（如 `/path/to/cgu/kubeflow-mcp`）。
另將全域 `~/.config/opencode/skills` 連到該 repo 的 `.opencode/skills`。

**叢集內（in-cluster）：** 加上 env：
```json
{
  "mcp": {
    "kubeflow-mcp": {
      "type": "local",
      "command": ["/path/to/kubeflow-mcp/.venv/bin/python", "-m", "kubeflow_mcp.server"],
      "environment": { "KUBEFLOW_MCP_INCLUSTER": "true" }
    }
  }
}
```

**驗證連線：** 重啟 OpenCode 後，輸入：
```
呼叫 observe.notebook_overview
```
能回傳 notebook 列表即表示 MCP 連線成功。

## 環境變數
- `KUBEFLOW_MCP_INCLUSTER=true` — 使用叢集內 kubeconfig
- `KUBEFLOW_MCP_AUTO_REPAIR=true` — 允許 monitor 自動修復
- `KUBEFLOW_MCP_MONITOR_INTERVAL=30` — monitor 檢查間隔秒數
- `KUBEFLOW_MCP_NODE_CONFIG` — 受信任的 Node → SSH 主機／服務 allowlist JSON 路徑（見 `deploy/nodes.example.json`）；未設定時 Node API 診斷仍可用，主機檢查 unavailable、重啟阻擋
- `PROMETHEUS_URL` — 供 `observe.monthly_report`、`observe.gpu_usage`、`observe.idle_notebooks` 和 Dashboard 收集器查詢 Prometheus。請在各自的執行環境設定基底網址，真實值只保留在 Git 之外。

以下網址僅供示範。啟動 MCP 前可在同一個 shell 設定環境變數。

```bash
export PROMETHEUS_URL='https://metrics.example.org/prom'
```

未設定時不會連線到 Prometheus。月報會回傳 `FAIL` 並指出缺少的設定。GPU 配置與 Notebook 清單仍可查詢，缺少 CPU 資料的 Notebook 會標示為 `unknown`。若由 systemd 執行收集器，請參考[收集器設定](deploy/NODE_MANAGEMENT.md#gpu-與閒置-notebook)。

## 工具呼叫範例
- `observe.notebook_overview`
- `observe.notebook_diagnose` — namespace, notebook
- `observe.pvc_diagnose` — namespace, pvc
- `observe.namespace_recent_events` — namespace, since_minutes, severity
- `observe.kubeflow_login_diagnose`
- `observe.account_info` — profile_name
- `observe.group_accounts` — group_name（大小寫不敏感）
- `observe.monthly_report` — namespace, year?, month?
- `repair.monitor_start` / `repair.monitor_stop` / `repair.monitor_status`
- `repair.rollout_restart` — namespace, deployment, plan
- `repair.delete_pod` — namespace, pod_name, plan
- `repair.purge_image` — image_ref, plan, timeout_seconds
