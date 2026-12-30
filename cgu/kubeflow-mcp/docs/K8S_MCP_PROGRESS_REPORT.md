# K8s 教學平台 MCP 維運功能開發與測試報告

- 報告日期為 2026 年 10 月 14 日。
- 本報告記錄早期 Kubeflow MCP 的 K8s worker 節點診斷、受控修復、維護流程與 OpenCode 整合。

## 一、成果摘要

本次在既有 `kubeflow-mcp` 專案上新增五個 Node 維運工具與一個 OpenCode 維運 skill，
建立「先檢查、優先修復、必要時取得同意後再重啟」的操作流程。

本階段以模擬測試驗證維運流程。新版 Dashboard 的重啟保護與驗收方式另見 [Node 安全重啟檢查](NODE_REBOOT_REVIEW.md)。

## 二、開發背景與目標

教學平台逐步將人工 K8s 維護操作整合為 MCP 工具，
讓管理者透過 OpenCode 描述問題後，能取得診斷證據、修復建議與受控操作流程。

本次優先推進「方向 A：K8s 維運 MCP」，目標包括：

1. 檢查 Node、GPU 與主機服務狀態，區分觀察證據與推測原因。
2. 問題可直接修復時，優先採取允許範圍內的修復，避免不必要的 reboot。
3. 必須 reboot 時，先確認影響、使用者通知與 checkpoint，再進入維護流程。
4. 維護失敗時保留狀態，避免尚未恢復健康的節點重新接受工作。
5. 讓不同環境使用一致版本的程式及 skills，啟動帳號與憑證各自管理。

GitHub Issue／GitHub Actions／OpenCode 遠端維運整合屬後續方向，本次未實作。

## 三、原有功能與本次新增範圍

### 3.1 原有功能

既有平台已具備下列功能，這些功能不是本次新增：

| 原有功能 | 用途 |
|---|---|
| Notebook 總覽與單一 Notebook 診斷 | 查詢 Pod、logs、Service、VirtualService 與 PVC 等狀態 |
| PVC 診斷 | 分析儲存綁定、PV 與掛載問題 |
| Namespace 事件查詢 | 查詢近期事件、篩選嚴重性與去重 |
| Kubeflow 登入診斷 | 檢查 Istio、dex、OIDC 與 oidc-authservice 等登入元件 |
| Pod／Deployment 修復 | 刪除 Pod 或觸發 Deployment 重啟 |
| `repair.purge_image` | 清除指定 image cache，不直接更新執行中的 Pod |
| 背景監控 | 定期檢查指定核心 Deployment，可選啟用重啟修復 |
| 帳號／群組查詢 | 查詢 Profile、owner、群組與配額等資訊 |
| 月度用量報告 | 查詢 CPU／GPU 計費用量與費用 |
| 既有排障 skills | Notebook、PVC、登入、Namespace 與全叢集排障流程 |

### 3.2 本次新增功能

本次新增內容分為三類：**5 個 MCP 工具（Tools）、1 個 OpenCode skill，以及維運配套**。
下列項目並非全部都是 skills。

#### A. MCP 工具：實際執行檢查與操作

MCP 工具是 Python 程式提供的可呼叫功能，負責查詢 Kubernetes／主機、
執行修復與檢查操作保護條件。OpenCode 將工具名稱與參數傳給 MCP server 後，
由工具執行並回傳結構化結果。

以下五項都是 MCP 工具，不是 skill：

| MCP 工具名稱 | 功能 | 執行性質 |
|---|---|---|
| `observe.node_diagnose` | Node conditions、GPU 註冊、Pod、Node events、SSH GPU／服務檢查 | 唯讀 |
| `repair.node_auto_repair` | 允許清單內的故障服務修復、異常 NVIDIA device-plugin eviction | 預設 `plan=true` 僅預覽；有修復授權後以 `plan=false` 執行 |
| `observe.node_maintenance_preflight` | 列出受影響工作、儲存風險、候選節點、維護阻擋原因及 checkpoint 提醒 | 唯讀 |
| `repair.node_reboot` | 受控執行 worker 節點維護、重啟與健康驗證 | 預設預覽；執行需明確確認 |
| `repair.node_resume` | 維護失敗後驗證健康並恢復原本排程狀態 | 預設預覽；執行需明確確認 |

