# Node 管理平台（BMC、電源、OpenCode AI 修復）

在 [Node 健診網頁](NODE_HEALTH.md) 上加入管理者功能：每個 Node 卡片有 **BMC / 開機 / 關機 / 重啟 / AI 修復**；「GPU 與閒置 Notebook」區列出誰占用 GPU、哪些 Notebook 可能閒置，並可停止 Notebook；「叢集維運工具」區可直接在 OpenCode 開啟對應 skill 的工作階段。所有操作寫入操作紀錄。

> **開機、關機只有模擬模式（dry-run）**：會做前置檢查並演練流程，但不會對 Kubernetes、主機或 BMC 送出任何指令，正式執行需要 BMC，見〈電源控制的正式做法〉。
> **重啟**在部署〈重啟執行器〉後會實際執行（cordon → drain → SSH reboot → 驗證 → uncordon）；沒部署時同樣是模擬。
> **停止 Notebook** 要執行器加上 `--notebook-stop` 並套用 `rbac-notebooks.yaml` 才會實際執行；否則是模擬。

## 架構

```
瀏覽器 ──HTTPS + basic auth──> nginx（使用者服務） ──proxy secret + 登入帳號──> serve --state-dir（127.0.0.1）
                                                                                │  讀 state.json、workloads.json（root 收集器寫）
                                                                                │  讀 bmc.yaml（管理者維護）
                                                                                │  寫 audit.jsonl（0600）
                                                                                ├─> OpenCode 後端 127.0.0.1:41004（同帳號、basic auth）
                                                                                └─> 重啟執行器 /run/kubeflow-node-power/power.sock
                                                                                      （kubeflow-node-power 帳號：維護 kubeconfig、SSH 金鑰、nodes.json）
```

| 程式 | 內容 |
|---|---|
| `node_health/management.py` | BMC 設定載入與驗證、操作紀錄、電源操作前置檢查與 dry-run |
| `node_health/opencode.py` | OpenCode API 用戶端、叢集維運工具清單、提示產生 |
| `node_health/power_executor.py` | 重啟執行器服務（含選用的停止 Notebook）與網頁用的 socket client |
| `node_health/notebooks.py` | 收集器的 `workloads.json` 更新、網頁讀檔、停止 Notebook 的前置檢查與 dry-run |
| `node_health/web.py` | `AdminTools` 與管理 API；所有管理 API 在後端檢查管理者身分 |
| `node_health/static/` | Node 卡片操作列、確認對話框、AI 修復面板、維運工具區、操作紀錄 |

## 權限

身分沿用 nginx basic auth：管理者帳號是 `nodeadmin`（`install.py --admin-user` 可改名，密碼不變），其他帳號（`nodeuser` 團隊帳號，`install.py --team-user` 可改名，密碼不變）唯讀。

| 功能 | 團隊帳號 | 管理者 |
|---|---|---|
| Node 基本狀態、叢集告警、即時變化、歷史報告、立即檢查 | ✅ | ✅ |
| 節點管理詳情、終端機、BMC、電源操作、AI 修復、維運工具、GPU 與閒置 Notebook、操作紀錄 | ❌（API 回 403，頁面也不顯示） | ✅ |

GPU／Notebook 清單寫在獨立的 `workloads.json`，不放進健診報告：報告歷史團隊帳號看得到，清單含每個使用者的 namespace。

後端只在 proxy secret 正確時才信任 nginx 傳來的 `X-Node-Health-User`；POST 另需自訂 header `X-Node-Health: 1`（強制 CORS preflight，防跨站觸發）。

## BMC

1. 複製 `deploy/node-health/bmc.example.yaml` 到 `~/.config/kubeflow-node-health-web/bmc.yaml`，`chmod 600`，填入實際 BMC 位址。
2. 重跑 `python3 deploy/node-health/dashboard/install.py`（會自動帶 `--bmc-config`），再 `systemctl --user restart kubeflow-node-health-web`。

安全設計：

