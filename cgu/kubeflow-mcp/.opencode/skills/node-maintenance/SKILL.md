---
name: node-maintenance
description: Diagnose and repair Kubernetes worker Node, GPU and host service failures. Prefer non-reboot repairs; perform approved cordon/drain/reboot/uncordon with checkpoint review and recovery.
compatibility: opencode
---

## Workflow

1. 呼叫 `observe.node_diagnose(node_name)`。先報告 Node conditions、GPU capacity/allocatable、主機 nvidia-smi、systemctl、Node events 與異常 device-plugin Pod 的證據，再說明推測原因。
   - 不要只看當下的 Ready。讀 `findings.ready_history` 與 `history_signals`：`node_ready_flapping` 代表反覆 NotReady，要報告起始時間、次數、每日頻率與最近一次時間，並用 Ready condition 的 `message`（例如 `PLEG is not healthy`）說明原因。當下 Ready=True 時，不能據此下「節點健康」的結論。
   - `findings.pods_not_starting`（`pods_stuck_starting_on_node`）是已排到這台 Node、卻超過 5 分鐘仍未啟動的 Pod。先把它當成可能的 container runtime 症狀，查這些 Pod 的 events（`FailedCreatePodSandBox`、`context deadline exceeded`、長時間 `ContainerCreating`），再判斷是節點問題還是各自的工作負載問題。
   - `findings.pods_stuck_terminating`（`pods_stuck_terminating_on_node`）是刪除期限已過仍未結束的 Pod，是 kubelet／runtime 無法完成清理的強烈證據。報告總數、`by_namespace` 與最久時間；若某個 namespace 不斷有新 Pod 被建立又卡住，要指出是哪個控制器（看 Pod 的 owner）在持續建立，這可能讓節點狀況惡化。不要用強制刪除 Pod 繞過，那只會掩蓋 runtime 的問題。
   - `findings.pods` 會列出節點上所有 Pod，數量多時輸出很長；先看上面的分組統計與 `history_signals`。
   - `history_signals` 不影響 `result`，也不是 reboot 的充分理由；它是「要不要繼續查主機」的證據。主機層證據 unavailable 時，要說明需要 SSH inventory 或人工登入主機確認。
2. 若主機檢查 unavailable，說明缺少 inventory／SSH 設定或連線失敗。不可把資料不足解讀為 GPU 壞掉或需要 reboot。
3. 呼叫 `repair.node_auto_repair(node_name, plan=true)` 預覽。使用者已要求自動修復時，可直接接著傳 `plan=false` 執行允許的修復，不要反覆要求確認。工具只會重啟 allowlist 中已失敗的服務，或 eviction 非 Ready 的系統 GPU device-plugin；有使用者工作時會阻擋 kubelet/containerd/docker 重啟。
4. 以工具回傳的 `after` 及必要的 `observe.node_diagnose` 驗證結果。修復未成功時，解釋剩餘證據；不可無限重試、重載 GPU driver、GPU reset 或直接 reboot。GPU 不見也可能是 driver/plugin/權限問題，不能單憑這個症狀斷言 reboot 必要。
5. 只有證據和診斷支持 reboot 時，呼叫 `observe.node_maintenance_preflight` 或 `repair.node_reboot(plan=true)`。列出 `blockers`、`affected_work`、candidate nodes 及替代 Pod 容量不保證的限制。MVP 不支援 control-plane、MCP 自己所在主機、無控制器 Pod、emptyDir/hostPath/ephemeral 資料或節點綁定的 PV；不得用強制刪除繞過。
   preflight 回 `status: FAIL`、`reason: preflight_query_failed` 時，工作狀態是未知（`affected_work: null`、`workloads_known: false`），不可當成「沒有工作」；回報 `failed_step` 與 `error.query`／`error.api_status`（例：pods list 403），不要提議 reboot。`repair.node_reboot` 失敗時同樣回報 `failed_step`；cordon 後失敗會保留 `kubeflow-mcp/maintenance`（含 `restore_schedulable`），只用 `repair.node_resume` 恢復。
6. 在任何 cordon/drain/reboot 前取得操作者明確同意。說明 drain 會終止並重建 Pod，不是移轉執行中的程式；要求通知受影響使用者，將 checkpoint 寫入持久共享儲存，並確認程式能從 checkpoint 恢復。工具不會自行通知或儲存 checkpoint，不能宣稱已完成。
7. 只有真人確認後，才呼叫 `repair.node_reboot(plan=false, confirm_reboot=true, reboot_reason=...)`。若 `affected_work` 非空，還需傳 `users_notified=true`、`checkpoint_confirmed=true`，以及逐一審查後的 `approved_workload_uids`。這些欄位代表操作者實際確認，不能由 agent 根據 Pod 狀態自行填 true。
8. 工具執行 cordon、尊重 PDB 的 Eviction、等待舊 Pod 消失與替代 Pod 在其他節點 Ready、reboot、驗證新的 boot ID/Node Ready/GPU/服務，最後恢復原本排程狀態。原本已 cordon 的節點保持 cordon。
9. 失敗時回報已完成的 actions、maintenance stage 和阻擋原因。Node 保持 cordon；先修正剩餘問題，再呼叫 `repair.node_resume(plan=true)` 預覽，取得操作者同意後用 `confirm_resume=true, plan=false` 恢復。若其他程序的 maintenance lease 還有效，等待它結束或到期，不要刪 annotation 繞過保護。`node_resume` 不會重新 reboot。

## Boundaries

- MCP 是執行與保護層，這份 skill 是 OpenCode 的排障流程。
- 所有 repair 預設 plan=true。既有自動修復授權只適用於低風險修復，不能當作 reboot 同意。
- 執行耗時維護時，OpenCode 的工具呼叫期限需覆蓋 `timeout_seconds` 與 API/SSH 檢查時間。取消或客戶端逾時不代表後端已停止，先檢查 annotation 與狀態，不要重送 reboot。
- 不用 shell fallback 繞過 maintenance guards、PDB 或 checkpoint 確認。
- 報告包含 findings、suspected_causes、actions、risk、result、fallback_used，並明確說明尚未驗證的部分。

## 與 node-repair 配合

- 「Node 壞了，幫我查並修」這類從症狀開始的請求，先用 `node-repair` 判斷原因並做不需重啟的修復；它判斷需要重啟時才轉到這份 skill 的第 5 步。
- 從 `node-repair` 轉來時，重新呼叫 `observe.node_maintenance_preflight` 取得最新狀態，不要沿用它之前的結果。

## 與 node-health-check 配合

- 定期健診與全叢集節點總覽由 `node-health-check` 負責（`kubeflow-node-health` 報告），這份 skill 只處理單一節點的深入診斷與維護。
- 使用者帶著健診報告的 `handoff`（`critical` 節點）來時，照上面 Workflow 從第 1 步 `observe.node_diagnose` 重新取得最新證據；健診報告可能已過時，只能當參考，不能代替確認。
- 維護完成後，可以建議執行 `kubeflow-node-health check --node <node>` 留下一份健診紀錄，方便之後比較。
