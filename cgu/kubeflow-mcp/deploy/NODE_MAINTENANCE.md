# K8s Node 維護 MVP

已提供五個 MCP tools，OpenCode 的流程在 `.opencode/skills/node-maintenance/SKILL.md`。
先做 Node/GPU/服務診斷與允許的修復，只有證據支持 reboot 且操作者同意時才進入節點維護。

## 1. 主機檢查設定

以 `nodes.example.json` 的結構建立自己的 inventory，key 必須是 Kubernetes Node 名稱；
`host` 是該主機的 SSH 位址，`user` 為專用操作帳號。範例的 192.0.2.10 不是實際節點。
設定 `KUBEFLOW_MCP_NODE_CONFIG=/absolute/path/to/nodes.json`。
OpenCode 設定範例位置為 `~/.config/opencode/opencode.json`，請將 inventory 保存在專案外。
使用 stdio MCP 時，在這份設定的 `mcp.kubeflow-mcp` 下加入：

```json
"environment": {
  "KUBEFLOW_MCP_NODE_CONFIG": "/absolute/path/to/nodes.json"
}
```

需要操作機既有的 SSH key/agent、預先驗證的 known_hosts，和節點上的 `systemctl`／`nvidia-smi`。
SSH 使用 BatchMode 與 StrictHostKeyChecking，不會詢問密碼或自動接受未知 host key。
工具不接受自由命令、任意 SSH 位址或任意服務名稱；inventory 是管理者信任的設定檔。
主機 boot ID 必須與 Node API 回報相符；也會阻擋 reboot MCP 自己所在主機。

`services` 支援 kubelet、containerd、docker、nvidia-persistenced。
`auto_restart_services` 預設空清單，必須明確啟用要自動修復的項目。
有非系統 namespace 的執行中 Pod 時，禁止自動重啟 kubelet/containerd/docker。
device-plugin 修復限定 kube-system/gpu-operator 中已知 label 的非 Ready DaemonSet Pod，使用 Eviction。
其他 GPU operator labels 需依現場部署補充，不能透過任意 Pod 名稱刪除。

`gpu_expected` 為實際 NVIDIA GPU 數；明確設定才能偵測 API capacity 也一起消失的情況。
此 MVP 對照完整 GPU 的 `nvidia.com/gpu` 與 GPU UUID；MIG／time-slicing 配置需另做 resource 對照，
目前不應對這類節點啟用自動維護。

## 2. 權限

唯讀 Kubernetes 權限可用 `deploy/rbac.yaml`。
需要 device-plugin eviction 或核准的節點維護時，另外套用：

```bash
kubectl apply -f deploy/node-maintenance-rbac.yaml
```

此檔會給 kubeflow-mcp ServiceAccount nodes patch 與 pods/eviction create，
本次開發未對任何叢集套用權限。

主機修復／重啟需要 `sudo -n`，僅授權會使用的固定指令。例如專用帳號的 sudoers
可允許 `/usr/bin/systemctl restart nvidia-persistenced` 和 `/usr/bin/systemctl reboot`；
路徑需依主機實際位置確認。kubelet/containerd/docker 只在選入 allowlist 時另行授權。
不要給專用帳號免密碼的任意 shell。Read-only 檢查不使用 sudo。

## 3. 使用流程

1. `observe.node_diagnose(node_name="實際節點名稱")`。
2. `repair.node_auto_repair(..., plan=true)`，檢視證據及 actions。
3. 使用者已授權自動修復時以 `plan=false` 執行；回傳 `after` 可驗證結果。
4. 修復無效且診斷支持 reboot 時執行 `observe.node_maintenance_preflight`。
5. 處理 blockers、通知使用者，確認 checkpoint 在持久共享儲存且可恢復；取得操作者 reboot 同意。
6. 用下列參數執行，UID 必須來自這次審查的 `affected_work`，不能沿用過期清單：

```json
{
  "node_name": "gpu-worker-01",
  "plan": false,
  "confirm_reboot": true,
  "reboot_reason": "經診斷與非 reboot 修復後，GPU driver 仍無法恢復",
  "checkpoint_confirmed": true,
  "users_notified": true,
  "approved_workload_uids": ["審查過的 Pod UID"],
  "timeout_seconds": 600
}
```

確認欄位由操作者實際確認，MCP 不會代替程式存 checkpoint 或發送通知。
Drain 終止 Pod 並由控制器重建，執行中程式不會直接搬到另一台機器。
emptyDir、hostPath、ephemeral、本地或 node-affinity PV、無控制器 Pod 會阻擋維護。
不支援 control-plane reboot，也不會強制刪 Pod 或跳過 PDB。
candidate nodes 不保證有 CPU/GPU/記憶體容量或符合 affinity；排程器仍是最終判定者。
維護會等待本次被 eviction 的工作出現新 UID，並在其他節點 Ready／Succeeded 後才 reboot。
Job retry/backoff 或 StatefulSet placement 可能阻擋這一步，此時保持 cordon 並回報。

## 4. 成功與失敗驗證

Reboot 後必須看到新的主機 boot ID，並與 Node API 一致，再確認 Node conditions、服務、GPU
與 device-plugin 正常才恢復排程。原本已 cordon 的 Node 不會被自動 uncordon。
失敗時 Node 保持 cordon，`kubeflow-mcp/maintenance` annotation 保存 operation ID、stage、
原 boot ID、原排程狀態與 lease，MCP 重新啟動後也能讀取。

修正剩餘問題後，用 `repair.node_resume(plan=true)` 預覽，取得操作者確認後用
`plan=false, confirm_resume=true` 恢復。若之前已發出 reboot，仍需證明 boot ID 改變。
工具本身回報失敗會釋放 lease；程序意外停止時，需等 lease 到期才可 resume。
`node_resume` 只恢復排程，不會重送 reboot；仍不健康時不會清除維護狀態。

工具的 `timeout_seconds` 是 drain／replacement／reboot 等待上限，API 與 SSH 呼叫有各自期限，
因此實際耗時可能略長。OpenCode 的單次 tool timeout 應覆蓋整個操作時間；
客戶端取消不代表後端已停止，先檢查維護狀態，避免重複呼叫。
可將 OpenCode 的 MCP timeout 設為 2,100,000 ms，涵蓋工具允許的最長等待 1,800 秒及檢查時間。
OpenCode 1.15.13 的 [MCP 實作](https://github.com/anomalyco/opencode/blob/v1.15.13/packages/opencode/src/mcp/index.ts)
會把 per-server timeout 也傳給 `callTool`；若使用其他版本，需確認實際呼叫期限。

## 5. 本地驗證

```bash
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest tests/test_node_ops.py -q
opencode mcp list
opencode
```

請確認執行帳號可讀取專案的 `.opencode/skills` 及外部 MCP 設定。
以上測試使用模擬 API/SSH，不會操作正式 Node；上線前需在測試 worker 驗證現場的
GPU、服務名稱、controller、PDB、儲存與 checkpoint 恢復方式。

參考：[Kubernetes 安全 drain](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/)、
[Eviction API](https://kubernetes.io/docs/concepts/scheduling-eviction/api-eviction/)、
[OpenCode MCP 設定](https://docs.opencode.ai/docs/mcp-servers/)。