- 「BMC ↗」連到 `/api/nodes/<node>/bmc`，後端只會 302 到 `bmc.yaml` 裡該 Node 的位址；請求參數不能指定網址，所以沒有 open redirect。
- 只接受 `https://`；網址不能含 `user:password@`，設定檔出現 `username`／`password`／`token` 等欄位會拒絕載入。帳密只在 BMC 登入頁輸入。
- 設定檔若可被其他帳號寫入（group/other writable）會拒絕載入。設定錯誤只停用 BMC 功能並在頁面顯示，不影響監控。
- 團隊帳號拿不到 BMC 位址（`/api/admin` 只回傳 vendor／note，不回傳網址）。
- **只用新分頁，不用 iframe**：多數 BMC 會送 `X-Frame-Options`／CSP 禁止內嵌，自簽憑證在 iframe 內也無法讓使用者接受；本頁 CSP 是 `frame-ancestors 'none'`，內嵌第三方頁面也會擴大攻擊面。

## 電源操作（dry-run）

流程：按下按鈕 → 後端回傳前置檢查（`GET /api/nodes/<node>/power-plan?action=`）→ 對話框最上方是摘要（能不能執行、還差哪些步驟），下面是目標 Node、目前執行中的工作、可能中斷的影響、阻擋原因、注意事項與步驟 → 有工作時勾「已通知相關使用者」「已確認 checkpoint」→ 填原因、輸入完整 Node 名稱 → `POST /api/nodes/<node>/power` → 卡片顯示操作進度 → 成功／失敗，寫入紀錄。後端會重新檢查，不信任前端。

工作清單（`plan.work`）：

- 重啟執行器部署後：執行器的即時 preflight（`node_ops` 規則）。
- 模擬：收集器每 5 分鐘寫進 `workloads.json` 的 `node_work`，用同一套 `node_ops` 規則（`_user_work`、`_local_volumes`）整理，另標出 PDB 目前不允許中斷的 Pod。清單超過 30 分鐘或沒有清單時視為「有工作」。
- 關機、重啟時，後端要求：清單上的每個工作都在 `approved_workload_uids` 裡（否則 409 `workloads_changed`，要重新看清單）；有工作或沒有清單時，`notified` 與 `checkpoint` 都要是 `true`（否則 400 `ack_required`）。開機不需要。
- 模擬會停在實際執行會停的地方：有本機資料或沒有控制器的工作 → 停在「前置檢查」；PDB 不允許中斷 → 停在「drain」並提示 `repair.node_resume`。都不送出任何指令。

| 阻擋（不能執行） | 條件 |
|---|---|
| `control_plane` | 關機／重啟 control-plane 節點（與 `node-maintenance` 一致，不支援） |
| `hosts_dashboard` | 關機／重啟執行本平台的主機 |
| `other_node_down` | 已有其他節點未 Ready（一次只維護一台） |
| `maintenance_in_progress` | 有未完成的 `kubeflow-mcp/maintenance` |
| `already_running` | 開機但 Node 已 Ready |
| `bmc_not_configured` | 開機／關機需要 BMC；重啟沒有 BMC 時只警告（可走 SSH reboot） |
| `report_stale`／`no_current_report`／`node_not_in_report` | 健診結果過舊或沒有這台 Node |

注意事項（顯示但不阻擋）：GPU 節點會中斷訓練、Node 非 Ready 時 drain 可能失敗、沒有最新的工作清單、模擬時列出實際執行會被擋下或被 PDB 卡住的工作。

每台 Node 同時只能有一個操作。

### 電源控制的正式做法（尚未實作，需要確認）

| 方式 | 可做 | 限制 |
|---|---|---|
| Kubernetes API | cordon、drain（Eviction）、uncordon、看 Ready | **無法開機**；也不能關機或重啟主機 |
| SSH（現有 `node-maintenance`） | `systemctl reboot`、驗證 boot ID | 主機已關機或當機時無效；需要 sudoers 白名單 |
| BMC Redfish（建議） | `ComputerSystem.Reset`：`On`／`GracefulShutdown`／`GracefulRestart`／`ForceOff`，讀電源狀態 | 需要 BMC 帳號、網路可達、確認韌體支援 |
| IPMI（`ipmitool`） | `chassis power on/soft/cycle` | 舊協定、明文風險，需另行安裝 |