工具註冊入口是 `src/kubeflow_mcp/server.py`，Node 維運實作是
`src/kubeflow_mcp/node_ops.py`。重要保護條件由工具程式檢查，不能只靠 skill 文字提醒。

#### B. OpenCode skill：指引工具的使用流程

本次只有一個新增 skill：**`node-maintenance`**。

它是 `SKILL.md` 流程文件，告訴 OpenCode 何時呼叫上述工具、如何判斷證據、
何時需要操作者確認，以及如何回報結果。Skill 載入本身不會修復或重啟節點；
OpenCode 依指引呼叫 MCP 工具後，才會執行對應檢查或操作。

| Skill 名稱 | 用途 | 檔案位置 |
|---|---|---|
| `node-maintenance` | 指引「診斷 → 優先修復 → 必要時取得同意後維護 → 驗證／恢復」流程 | `.opencode/skills/node-maintenance/SKILL.md` |

#### C. 維運配套：設定、權限、測試與文件

這些項目支援工具執行與驗證，不是 MCP 工具，也不是 skills。

| 配套項目 | 用途 | 檔案位置 |
|---|---|---|
| SSH inventory 範本 | 設定 Node 對應的 SSH 位址、帳號、預期 GPU 數及服務清單；不存放密碼或私鑰 | `deploy/nodes.example.json` |
| 節點維護 RBAC | 提供節點 patch 與 Pod eviction 所需的 Kubernetes 權限範本 | `deploy/node-maintenance-rbac.yaml` |
| 32 個模擬測試 | 驗證工具的診斷、確認條件、操作順序與保護機制 | `tests/test_node_ops.py` |
| 設定與操作文件 | 說明主機設定、維護條件及失敗恢復方式 | `deploy/NODE_MAINTENANCE.md` |
| 開發與測試文件 | 說明修改 MCP、共用設定及 OpenCode 測試流程 | `docs/MCP_DEVELOPMENT.md` |

#### 三類項目如何配合

以使用者要求「檢查 cpu-worker-1，能修就先修」為例：

```text
使用者提出需求
  → OpenCode 載入 node-maintenance skill，取得操作流程指引
  → OpenCode 呼叫 observe.node_diagnose 等 MCP 工具
  → MCP 工具透過 Kubernetes API／SSH 執行檢查
  → 工具回傳證據、修復預覽或阻擋原因
  → OpenCode 依 skill 整理回報，必要時取得確認後再呼叫修改工具
```

其中 SSH inventory 提供主機連線設定，RBAC 提供 Kubernetes 操作權限，
測試與文件則用來驗證及說明流程。Skill 是操作指引，MCP 工具是實際執行功能的程式。

## 四、實作流程與工作保護

### 4.1 診斷與修復

工具先讀取 Node conditions、Pod 與事件，再依設定檢查 GPU 資源、`nvidia-smi` 與主機服務。
回傳資訊區分 `findings` 與 `suspected_causes`，避免在缺少證據時直接斷言根因。

自動修復限於設定允許的故障服務，以及已知系統 NVIDIA device-plugin Pod。
主機服務的自動重啟需明確設定 allowlist；有使用者工作時，
會阻擋 kubelet、containerd、docker 的自動重啟。
新增工具本身不會自動啟動常駐 Node 背景巡檢。

### 4.2 節點維護與重啟

```text
診斷 → 優先嘗試直接修復 → 必要時說明 reboot 理由
     → 維護預檢與工作審查 → 操作者明確同意
     → cordon → 尊重 PDB 的 drain → 驗證替代 Pod
     → reboot → 驗證 boot ID／Node／GPU／服務 → 恢復原本排程狀態
```

候選節點清單不保證有足夠資源或符合排程限制；
維護工具需等待本次被驅逐工作的替代 Pod 在其他節點 Ready／Succeeded 後，才繼續 reboot。
重啟後需確認主機 boot ID 已改變、與 Node API 相符，且所需健康檢查通過。
原本已 cordon 的節點，完成後仍保持 cordon。

### 4.3 使用者工作保護

Drain 會終止 Pod 並交由控制器重建，不會直接移轉執行中的程式。
訓練或其他長時間工作仍可能中斷，程式需自行定期保存 checkpoint 到可恢復的持久儲存。

有受影響工作時，執行 reboot 前需確認已通知使用者、checkpoint 可恢復，
並審查受影響 Pod UID。MCP 不會代替使用者程式保存 checkpoint，也不會自動發送通知。

