# Node / GPU 定期健診

`kubeflow-node-health` 每 4 小時檢查所有 Kubernetes Node，產生 JSON 與 Markdown 報告並保存歷史。它只做 get/list，**不修復任何東西**；發現異常時只給診斷與建議，要處理時交給 `node-maintenance` skill。

## 檢查項目

| 類別 | 內容 | 例子 |
|---|---|---|
| `node_condition` | Ready、MemoryPressure / DiskPressure / PIDPressure、NetworkUnavailable | `node_not_ready`、`disk_pressure` |
| `scheduling` | cordon、kubeflow-mcp 維護中、系統異常 taint | `node_cordoned`、`node_under_managed_maintenance` |
| `resource` | metrics-server CPU / 記憶體用量對 allocatable 的比例；超標時列出用量前 5 名的 Pod | `high_cpu_usage` |
| `gpu` | `nvidia.com/gpu` capacity / allocatable 與預期清單比對 | `gpu_capacity_below_expected`、`gpu_allocatable_below_capacity` |
| `device_plugin` | GPU 節點上的 NVIDIA device plugin Pod（預設 `kube-system`、`gpu-operator`、`nvidia-device-plugin`，可用 `device_plugin_namespaces` 設定；排除 GPU feature discovery／MPS） | `device_plugin_missing`、`device_plugin_not_ready` |
| `monitoring_data` | 資料缺口：讀不到 metrics、heartbeat 過舊、沒有 Ready condition、讀不到 plugin Pod | `node_metrics_missing`、`device_plugin_status_unknown` |

CPU／記憶體超過門檻（預設 90%）時：一次性的 `check`／CronJob 只有單次取樣，列為 info；常駐的 `serve`／收集器會累計連續超標次數，連續 `usage_sustain_checks`（預設 5）次才升級成 warning，正常一次就歸零。超標的節點會額外讀 `metrics.k8s.io/pods` 與該節點的 Pod，列出用量前 5 名；CronJob 的 RBAC 沒有這兩項權限，讀不到時只記為資料缺口。

`suspected_causes` 的 `confidence` 是每條規則手動給的經驗值（`confidence_basis: heuristic_rule`），只用來排序，沒有用歷史資料校準；報告與網頁顯示為「較可能／可能／證據不足」而不是百分比。

節點狀態依最嚴重的問題決定：`critical` → 🔴、`warning` → 🟡、只有 `info` 或沒有問題 → 🟢。健診本身失敗（API 不通、權限不足、沒有 kubeconfig）時，整體狀態是 `unknown`，不代表節點正常或異常。

每台節點的報告分成 `findings`（證據）、`suspected_causes`（推測與信心分數）、`recommendations`（建議，`auto_executed: false`）。`critical` 節點會帶 `handoff`，指向 `node-maintenance` 的 `observe.node_diagnose`。

## 程式架構

```
src/kubeflow_mcp/node_health/
  collect.py   Kubernetes API 唯讀查詢（Nodes、device plugin Pods、metrics.k8s.io）
  evaluate.py  預期 GPU 設定、健康判斷、異常分類、診斷規則
  report.py    報告 JSON 組裝、Markdown 呈現、兩份報告比較
  history.py   報告保存（history/YYYY/MM/<id>.json|md、latest.*）、保留期限
  cli.py       kubeflow-node-health 指令
```

Pod Ready 判斷重用 `node_ops.py` 的 `_ready`。device plugin 判斷用 `collect.is_device_plugin`：namespace 可設定，並排除 Helm chart 裡同 label 的 GPU feature discovery／MPS DaemonSet。全叢集掃描另外寫成 CLI 而不是 MCP tool，是因為 CronJob 不需要 MCP server，而且 `observe.node_diagnose` 每台都要 SSH，不適合定期跑整個叢集。

## 手動使用