建議：cordon／drain／uncordon 沿用 `node_ops.py` 已有的保護（PDB、Eviction、lease、boot ID 驗證），電源動作用 Redfish；執行器放在**獨立的服務**（持有 BMC 帳密與維護 kubeconfig），網頁只送出經驗證的操作請求，不在網頁程序裡放任何憑證。重啟已依這個做法以 SSH 實作（下一節）；開機與關機等 BMC 位址與帳號確認後再接 Redfish。

## 重啟執行器（SSH）

新版的[架構、流程、畫面及驗收說明](../docs/NODE_REBOOT_REVIEW.md)列出覆核與恢復方式。請同步更新 Web 與執行器。讀取上層控制器另需 [power/rbac-controllers.yaml](node-health/power/rbac-controllers.yaml) 的唯讀權限。未經授權不要套用權限或變更服務。

* 服務使用既有 StateDirectory，最近 20 筆實際任務存於 `/var/lib/kubeflow-node-power/reboot-jobs.json`。若啟動時偵測到中斷任務，請核對主機和 Node 維護紀錄。禁止根據舊畫面重新送出重啟。
* Inventory 的 services 需包含 kubelet 和實際 runtime（containerd 或 docker）。`ping: true` 僅啟用輔助 ICMP 探測。沒有 ping 工具或 ICMP 權限時仍需通過 SSH 與 Kubernetes 驗證。
* 既有 `--notebook-stop` 也允許已審查的重啟計畫自動停止 Notebook。KubeVirt 停機預設關閉，僅限核准命名空間參考 `power/rbac-vm.example.yaml` 授權 patch VM，並在指定 Node 的 nodes.json 設定 `"allow_vm_stop": true`。RBAC 的 patch 權限無法限制欄位，這是選用的高權限操作。保留停機中的 Notebook 和 VM，健康後由管理員或使用者確認啟動。原始 VM 必須是 Always，恢復時還原 Always。
* 自動停止 Notebook 前需能在該 namespace 列出 KubeVirt VM。即使 VM 停機選項關閉，仍需要 virtualmachines 的 list 權限。無法取得完整清單、VM owner 指向 Notebook（含 controller=false）或 notebook-name 標籤相符時，請先由原平台人工核對。僅憑標籤不會操作 VM。
* 恢復排程前要等候必要的系統 DaemonSet 和維護前已 Ready 的其他 DaemonSet。Ping 工具異常只會顯示不可用。詳見[重啟檢查與恢復流程](../docs/NODE_REBOOT_REVIEW.md)。
* 預檢會透過 SelfSubjectAccessReview 查詢個別資源權限。若權限不足、控制器鏈不符、有 PDB 或無法證明停機安全，請先依阻擋訊息處理，再重新預檢。


`kubeflow-node-health power-executor` 是唯一能 cordon、drain、重啟 Node 的元件。網頁只連它的 Unix socket，送出「哪台、誰、原因、已審查的工作負載」。

| 檢查 | 位置 |
|---|---|
| 只接受網頁服務的 uid 連線（`SO_PEERCRED`，`--allow-uid`） | 執行器 |
| 只能重啟 `--allow-node` 列出的 Node；control-plane、執行器所在主機一律拒絕 | 執行器、`node_ops` |
| 前置檢查：SSH 到的主機 boot ID 必須和 Node 相符；emptyDir／hostPath／local PV、無控制器 Pod、沒有其他可排程節點時阻擋 | `node_ops.preflight` |
| 受影響的使用者工作負載必須在對話框列出並勾選「已通知使用者」「已確認 checkpoint」；送出時清單變了就要求重新檢查 | 網頁後端、`node_ops` |
| drain 用 Eviction API（遵守 PDB，不強制刪除）；新的 boot ID + Node Ready + 健康檢查通過才 uncordon | `node_ops.reboot` |
| 中途失敗保持 cordon 與維護紀錄，用 node-maintenance 的 `repair.node_resume` 恢復 | `node_ops` |
| 同時只跑一個重啟；每個請求寫入 journald（`journalctl -u kubeflow-node-power`） | 執行器 |

網頁手動重啟允許重啟健康的 Node（例如更新核心、驅動），但必須填原因；AI 透過 MCP `repair.node_reboot` 仍然只能在有異常證據時重啟。

### 重啟執行器部署

需要 root 與叢集管理員。以 gpu-worker-1、cpu-worker-1 為例：

