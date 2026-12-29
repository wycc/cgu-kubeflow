# MCP 修改與 OpenCode 測試流程

以下以 `cgu/kubeflow-mcp/` 為專案目錄。先執行本機模擬測試。需要整合測試時，再由獲授權的帳號使用隔離測試叢集。

## 1. 檔案放在哪裡

| 用途 | 實際路徑 | 何時修改 |
|---|---|---|
| MCP 專案 | `cgu/kubeflow-mcp/` | 以下檔案以這個目錄為準 |
| MCP 工具入口 | `src/kubeflow_mcp/server.py` | 新增工具、參數、對外說明與工具註冊 |
| Node 維運邏輯 | `src/kubeflow_mcp/node_ops.py` | 修改節點檢查、修復、維護保護與恢復 |
| OpenCode skills | `.opencode/skills/<名稱>/SKILL.md` | 修改 agent 的排障順序、判斷與回報方式 |
| Node 維運 skill | `.opencode/skills/node-maintenance/SKILL.md` | 修改「檢查 → 修復 → 必要時 reboot」流程 |
| 專案規則 | `AGENTS.md` | 修改專案 skill 路由與開發／執行原則 |
| Node 維運測試 | `tests/test_node_ops.py` | 驗證節點流程及保護條件 |
| Python 套件設定 | `pyproject.toml` | 新增依賴或調整套件設定 |
| OpenCode 設定 | `~/.config/opencode/opencode.json` | 修改 MCP 啟動方式、環境變數與 timeout |

新增功能時，優先沿用既有 `observe.*`／`repair.*` 工具設計。
`observe.*` 做唯讀診斷；會改動叢集或主機的操作放在 `repair.*`，預設 `plan=true`。
既有工具名稱是 API，新增功能時不要隨意改名，以免原本的 skill 呼叫失效。

MCP 工具負責實際操作與保護條件；skill 負責引導 OpenCode 何時呼叫、如何判斷與回報。
重要保護條件也要由工具本身檢查，不能只依賴 skill 的文字指示。

## 2. 管理外部設定

按照 [README](../README.md) 的範例設定 Python 執行檔的絕對路徑。每個執行帳號分開管理 OpenCode 設定、模型憑證、kubeconfig、SSH 金鑰與節點 inventory。請勿把這些檔案放進版本庫。
## 3. 每次修改的操作步驟

### 步驟一：在自己的帳號修改

```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
git status --short
```

依功能修改 `server.py`、`node_ops.py` 或對應的 `SKILL.md`。
如果調整了工具參數或回傳欄位，也要更新使用它的 skill、測試與文件。
OpenCode 設定保留在專案外，避免將真實環境資訊提交至 Git。

### 步驟二：在自己的帳號驗證

Node 維運功能修改後執行：

```bash
cd "$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
.venv/bin/python -m pytest tests/test_node_ops.py -q
git diff --check
```

這些測試使用模擬 Kubernetes API／SSH，不會操作真實叢集，也不能取代實機測試。
修改其他功能時，應執行或新增與該功能相關的驗證。

只有新增依賴或調整套件安裝設定時，才需要在自己的帳號更新環境：

```bash
.venv/bin/python -m pip install -e .
```

一般修改既有 Python 程式或 skill 不需要重新安裝。不要以 root 執行 pip 改寫共用開發環境。

### 步驟三：載入更新後的程式

使用預定的測試帳號開啟新的 OpenCode 工作階段。請確認它載入的是測試設定與正確版本的 MCP 程式，並檢查測試用 kubeconfig 指向隔離叢集。
### 步驟四：確認 skill 與唯讀工具可用

在 OpenCode 輸入：

```text
請載入 node-maintenance skill，
呼叫 observe.node_diagnose 檢查 cpu-worker-1。
本次只做唯讀診斷，不執行修復或 reboot。
請分開回報觀察證據、推測原因及尚未完成的檢查。
```

成功條件：畫面顯示 skill 載入、實際 MCP 工具呼叫，並回傳節點資料。
只看到 agent 說「可以診斷」不代表已實際呼叫工具。
OpenCode 介面中的工具名稱可能顯示為 `kubeflow-mcp_observe_node_diagnose`，
它對應 MCP 註冊名稱 `observe.node_diagnose`。

### 步驟五：測修復預覽與維護預檢

在同一個 OpenCode 輸入：

```text
對 cpu-worker-1 呼叫 repair.node_auto_repair，plan=true，
再呼叫 observe.node_maintenance_preflight。
請摘要預計修復動作、受影響 Pod 數，以及依 reason 分組的阻擋原因。
本次只做預覽，不執行修改或 reboot。
```

預期修復工具回傳 `PLAN`，並列出 `actions`／`blocked_actions`。
預檢回傳 `affected_work`、`blockers` 與 checkpoint 提醒。
`actions=[]` 代表本次沒有產生修復動作，不能在資料不足時推論所有服務都正常。
受影響 Pod 數包含平台服務；同一個 Pod 的多個 volume 可以產生多筆 blocker。

若只想檢查重開機工具的預覽，可另外輸入：

```text
對 cpu-worker-1 呼叫 repair.node_reboot，plan=true。
只整理維護順序與 blockers，不執行 cordon、drain 或 reboot。
```

### 步驟六：確認預覽後，再安排實際操作測試

實際修改與 reboot 要在適合測試的 worker、已知工作負載及確認過的維護時段進行。

執行 reboot 前需完成主機 inventory／SSH／權限設定，處理 blockers，取得明確同意。
有受影響工作時，還需通知使用者、確認 checkpoint 可恢復，並審查工具回傳的 Pod UID。
MCP 不會代替訓練程式保存 checkpoint，也不會自行通知使用者。

維護工具會等待替代 Pod 就緒、驗證新的 boot ID 與節點健康後才恢復排程。
若流程失敗，先檢查維護狀態並修正問題，再預覽 `repair.node_resume`；不要重送 reboot。
實際權限、確認參數及恢復流程見 [Node 維護設定](../deploy/NODE_MAINTENANCE.md)。

## 4. 常見測試結果怎麼看

| 畫面／結果 | 意義與處理 |
|---|---|
| 新工具有載入，但找不到新 skill | 確認執行帳號與 skill 路徑，開啟新的 OpenCode 工作階段 |
| MCP 連線失敗 | 檢查共用設定的啟動路徑、`.venv` 與 Python 匯入錯誤 |
| kubeconfig／叢集權限錯誤 | 確認這次啟動帳號，及該帳號的 kubeconfig 和 Kubernetes 權限 |
| `node_not_in_inventory` | 尚未在 inventory 設定該節點，主機 GPU／服務檢查不可用 |
| `result=incomplete` | 部分檢查資料不足；先看 host 與各項 findings，不能當作全部健康 |
| GPU expected=0、capacity=null | API 未宣告 GPU，或未設定預期數量；不能證明實體主機沒有 GPU |
| `node_local_or_ephemeral_data` | 目前版本保守阻擋本地／臨時 volume，需辨識資料用途，不能直接強制略過 |
| 模型忙碌、重試中 | 模型請求尚未成功；先等重試或切換可用模型，不能用它判斷 MCP 是否正常 |

可用 `opencode mcp list` 確認 MCP server 可啟動及列出工具。要驗證叢集連線，需另外在授權的測試環境呼叫唯讀診斷。

## 5. 模型存取設定

在 OpenCode 使用 `/connect` 設定模型供應商，再使用 `/models` 選模型。若透過環境變數或其他登入方式驗證，請確認預定的執行帳號可取得憑證。