```bash
NH=.venv/bin/kubeflow-node-health
$NH check --output markdown                 # 全部節點，存檔並與上一份比較
$NH check --node gpu-worker-01              # 單一節點（不會更新 latest）
$NH latest --output markdown
$NH list
$NH compare                                 # 最新 vs 上一份成功的完整報告
$NH check --expected-gpus deploy/node-health/expected-gpus.example.yaml --no-save
```

| 環境變數 | 用途 | 預設 |
|---|---|---|
| `NODE_HEALTH_REPORT_DIR` | 報告目錄 | `~/.local/share/kubeflow-mcp/node-health` |
| `NODE_HEALTH_EXPECTED_GPUS` | 預期 GPU 清單（YAML/JSON） | 無 |
| `KUBEFLOW_MCP_NODE_CONFIG` | node-maintenance inventory，補 `gpu_expected` | 無 |
| `NODE_HEALTH_RETENTION_DAYS` | 歷史保留天數 | 90 |
| `NODE_HEALTH_LOG_JSON` | 同 `--log-json` | false |
| `KUBEFLOW_MCP_INCLUSTER` | 使用 ServiceAccount 憑證 | false |

Exit code：`0` 完成（有異常也是 0，避免 Job 被當成失敗重跑）、`1` 達到 `--fail-on` 門檻、`2` 健診無法執行、`3` 參數或設定錯誤。

## 即時網頁

```bash
sudo .venv/bin/kubeflow-node-health serve            # 預設 127.0.0.1:8765，每 60 秒重跑
sudo .venv/bin/kubeflow-node-health serve --interval 30 --port 8800
```

終端機會印出 `http://127.0.0.1:8765/?token=...`。用 VS Code Remote 連線時，VS Code 會自動轉送這個 port，直接點網址即可；其他環境用 `ssh -L 8765:127.0.0.1:8765 dashboard.example.org`。

- 背景定時跑同一套唯讀健診，結果以 Server-Sent Events 推到頁面，不用重新整理。
- 「即時變化」記錄每次跟上一次比較的狀態變化、新問題與恢復；「歷史報告」讀 CronJob／`check` 存下的報告。
- 「立即檢查」會馬上重跑一次（10 秒內不能重複）。即時結果只放在記憶體，不寫入歷史。
- 只監聽 loopback，拒絕其他位址。為隔離共用主機的不同使用者，每次啟動都會產生新的 token：只有拿到終端機網址的人能開啟，換成 HttpOnly cookie 後網址列不再顯示 token。另外檢查 Host header（防 DNS rebinding），POST 需要自訂 header（防跨站觸發）。
- 頁面是 `src/kubeflow_mcp/node_health/static/` 的三個檔案，不載入外部資源。

## 常駐網頁服務（團隊共用）

`deploy/node-health/dashboard/install.py` 把即時網頁改成網站主機上的常駐服務，給團隊用帳號密碼登入。

| 元件 | 身分 | 內容 |
|---|---|---|
| `kubeflow-node-health-collector`（system service） | root | 用 root kubeconfig 每 60 秒跑唯讀健診，寫 `/var/lib/kubeflow-node-health/state.json`，每 4 小時存一份歷史到 `reports/`（保留 90 天）。從 root 擁有的 `/opt/kubeflow-node-health` 執行；沒有任何 capability、系統與家目錄唯讀，只能寫 `/var/lib/kubeflow-node-health` |
| `kubeflow-node-health-web`（user service） | 擁有者帳號 | `serve --state-dir`：只讀狀態檔，**不載入 kubeconfig**；只聽 127.0.0.1，且只接受帶 nginx proxy secret 的請求，同主機其他帳號無法繞過登入 |
| `kubeflow-node-health-https`（user service） | 擁有者帳號 | nginx：HTTPS（自簽憑證，90 天）＋ basic auth |

「立即檢查」只會更新 `requests/check-request` 的時間；收集器看到檔案時間變了就提早檢查，root 不寫入任何使用者可控制的路徑。網頁程式就算被攻破，也拿不到叢集憑證，也改不到 root 執行的程式。