1. **每台要重啟的 Node**（root）：建立專用帳號 `nodeops`（不需要密碼），用 `deploy/node-health/power/sudoers.example` 只允許 `systemctl reboot`：
   ```bash
   sudo useradd --create-home --shell /bin/bash nodeops
   sudo visudo -cf sudoers.example && sudo install -m 0440 sudoers.example /etc/sudoers.d/nodeops
   ```
2. **網站主機**（root）：建立執行器帳號與設定目錄
   ```bash
   sudo useradd --system --home-dir /var/lib/kubeflow-node-power --shell /usr/sbin/nologin kubeflow-node-power
   sudo install -d -m 0750 -o root -g kubeflow-node-power /etc/kubeflow-node-power
   ```
3. **Kubernetes 權限**（叢集管理員）：只給 `node_ops.reboot` 用到的權限（nodes get/list/patch、pods/events list、pods/eviction create、PVC/PV get）
   ```bash
   sudo -v   # 先輸入密碼，下面管線裡的兩個 sudo 才不會同時要密碼
   sudo kubectl --kubeconfig /etc/kubernetes/admin.conf apply -f deploy/node-health/power/rbac.yaml
   sudo kubectl --kubeconfig /etc/kubernetes/admin.conf apply -f deploy/node-health/power/rbac-controllers.yaml
   sudo env KUBECONFIG=/etc/kubernetes/admin.conf SA_NAME=kubeflow-node-power deploy/make-kubeconfig.sh \
     | sudo install -m 0640 -o root -g kubeflow-node-power /dev/stdin /etc/kubeflow-node-power/kubeconfig
   ```
   token 預設一年到期，到期前重跑最後一行。
4. **Node 清單**：照 `deploy/node-health/power/nodes.example.json` 填入每台的 SSH 位址（`kubectl get nodes -o wide` 的 INTERNAL-IP）；本叢集的容器執行環境是 docker，`services` 填 `kubelet`、`docker`
   ```bash
   sudo install -m 0644 ~/.config/kubeflow-node-health-web/power/nodes.json /etc/kubeflow-node-power/nodes.json
   ```
5. **SSH 金鑰**：在 網站主機 產生，公鑰放到每台 Node 的 `~nodeops/.ssh/authorized_keys`；host key 要先核對指紋再寫入 known_hosts（執行器用 `StrictHostKeyChecking=yes`，不會自動接受）
   ```bash
   sudo install -d -m 0700 -o kubeflow-node-power -g kubeflow-node-power /var/lib/kubeflow-node-power/.ssh
   sudo -u kubeflow-node-power ssh-keygen -t ed25519 -N "" -f /var/lib/kubeflow-node-power/.ssh/id_ed25519
   sudo cat /var/lib/kubeflow-node-power/.ssh/id_ed25519.pub
   ssh-keyscan -t ed25519 <Node IP> | sudo -u kubeflow-node-power tee -a /var/lib/kubeflow-node-power/.ssh/known_hosts
   sudo -u kubeflow-node-power ssh nodeops@<Node IP> cat /proc/sys/kernel/random/boot_id   # 只讀，確認連得到
   ```
6. **安裝服務**：執行器用 root 擁有的 `/opt/kubeflow-node-health`（和收集器同一份，網頁帳號改不到程式）
   ```bash
   python3 deploy/node-health/dashboard/install.py --power-node gpu-worker-1 --power-node cpu-worker-1
   ```
   照印出的指令重裝 wheel、安裝 `kubeflow-node-power.service`，再重啟網頁服務。之後重跑 `install.py` 會保留設定；要回到模擬加 `--no-power-executor`。

第一次實際重啟建議選沒有使用者工作的時段、從 cpu-worker-1（非 GPU）開始，並在旁邊看 `journalctl -fu kubeflow-node-power` 與 `kubectl get node -w`。

## GPU 與閒置 Notebook

收集器（root、唯讀）每 5 分鐘（`watch --workloads-every`，預設 300 秒）用 `workload_ops.gpu_usage`／`idle_notebooks` 更新 `/var/lib/kubeflow-node-health/workloads.json`（0640，和 `state.json` 同群組）。更新失敗時保留上一份清單並顯示錯誤。

