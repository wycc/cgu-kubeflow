---
name: node-health-check
description: Read-only Kubernetes Node 健診與報告解讀：全部節點健康狀態、Ready/Conditions/cordon、GPU capacity/allocatable 與預期 GPU 清單、NVIDIA device plugin、每 4 小時 CronJob 健診報告、最近一次報告、歷史比較。Use when the user asks for a node health check / 健診 / 節點總覽 / GPU 數量是否正確 / 健診報告 / 跟上次比較；單一節點的修復、drain、reboot 交給 node-maintenance。
compatibility: opencode
---

# Node 健診（只診斷，不修復）

健診程式是 `kubeflow-node-health`（`src/kubeflow_mcp/node_health/`），與這份 skill 解耦：CronJob 每 4 小時跑一次，操作者也能手動跑。它只用 Kubernetes API 的 get/list，**不會** cordon、drain、reboot 或修改任何資源。

```bash
MCP_DIR="$(git rev-parse --show-toplevel)/cgu/kubeflow-mcp"
NH="$MCP_DIR"/.venv/bin/kubeflow-node-health
```

報告預設存在 `~/.local/share/kubeflow-mcp/node-health/`（可用 `--report-dir` 或 `NODE_HEALTH_REPORT_DIR` 改），`latest.json`/`latest.md` 是最新一份完整報告，`history/YYYY/MM/` 保存全部歷史。

## 操作

| 使用者要的 | 指令 |
|---|---|
| 現在跑一次全部節點健診 | `$NH check --output markdown` |
| 只看某台 Node | `$NH check --node <node> --output markdown`（可重複 `--node`） |
| 最近一次報告 | `$NH latest --output markdown`；要細節用 `--output json` |
| 列出歷史報告 | `$NH list --limit 20` |
| 跟上一次比較 | `$NH compare`（最新 vs 上一份成功的完整報告）；指定：`--from <id> --to <id>` |
| 看某一份舊報告 | `$NH show <report_id> --output markdown` |
| 讀 CronJob 在叢集內產生的報告 | 見下方「CronJob 報告」 |
| 想要即時更新的網頁 | 常駐版：`python3 "$MCP_DIR"/deploy/node-health/dashboard/install.py credentials` 查網址；臨時版：請使用者自己執行 `sudo $NH serve`。不要替使用者啟動或停止服務 |

`check` 的 exit code：`0` 健診完成（有異常也是 0）、`2` 健診無法執行（API 不通、權限不足、沒有 kubeconfig）、`3` 參數或預期 GPU 設定錯誤。

device plugin 預設在 `kube-system`、`gpu-operator`、`nvidia-device-plugin` 找（認 DaemonSet 的 `app=nvidia-device-plugin-daemonset`、`app.kubernetes.io/name=nvidia-device-plugin`、`name=nvidia-device-plugin-ds`，排除 GPU feature discovery／MPS），其他 namespace 用設定檔的 `device_plugin_namespaces` 指定。`device_plugin_missing` 時先確認 plugin 是不是裝在沒被搜尋的 namespace，再下結論。

預期 GPU 清單：`--expected-gpus <file>` 或 `NODE_HEALTH_EXPECTED_GPUS`，格式見 `deploy/node-health/expected-gpus.example.yaml`。沒列到的節點會用 `KUBEFLOW_MCP_NODE_CONFIG`（node-maintenance 的 nodes.json）的 `gpu_expected`。兩者都沒有時，只比對 capacity 與 allocatable，不判斷「GPU 數量是否符合預期」，回答時要說明這點。

### CronJob 報告

CronJob（`kube-system/kubeflow-node-health`）把報告寫在 PVC，並把完整 JSON 以 `NODE_HEALTH_REPORT_JSON=` 印到 log。操作機用唯讀指令匯入本機歷史後再解讀：

```bash
kubectl -n kube-system get jobs -l app.kubernetes.io/name=kubeflow-node-health --sort-by=.metadata.creationTimestamp
kubectl -n kube-system logs job/<job-name> | $NH ingest -
$NH latest --output markdown
```