安裝（擁有者帳號，不加 sudo）：

```bash
python3 deploy/node-health/dashboard/install.py            # 產生設定、units，印出 sudo 指令
python3 deploy/node-health/dashboard/install.py --expected-gpus my-expected.yaml   # 一併設定預期 GPU
python3 deploy/node-health/dashboard/install.py credentials   # 查網址、帳密
```

腳本會印出需要 sudo 的步驟（建立目錄、在 `/opt` 安裝 wheel、安裝並啟動收集器），接著用 `systemctl --user enable --now kubeflow-node-health-web.service kubeflow-node-health-https.service` 啟動網頁。程式更新後重跑腳本，再照印出的指令重裝 wheel，最後重啟兩邊服務。

管理者功能（BMC、開機／關機／重啟的 dry-run、OpenCode AI 修復、叢集維運工具、操作紀錄）見 [NODE_MANAGEMENT.md](NODE_MANAGEMENT.md)。

## CronJob 部署（尚未部署）

`deploy/node-health/`：

| 檔案 | 內容 |
|---|---|
| `rbac.yaml` | 專用 ServiceAccount `kube-system/kubeflow-node-health`；nodes / metrics get、list；pods list 只綁在 `kube-system`、`gpu-operator`、`nvidia-device-plugin` |
| `configmap.yaml` | 預期 GPU 清單 |
| `pvc.yaml` | 報告歷史 1Gi PVC，Job 結束後報告仍保留 |
| `cronjob.yaml` | `0 */4 * * *`（Asia/Taipei）、`concurrencyPolicy: Forbid`、`activeDeadlineSeconds: 600`、`backoffLimit: 1`、Job 歷史各保留 6 個、non-root、唯讀 root filesystem |
| `Dockerfile` | 健診映像檔 |
| `kustomization.yaml` | 一次套用上述資源 |

正式部署前：

1. 確認叢集版本 ≥ 1.27（`timeZone` 欄位）；較舊版本刪除 `timeZone`，並把排程換算成 UTC。
2. 確認 device plugin 所在 namespace，讓 `rbac.yaml` 的 RoleBinding 和 ConfigMap 的 `device_plugin_namespaces` 一致；不存在的 namespace（例如沒有 `gpu-operator`）要刪掉對應的 RoleBinding，否則 apply 會失敗。
3. 依實際硬體填寫 `configmap.yaml` 的預期 GPU 清單。
4. 確認 PVC 的 StorageClass（省略則用預設）。
5. 建置並推送映像檔，把 `cronjob.yaml` 的 `REGISTRY/...` 換成實際位置：
   `docker build -f deploy/node-health/Dockerfile -t <registry>/kubeflow-node-health:0.1.0 .`
6. 由操作者確認後套用：`kubectl apply -k deploy/node-health`。
7. 先手動觸發一次並檢查結果：
   `kubectl -n kube-system create job --from=cronjob/kubeflow-node-health node-health-manual-1`
   `kubectl -n kube-system logs job/node-health-manual-1`

## 讀取 CronJob 報告

Job log 會印出 `NODE_HEALTH_REPORT_JSON=<完整報告>`，操作機可以匯入本機歷史，再交給 OpenCode 解讀：

```bash
kubectl -n kube-system logs job/<job-name> | .venv/bin/kubeflow-node-health ingest -
.venv/bin/kubeflow-node-health latest --output markdown
```

PVC 保存完整歷史（預設 90 天）。Job log 只保留最近 6 次。

## 測試

```bash
.venv/bin/python -m pytest tests/test_node_health.py tests/test_node_health_deploy.py -q
```

所有測試都用假的 API 物件，不連線叢集，也不會改動任何節點。`ReadOnlyCore` 只提供讀取方法，程式若呼叫任何寫入 API，測試會直接失敗。部署檔測試會用 Kubernetes client 的 model 定義逐欄位檢查，並確認 RBAC 只有 get/list。