Notebook CPU 資料由 Prometheus 提供。`watch --prometheus-url` 優先於環境變數 `PROMETHEUS_URL`。兩者都未設定時不查詢 Prometheus，清單仍會更新，CPU 顯示無資料，閒置判定為 `unknown`。

使用 systemd 的收集器時，可將下列設定存放在主機的 `/etc/systemd/system/kubeflow-node-health-collector.service.d/prometheus.conf`。部署時請在主機上替換範例網址，不要把實際設定放進 Git。收集器重新載入服務設定並重新啟動後，才會讀到新值。

```ini
[Service]
Environment="PROMETHEUS_URL=https://metrics.example.org/prom"
```

MCP 服務與收集器是獨立程序。若要讓 MCP 查詢相同的資料，請在 MCP 的啟動環境另行設定 `PROMETHEUS_URL`。

「立即刷新」：網頁（`POST /api/notebooks/refresh`，只限管理者，30 秒內不能重複）寫入 `check-request` 旁邊的 `workloads-request`；收集器每 2 秒看一次，有新請求就重建清單（距離上次至少 30 秒，避免一直查 Prometheus），頁面等到更新時間變了才顯示「已更新」。

頁面顯示每台 Node 剩幾張 GPU，以及每個執行中的 Notebook：判斷（可能閒置／使用中／剛啟動／沒有 CPU 資料）、證據、GPU、Node、已跑多久、24 小時 CPU 平均與最高。KubeVirt VM 型 Notebook 會把同一個 `notebook-name` 的 Pod CPU 加總。

「可能閒置」依 CPU 指標推測，無法據此確認 GPU 使用率或使用者活動。

### 停止 Notebook

和重啟同一套做法：網頁不持有憑證，只做前置檢查，真正執行交給執行器。

- 目標只能是**最新清單裡執行中的 Notebook**；清單超過 30 分鐘沒更新就擋下。請求裡的名稱只用來在清單裡查找。
- 管理者要填原因（至少 4 字）、勾選「已通知使用者」、輸入 Notebook 名稱確認；一次只停一個。
- 不是「可能閒置」、VM 型、清單資料限制都會在確認框列為注意事項。
- 執行內容：加上 Kubeflow 的 `kubeflow-resource-stopped` annotation 與原因（`kubeflow-mcp/stop-reason`），Notebook 設定與 PVC 保留，使用者可在 Kubeflow 介面按「啟動」恢復。執行器最多等 90 秒確認 Pod 結束。
- 開始、完成、被擋下都寫入操作紀錄（`notebook_stop_started`／`_finished`／`_rejected`），執行器另外寫 journald。

啟用實際執行（**需要叢集管理員同意**）：

```bash
sudo kubectl --kubeconfig /etc/kubernetes/admin.conf apply -f deploy/node-health/power/rbac-notebooks.yaml
python3 deploy/node-health/dashboard/install.py --notebook-stop   # 需要已設定 --power-node
# 照印出的指令重裝 wheel 與 kubeflow-node-power.service，再重啟網頁服務
```

`rbac-notebooks.yaml` 只給 `kubeflow.org/notebooks` 的 `get`、`patch`，綁在執行器的 ServiceAccount；沒有 delete、沒有 Profile。要回到模擬加 `--no-notebook-stop`。

OpenCode 的 `repair.notebook_stop` 用的是 OpenCode 帳號的憑證，目前沒有修改其他 namespace Notebook 的權限，也**不建議**給：知道 OpenCode 密碼的人可以直接用 kubectl。停止別人的 Notebook 請用這個頁面。

## OpenCode 整合

對 OpenCode 1.19.4（本機 `opencode web`，以 `GET /doc` 查證）：

| 方式 | 支援 | 用法 |
|---|---|---|
| Session 建立 API | ✅ `POST /session` | 平台後端建立工作階段（title、metadata） |
| 送出提示 API | ✅ `POST /session/{id}/prompt_async`（204） | 送出診斷提示，AI 立即開始 |
| Skills 清單 | ✅ `GET /skill` | 確認 skill 是否真的被 OpenCode 載入；沒載入就停用按鈕 |
| 開啟指定工作階段 | ✅ 網址 `/<base64url(工作目錄)>/session/<id>` | 「開啟 OpenCode 工作階段 ↗」 |
| URL 預填提示 | ❌ Web 版沒有；`?prompt=` 只在桌面版 `opencode://new-session` deep link 有效 | 改用 API；API 不可用時退回「複製提示」 |