目前 MVP 會阻擋 control-plane、MCP 自己所在主機、無控制器 Pod，
以及本地／臨時資料或節點綁定 PV 等不符合自動維護條件的情境。
工具使用 Eviction API，不透過強制刪 Pod 繞過 PDB。

### 4.4 失敗恢復

維護狀態保存在 Node 的 `kubeflow-mcp/maintenance` annotation，
包含 operation ID、階段、原 boot ID、原排程狀態與 lease。
流程失敗時保持 cordon；修正問題後，可預覽並核准 `repair.node_resume` 恢復。
恢復工具不會重送 reboot。

## 五、OpenCode 與開發環境整合

依 [MCP 開發與測試流程](MCP_DEVELOPMENT.md) 設定本機路徑。把 OpenCode 設定、kubeconfig 及 SSH 金鑰留在使用者管理的外部目錄。

## 六、測試結果

### 6.1 模擬測試

Node 維運共有 32 個模擬測試通過，涵蓋預覽、確認條件、資料保護、
PDB 阻擋、替代 Pod 就緒、維護順序、boot ID 驗證及恢復等情境。
模擬測試不會操作真實叢集，不代表所有操作已完成實機驗證。

### 6.2 維護預檢判讀

檢查 `observe.node_maintenance_preflight` 回報的受影響工作、阻擋原因與 checkpoint 提醒。API 未宣告 GPU 或未設定預期數量時，不能推論主機沒有 GPU。若回報 `node_not_in_inventory`，應先檢查對應 inventory，避免將資料不足當成健康。

## 七、目前限制與待改善項目

1. **缺少 SSH inventory：** 主機 GPU／服務檢查尚未實測，需確認節點位址、登入帳號、
   known_hosts、金鑰與必要的受限 sudo 權限。
2. **儲存判斷較保守：** 目前會阻擋所有辨識到的本地／臨時 volume，
   包括可能可重建的 Istio socket／暫存目錄。需區分可重建暫存與需保留的資料，
   不能直接批次略過現有保護。
3. **GPU 資源對照範圍有限：** 目前以完整 NVIDIA GPU 數量與 `nvidia.com/gpu` 為主；
   MIG、time-slicing 或不同裝置外掛 label 需依現場部署調整。
4. **操作流程未實機驗證：** 真實的服務修復、Eviction／PDB、checkpoint 恢復、
   reboot 後健康驗證與維護失敗恢復，仍需在適合的測試 worker 驗證。
5. **不支援 control-plane reboot：** 本次 MVP 聚焦 worker 維護。
6. **尚未整合 GitHub 遠端流程：** Issue 指令觸發、權限驗證、Actions、PR 與人工確認未實作。

## 八、後續工作安排

| 優先順序 | 工作 | 完成判定 |
|---|---|---|
| 1 | 確認並設定 Node SSH inventory | 能取得主機 boot ID、服務狀態，GPU 節點能取得 nvidia-smi 結果 |
| 2 | 分類維護預檢的儲存阻擋 | 可區分需保留資料與可重建暫存，並有對應測試及操作政策 |
| 3 | 驗證有限範圍的自動修復 | 在測試環境取得故障證據、執行允許修復、確認恢復結果 |
| 4 | 安排 worker 維護實測 | 完成通知與 checkpoint 審查，驗證 drain、reboot 與健康恢復 |
| 5 | 驗證失敗恢復 | 在受控測試中保留 cordon，修正問題後透過 resume 恢復 |
| 6 | 研究 GitHub 整合 MVP | 確定觸發、驗證、執行範圍與人工審查方式 |

每次測試前需重新查詢 Node 與工作負載狀態。

## 九、相關檔案

- [日常 MCP 修改與 OpenCode 測試流程](MCP_DEVELOPMENT.md)
- [Node 維護設定與操作限制](../deploy/NODE_MAINTENANCE.md)
- [MCP 工具入口](../src/kubeflow_mcp/server.py)
- [Node 維運實作](../src/kubeflow_mcp/node_ops.py)
- [OpenCode 維運 skill](../.opencode/skills/node-maintenance/SKILL.md)
- [Node 維運模擬測試](../tests/test_node_ops.py)
- [SSH inventory 範本](../deploy/nodes.example.json)
- [維護 RBAC 範本](../deploy/node-maintenance-rbac.yaml)
