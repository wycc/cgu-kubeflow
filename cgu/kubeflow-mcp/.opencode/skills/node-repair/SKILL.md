---
name: node-repair
description: Check one Kubernetes Node end to end and repair what can be repaired safely - Ready/conditions, kubelet and container runtime, GPU and device plugin, Pods stuck starting or terminating, NFS mount failures, leftover maintenance records. Evidence first, smallest repair first, every change previewed with plan=true; reboot is handed to node-maintenance. Use when the user names a Node and wants it checked and fixed (檢測並修復 Node、Node 異常、Node 上的 Pod 卡住).
compatibility: opencode
---

# Node 檢測與修復

一次處理一台 Node：**檢測 → 判斷原因 → 從最小的修復開始 → 驗證**。需要重啟時交給 `node-maintenance`，這份 skill 不自己做 cordon、drain 或 reboot。

## When to use me

- 使用者指定一台 Node，說它異常、要「檢查並修好」
- Node 監控平台的警告或異常（例如 `device_plugin_restarting`、`node_not_ready`、`pods_stuck_starting_on_node`）
- 某台 Node 上的 Pod 一直 ContainerCreating、刪不掉，或掛載失敗

不適用：

- 全部節點總覽、定期健診、和上次比較 → `node-health-check`
- 單一 Notebook 打不開 → `notebook-triage`；PVC 本身的問題 → `pvc-triage`
- 誰占用 GPU、停止閒置 Notebook → `gpu-resource-triage`
- 已確定要重啟、drain，或要恢復中斷的維護 → `node-maintenance`

## 原則

- **先證據、後結論**：每個判斷都要指出是哪個欄位或事件支持的。證據不足就說「尚未確認」，不要猜。
- **從最小的修復開始**：能只動一個 Pod 就不動服務，能不重啟服務就不重啟 Node。
- **一律先 plan**：所有 `repair.*` 先用 `plan=true` 預覽，說明會做什麼、影響誰、怎麼回復。
- **依風險取得同意**（見 AGENTS.md）：
  - L0（單一 Pod 重建、已停掉的服務重啟）：使用者已說「幫我修」就可以直接執行，事後回報。
  - L1（批次重建同一個 namespace 的工作）：先說明影響與回復方式，使用者沒反對就繼續。
  - L2（cordon、drain、reboot、uncordon、停止使用者的 Notebook）：一定要使用者明確同意。
- **不繞過保護**：不強制刪除 Pod（`--force --grace-period=0`），不刪 `kubeflow-mcp/maintenance` annotation，不用 kubectl 或 shell 繞過 MCP 的維護保護、PDB 或 checkpoint 確認。
- **主機上的修復由人來做**：MCP 只能讀主機狀態，並重啟清單內已停掉的服務。網路、磁碟、driver 這類主機問題，給操作者可以照著執行的指令，不要自己宣稱已修好。

## Workflow

### 1. 確認目標

- 從訊息取得 Node 名稱；沒有就先問，不要猜。
- control-plane Node、執行 MCP 的主機不能由這份流程重啟；其他修復仍可做，但要特別小心，因為會影響整個叢集。

### 2. 檢測

呼叫 `observe.node_diagnose(node_name)`，整理成下面這張表再往下判斷：

| 項目 | 看哪裡 |
|---|---|
| Ready 與壓力 | `findings.conditions`（Ready、MemoryPressure、DiskPressure、PIDPressure、NetworkUnavailable 及其 `message`） |
| 穩定度 | `findings.ready_history`、`history_signals`（`node_ready_flapping`、`recently_recovered_from_not_ready`） |
| 主機 | `findings.host`：`status`、`ssh_target`、`reason`、`boot_id`、`services.*.active`、`gpu` |
| GPU | `findings.gpu`（expected／capacity／allocatable）與 device plugin Pod |
| 卡住的 Pod | `findings.pods_not_starting`、`findings.pods_stuck_terminating`（先看 `total` 與 `by_namespace`） |
| 排程與維護 | `findings.unschedulable`、`findings.maintenance` |
| 事件 | `findings.events`（看 `count` 與 `last_time`，持續發生的事件不會過期） |

- 主機欄位 `host.status` 不是 `OK` 時，先說明原因（`reason` 與 `ssh_target`），**不能**把「讀不到」解讀成「壞掉」。
- 當下 Ready=True 但有 `node_ready_flapping`，不能說節點健康。
- `findings.pods` 很長時，只引用跟問題有關的 Pod。

### 3. 判斷原因

依症狀對照下表，找出最可能的原因與對應的修復。一台 Node 可能同時有好幾個問題，先處理會影響最多工作的那一個。