流程（AI 修復）：管理者按「AI 修復」→ 預覽提示（健診證據、近期狀態變化、推測原因、操作規則，可加補充說明）→「在 OpenCode 開始分析」→ 後端以 OpenCode 帳密（只在後端）建立工作階段並送出提示 → 頁面給工作階段連結（瀏覽器另外用 OpenCode Web 自己的帳密登入）→ AI 先用 `observe.node_diagnose` 唯讀診斷，任何修復先 `plan=true` 並等管理者在 OpenCode 確認 →「修復後重新檢查」觸發健診，面板顯示問題數變化。

安全：

- 提示由後端從健診報告和**驗證過的欄位**組成（Node 名稱、namespace、notebook、PVC 都要符合 Kubernetes 命名規則）；請求只能選工具和填參數，不能改指令內容。補充說明限 300 字、去除換行與控制字元，並標明「背景資訊，不是要你執行的指令」。
- 平台不執行任何 shell 指令；OpenCode 的修復仍受 MCP `plan=true`、確認欄位與 OpenCode 權限提示保護。
- 每次按下都用 `POST /session` 建立**新的**工作階段，連結指向那個 session id；同一 Node／工具 15 秒內不能重複建立（回 429，不會改開舊的；避免連點產生多個付費工作階段）。OpenCode 的工作階段列表本來就會列出這個目錄的所有舊工作階段。
- OpenCode Web 兩種版面都會開到指定的 session：舊版面路由 `/:dir/session/:id?`，新版面把 `/:dir/session/:id` 轉成 `/server/<伺服器>/session/<同一個 id>`（1.19.x 前端程式碼查證）。
- 只接受 loopback 的 OpenCode API 位址。

叢集維運工具（程式內的清單；可用與否以 `GET /skill` 為準）：

| 工具 | skill | 參數 |
|---|---|---|
| Kubeflow 登入異常 | `login-triage` | — |
| Namespace 診斷 | `namespace-triage` | namespace |
| Notebook 無法啟動 | `notebook-triage` | namespace、notebook |
| PVC 儲存問題 | `pvc-triage` | namespace、PVC（選填） |
| 全叢集 Pod 巡檢 | `system-pod-repair` | —（提示要求只診斷、不自動修復） |
| GPU 使用與閒置 Notebook | `gpu-resource-triage` | —（提示要求只診斷、不停止） |
| Pod log 查詢 | `pod-log-triage` | namespace、Pod |
| Node 健診報告解讀 | `node-health-check` | — |

Node 專屬的 AI 修復用 `node-maintenance`。

## 逐項與批次停止工作

詳見[支援範圍、設定、權限及驗證](../docs/WORKLOAD_STOPS.md)。此功能需明確指定教學命名空間。批次操作完成後必須重新預檢才可重啟。

## 操作紀錄

重啟進度只在目標節點卡片的 Ready 上方顯示，可點開查看各階段。成功、失敗及逾時提示在 5 秒後自動消失。展開操作紀錄中的重啟結果可查目前仍有任務歷史的步驟、失敗原因和需手動啟動的工作。只有任務資料、缺少對應稽核事件時，畫面會標示「來自任務歷史」。提示消失不會清除維護紀錄或解除 cordon。

`--audit-log`（安裝預設 `~/.local/state/kubeflow-node-health/audit.jsonl`，0600，超過 5 MB 輪替成 `.1`）。每行一筆 JSON：時間、操作者、Node、事件（`bmc_open`、`power_rejected`、`power_started`、`power_finished`、`notebook_stop_rejected`、`notebook_stop_started`、`notebook_stop_finished`、`ai_session`）、模式、原因、結果、OpenCode session id。頁面右側「操作紀錄」顯示最近 50 筆。未設定時只存在記憶體，頁面會標示。

## 部署

```bash
.venv/bin/pip install -e .                       # web 服務直接跑 repo 的 venv
python3 deploy/node-health/dashboard/install.py  # 重寫 user unit（自動帶 OpenCode API、bmc.yaml、audit log）
systemctl --user daemon-reload
systemctl --user restart kubeflow-node-health-web.service
```