Job log 只保留最近 6 次（約 24 小時）；更久的歷史在 PVC 上，需要時請操作者決定如何讀取（例如掛載 PVC 的唯讀 Pod），不要自行建立資源。

## 解讀流程

1. 先講整體狀態與摘要（Node 數、正常／警告／異常、GPU 預期／capacity／allocatable）。`overall_status: unknown` 或有 `error` 表示健診沒跑成功：說明 `error.reason`，**不可**說節點正常或異常。
2. NotReady 要分清楚：`node_ready_unknown`（Ready=Unknown）是 kubelet 停止回報，GPU 數字會標為舊值；`node_not_ready`（Ready=False）代表 kubelet 還在回報，原因寫在 evidence 的 `condition_message`（例如 PLEG 不健康是 container runtime 問題），不要說成節點失聯。若 `since`（last_transition_time）很新但上一份報告也是 NotReady，代表狀態在跳動。
3. 依嚴重度列出問題節點。每台節點分三層回答，不要混在一起：
   - `findings`：證據（code、message、evidence）
   - `suspected_causes`：解讀，明說「推測」。`confidence` 是規則經驗值（`confidence_basis: heuristic_rule`），不是機率，不要說成「70% 機率」，用「較可能／可能／證據不足」描述
   - `recommendations`：建議，全部 `auto_executed: false`，只是建議
4. 用量超標：`evidence.sustained` 為 false（單次取樣或連續次數未達 `required_checks`）時要說明可能只是短暫高峰；有 `top_pods` 時指出用量來源的 Pod，沒有時說明來源未知。GPU 叢集上 CPU 吃滿常是訓練／資料前處理的正常負載，先確認是否符合預期。
5. `data_gaps` 與 `category: monitoring_data` 的問題代表「無法判斷」，不是故障。例如 metrics-server 不存在、讀不到 device plugin Pod、heartbeat 過舊。
6. GPU 判讀：
   - `gpu_capacity_below_expected` / `gpu_resource_missing` 搭配 device plugin 異常：多半是 plugin 沒把 GPU 註冊上去。
   - capacity 不足但 plugin Ready：可能是 driver、掉卡，或預期清單本身寫錯。
   - `gpu_allocatable_below_capacity`：plugin 把部分 GPU 標為 unhealthy。
   - 以上都只是 API 層證據；要確認還是得看主機上的 nvidia-smi（交給 node-maintenance）。
7. 比較歷史時，說明新出現、已恢復、持續存在的問題，以及 GPU 數量變化。單一節點的報告只會跟同一台節點比較，不代表其他節點已恢復。

## 與 node-maintenance 的分工

- 這份 skill：全叢集定期健診、報告、歷史比較、初步診斷。
- `node-maintenance`：單一節點深入診斷（SSH 讀 nvidia-smi、systemctl）、受控修復與維護。
- 節點狀態為 `critical` 時，報告會帶 `handoff: {skill: node-maintenance, first_tool: observe.node_diagnose}`。使用者想進一步處理時，載入 `node-maintenance`，從它的第 1 步 `observe.node_diagnose(node_name)` 開始，並依該 skill 的確認流程進行。
- `node_under_managed_maintenance`（info）代表 kubeflow-mcp 維護流程正在進行或尚未完成，請轉 node-maintenance 的 `repair.node_resume(plan=true)` 預覽，不要建議直接 uncordon。

## 界線

- 不執行 `kubectl apply/delete/patch/cordon/drain/uncordon`、reboot、shutdown、修改 RBAC 或重啟服務；需要時只提出建議，並轉交 node-maintenance 或請操作者確認。
- 部署 CronJob（`deploy/node-health/`）屬於正式環境變更，必須由操作者明確同意後自行執行。
- 不把健診程式的資料不足解讀為硬體故障，也不推論需要 reboot。
- 回答使用使用者的語言，並附上報告 id 與產生時間，讓對方知道資料有多新。