| 症狀（證據） | 最可能的原因 | 修復（由小到大） |
|---|---|---|
| Ready=Unknown、`kubelet_stopped_reporting`，且 `host.status` 不是 OK | 主機當機、網路斷線或關機 | MCP 無法處理；請人用 BMC 或到現場確認。不要等待後自動重啟 |
| Ready=False，`host.services.kubelet.active=false` | kubelet 停了 | `repair.node_auto_repair`（只重啟已停掉、且在 allowlist 的服務；有使用者工作時會擋下 kubelet／runtime 重啟） |
| `PLEG is not healthy`、多個 `pods_not_starting`、事件有 `FailedCreatePodSandBox`／`context deadline exceeded` | container runtime 卡住 | runtime 已停：`repair.node_auto_repair`；還在跑但卡住：MCP 不會重啟執行中的服務，評估是否交給 `node-maintenance` 重啟 |
| `pods_stuck_terminating` 很多 | kubelet／runtime 清不掉容器 | 不要強制刪除（只會掩蓋問題）。查 owner 是否不斷建立新 Pod；持續發生就交給 `node-maintenance` |
| 單一或少數 Pod `ContainerCreating`，事件是 `FailedMount` 且掛 NFS | 這台主機連不到 NFS 伺服器 | 見下方「NFS 掛載失敗」 |
| 單一 Pod `ContainerCreating`／`CrashLoopBackOff`，其他 Pod 正常 | 這個工作自己的問題（image、設定、PVC） | 交給 `pod-log-triage`、`pvc-triage` 或 `notebook-triage`，不是 Node 的問題 |
| DiskPressure | 映像或 log 把磁碟塞滿 | 見下方「主機上的處理」；特定舊映像可用 `repair.purge_image`（plan） |
| MemoryPressure／PIDPressure | 某個工作用太多記憶體或行程 | MCP 沒有每個 Pod 的記憶體用量：請操作者用 `kubectl top pod -A --sort-by=memory` 找出占用者，通知擁有者；不要自行停掉使用者工作 |
| NetworkUnavailable、`NetworkPluginNotReady` | 這台的 CNI（calico）Pod 異常 | 讀 calico Pod 的 log；它是 DaemonSet，CrashLoop 時 `repair.delete_pod`（L0）讓它重建 |
| `allocatable` < `capacity` 或 GPU 數量為 0，`host.gpu.status=healthy`（nvidia-smi 看得到） | device plugin 沒註冊 GPU | `repair.node_auto_repair`（會 evict 非 Ready 的 device plugin Pod） |
| `host.gpu.status=unhealthy`（nvidia-smi 失敗或數量不對） | driver 或硬體 | MCP 無法處理；不要重載 driver 或 GPU reset。請人檢查 `nvidia-smi`、`dmesg` |
| `device_plugin_restarting`，但 plugin 目前 Ready、GPU 數量正確 | plugin 曾反覆重啟，目前已恢復 | 用 `observe.pod_logs(..., previous=true)` 看上次為何結束；重啟次數不再增加就只要觀察，不用修 |
| `findings.maintenance` 有值，`lease_expires_at` 已過期或為 0，Node 健康 | 先前維護流程中斷，留下的紀錄 | `repair.node_resume(plan=true)` 預覽；同意後 `confirm_resume=true, plan=false`（L2） |
| `findings.maintenance` 有值，lease 還沒到期 | 另一個維護流程正在進行 | 等它結束或到期，不要動 |
| `unschedulable=true`，沒有 maintenance 紀錄 | 有人手動 cordon | 先問是誰、為什麼 cordon；MCP 沒有單純 uncordon 的工具，見下方「能力不足時」 |

### 4. 修復

1. 選出這次要做的修復，先呼叫對應工具的 `plan=true`，用一句話說明：會做什麼、影響哪些 Pod 或使用者、怎麼回復、風險等級。
2. 依風險等級取得同意後，才用 `plan=false` 執行。
3. 一次只做一個修復，做完就進入第 5 步驗證；沒有改善不要再加碼重試同一個動作。

各工具的重點：