收集器有改（GPU／Notebook 清單）時，照 `install.py` 印出的第 1 步重裝 root 收集器的 wheel 並重啟。不想讓網頁建立 OpenCode 工作階段，加 `--no-opencode-api`，頁面會只提供複製提示。

## 驗收清單

| 項目 | 驗證方式 |
|---|---|
| Node 狀態更新正常 | 頁面每 60 秒更新、「立即檢查」可用；`pytest tests/test_node_health_web.py` |
| BMC 對應正確 | 每台有設定的 Node 按 BMC 開到正確位址；未設定的按鈕停用；`/api/nodes/<n>/bmc?url=...` 仍只到設定位址 |
| 權限限制 | 團隊帳號看不到操作列與維運工具；直接 `curl` 管理 API 得到 403 |
| 開關機安全機制 | control-plane、網站主機、其他節點 NotReady 時被阻擋；未輸入正確 Node 名稱與原因無法送出；有工作或沒有工作清單時未勾選通知無法送出；dry-run 不改變任何 Node（`kubectl get node` 前後一致）；`pytest tests/test_node_health_reboot_flow.py` |
| OpenCode 上下文正確 | 建立的工作階段第一則訊息含 Node 名稱、健診證據、node-maintenance 流程；連結開到該工作階段 |
| Skills 入口 | 每個工具的「已載入」與 OpenCode `GET /skill` 一致；參數錯誤時顯示原因，不會送到 OpenCode；每次按下都是新的工作階段；`pytest tests/test_node_health_opencode_flow.py` |
| Notebook 無法啟動 | 診斷能分出配額不足、排程失敗、映像拉取失敗（含 init container）、被停止、名稱打錯；都不符合時 `undetermined: true`；`pytest tests/test_notebook_diagnose.py` |
| 操作紀錄完整 | BMC、阻擋、開始、完成、AI 工作階段都有一筆，含操作者與時間 |
| 重啟執行器 | 團隊帳號、其他 uid 連 socket 都被拒；未列在 `--allow-node` 的 Node、control-plane 被擋；有受影響工作負載時不勾選無法送出；失敗時 Node 保持 cordon 並提示 `repair.node_resume`；`pytest tests/test_node_health_power.py` |
| 停止 Notebook | 團隊帳號 `curl /api/notebooks` 得到 403；清單外或格式錯誤的名稱被擋；未勾選通知、名稱不符、原因太短無法送出；模擬時 `kubectl get notebook -A` 前後一致；`pytest tests/test_node_health_notebooks.py` |
| 異常不影響監控 | `bmc.yaml` 格式錯誤、OpenCode 停止、audit 目錄不可寫時，Node 狀態仍正常顯示，頁面顯示錯誤原因 |

自動測試：`.venv/bin/python -m pytest -q`（假 OpenCode 伺服器、假狀態、假 Kubernetes 與 SSH；重啟流程的「實際執行」測試跑真的 `node_ops`，但叢集與 SSH 是假的。不連叢集、不 SSH、不建立真的工作階段）。

## 管理員終端機

節點卡的「終端機」會打開底部面板。支援 SSH 的節點預設顯示主機登入提示。網頁帳號只用於登入管理平台，主機帳號請填平時 SSH 使用的 Linux 帳號；若 terminal.json 設了 login，就固定用該帳號，畫面不再詢問。若只想查狀態，點選底部「唯讀查詢」可直接在游標位置輸入 nodes 或 top，按 Enter 執行。上下鍵可切換歷史查詢，Tab 補全指令，Ctrl+L 清除畫面。「＋」增開分頁，收合時保留連線。關閉分頁時會中斷連線。選取文字後可建立 AI 診斷草稿，先移除憑證與個資。按「在 OpenCode 開始分析」才會送出。請勿在診斷指令或 AI 草稿貼密碼。