- `repair.node_auto_repair(node_name, plan=true)`：只會重啟 inventory 允許、且目前已停掉的服務，或 evict 非 Ready 的 GPU device plugin。它不會重啟 Node，也不會驅逐使用者的工作。看 `actions` 與 `blocked_actions`（例如 `active_user_work`）。Node 上有 maintenance 紀錄時它會回 `maintenance_in_progress` 並拒絕，先處理紀錄。
- `repair.delete_pod(namespace, pod_name, plan=true)`：一般刪除（不是強制刪除），只用在有控制器會重建的 Pod。不要用在 `pods_stuck_terminating`，也不要用在使用者的 Notebook（改用 `gpu-resource-triage` 的停止流程）。
- `repair.node_resume(node_name, plan=true)`：確認主機健康、boot ID 與維護紀錄相符後，才恢復原本的排程狀態並清除紀錄；條件不成立時它會拒絕，不要繞過。
- 需要重啟 Node：停下來，說明為什麼小的修復不夠，然後改用 `node-maintenance` 的流程（preflight、通知使用者、checkpoint、逐一審查受影響的工作）。

### 5. 驗證

- 修復後再呼叫一次 `observe.node_diagnose(node_name)`，和第 2 步的表逐項比較：哪些恢復了、哪些還在。
- 修卡住的 Pod 時，確認新的 Pod 已經 Running／Ready，舊的已消失。
- 只有在證據顯示恢復時才說「已修好」；看不出來就說「已執行，尚未確認恢復」，並說明要再觀察什麼。

## NFS 掛載失敗

若 Pod 卡在 ContainerCreating，且 NFS 卷出現 `FailedMount`，先確認同一個 NFS 在其他節點能否掛載。若只有單一節點失敗，可檢查網段遮罩與鄰居快取是否符合預期。

判斷步驟：

1. 用 `observe.namespace_recent_events(namespace, since_minutes=120, severity=["Warning"])` 確認是 `FailedMount`，並記下 NFS 伺服器位址與路徑。
2. 用 `observe.pvc_diagnose(namespace, pvc_name)` 確認 PV 後端是 NFS。
3. 比對：同一個 PV／NFS 伺服器在其他 Node 上的 Pod 是否正常。只有這台失敗，才是這台主機的網路問題。

MCP 無法修主機網路。請操作者登入這台 Node 執行（先查、後改）：

```bash
ip neigh show <NFS 伺服器 IP>          # 看 MAC 是否和其他 Node 學到的一樣
ip -4 addr show                         # 看網段遮罩是否和其他 Node 一致
rpcinfo -p <NFS 伺服器 IP>; showmount -e <NFS 伺服器 IP>
sudo ip neigh flush to <NFS 伺服器 IP>  # MAC 錯誤時清掉，讓主機重新學
```

修好後，卡住的 Pod 通常會自行重試掛載；超過幾分鐘仍卡住，再用 `repair.delete_pod`（plan）讓控制器重建。

## 主機上的處理

MCP 讀得到主機狀態，但不能在主機上執行任意指令。遇到下列情況，給操作者指令清單，並標明「需人工執行，尚未執行」：

- 磁碟滿：`df -h /var/lib`、`sudo crictl rmi --prune`（或 `docker image prune`）、`sudo journalctl --vacuum-size=1G`
- runtime 卡住但沒有停：`sudo systemctl status <containerd|docker>`、`journalctl -u <service> -n 200`
- GPU：`nvidia-smi`、`sudo dmesg | grep -i -E 'nvrm|xid'`
- Node 重啟後沒回來：請有 BMC 權限或在現場的人處理

## 讀不到主機時

`findings.host.reason` 是 `node_not_in_inventory` 時，代表這裡沒有主機清單和 SSH 金鑰。這時 `repair.node_resume`、服務重啟和 reboot 都會被拒絕，不要重試，也不要自己連線主機或執行器的 socket。請操作者用管理者登入 Node 監控平台，在該 Node 卡片按「檢查主機」；要清除遺留的維護紀錄就按「清除維護紀錄…」。只有平台允許的 worker Node 才有這些按鈕。

## 能力不足時

MCP 沒有對應的修復工具時（例如手動 cordon 後要 uncordon），可以在**使用者明確同意後**改用 kubectl，但回報必須標示：

- `fallback_used: true`
- `fallback_reason: capability_gap`
- `fallback_actions: [實際執行的指令]`

維護相關的保護不屬於能力不足：maintenance annotation、drain、reboot 一律走 MCP 工具，不能用 kubectl 繞過。

## 回報格式

- **結論**：一句話，這台 Node 現在是否正常、主要問題是什麼
- **findings**：第 2 步的表，只列有問題或和結論有關的項目
- **suspected_causes**：原因與信心，證據不足要明說
- **actions**：實際執行的修復（工具、參數、結果）；只預覽的標明「plan」
- **risk**：L0／L1／L2 與影響範圍
- **result**：驗證後的狀態，哪些恢復、哪些還在
- **需人工處理**：MCP 做不到、要操作者執行的事項
- **fallback_used**：是否用了 MCP 以外的方式，有的話附原因與指令

回答使用使用者的語言。