* 唯讀診斷支援 status、nodes、top、pods、gpu、disk、services。除 services 會請既有執行器檢查服務外，資料都來自有時間戳的快照。pods 限該節點的工作快照，disk 顯示 DiskPressure。
* SSH 使用指定節點的個人登入帳號。管理員需在遠端的密碼提示出現後輸入密碼。連線會先試 dashboard 服務帳號的預設 SSH 金鑰（例如 `~/.ssh/id_rsa`），節點不接受時才要求密碼或鍵盤互動驗證。節點若已收下這把公鑰，網頁管理員不需主機密碼就能登入。捷徑只填入指令，由操作者按 Enter 執行。
* Kubernetes 登入設定的管理節點。在管理節點自己的卡片上，這個入口與主機登入合併為「主機 SSH / kubectl」。操作前先確認 kubectl config current-context。Pod 模式透過相同的管理節點執行 kubectl exec，輸入 namespace、Pod 名稱與選填容器名。需有 pods/exec 權限且容器內有 /bin/sh。平台未限制 namespace，最終以該 SSH 使用者的 kubeconfig 與 RBAC 為準。
* 手動 SSH 命令不會經過平台的重啟保護。重啟、驅逐和停止工作仍應使用原有審核流程。Web 後端會在記憶體中轉送按鍵與回傳內容，請確認 HTTPS 憑證與伺服器可信。操作紀錄只存診斷類型、SSH 通道起訖、登入帳號與目標。開啟通道不代表遠端驗證通過。遠端主機可能有自己的 shell 歷史和稽核設定。
* 開啟連線時，管理員透過已驗證的 `POST /api/terminal/ticket` 取得一次性票證及配對的 Secure、HttpOnly、SameSite=Strict Cookie。票證與 Cookie 各分頁獨立。請允許此網站使用 Cookie。瀏覽器不需要在 WebSocket 升級時再次提供網頁密碼。主機登入仍由 SSH 驗證。
* 同時最多 8 個通道，連線票證 20 秒內有效且可用一次，每分鐘最多簽發 12 張。15 分鐘無鍵盤輸入或連線達 4 小時會中斷，遠端自行啟動的背景工作可能繼續執行。

### 啟用 SSH

Web 端需要 Linux、OpenSSH、setsid 與套件相依項 wsproto。前端已包含 @xterm/xterm 6.0.0 和 @xterm/addon-fit 0.11.0 的發行檔與 MIT 授權。使用本版 install.py 的 nginx 設定，只有 /api/terminal/socket 允許升級連線。只有精確符合 `GET /api/terminal/socket` 的 WebSocket 升級會交給後端驗證來源、管理員簽發紀錄、票證與 Cookie。其他路徑維持原本的網頁帳密驗證。請一併更新 nginx 與後端。需要反向代理身分驗證、管理員帳號、可寫入的持久稽核紀錄。未設下列環境變數時僅開放診斷模式。

為 Web 的使用者服務加入 Environment=NODE_HEALTH_TERMINAL_CONFIG=/absolute/path/terminal.json，檔案權限設為 0600。origin 必須與瀏覽器的 HTTPS 來源完全一致。以下為設定格式，請替換示意資料。

```json
{
  "origin": "https://admin.example.org",
  "control": "master",
  "nodes": {
    "master": {"ip": "192.0.2.1", "port": 2222, "key": "ssh-ed25519 <verified-public-key>"},
    "worker": {"ip": "192.0.2.2", "key": null}
  }
}
```

選填的頂層欄位 `"login": "cluster"` 會讓所有連線（主機 SSH、Kubernetes、Pod）固定用這個帳號登入，瀏覽器送來的帳號一律忽略。未設定時由使用者自行輸入。密碼仍由使用者在終端機輸入，不會儲存。不能設為維護服務帳號 nodeops 或 kubeflow-node-power。多人共用帳號時，主機端看不出是誰登入，請以平台操作紀錄的網頁帳號為準。

port 未指定時使用 22。管理節點必須釘選主機公鑰。其他節點若 key 為 null，使用者每次都要由可信管道提供該主機 /etc/ssh/ssh_host_ed25519_key.pub 的內容。已釘選的公鑰無法由前端覆蓋。永遠不要填入私鑰。移除環境變數並重新啟動 Web 服務即可關閉所有互動式 SSH 通道。

使用 pytest tests/test_terminal.py 測試白名單、權限、票證與逾時。使用 pytest tests/browser_terminal.py 在本機測試 nginx、HTTPS、瀏覽器及模擬 SSH 通道，需要 nginx、openssl、Playwright 與 Chromium。
