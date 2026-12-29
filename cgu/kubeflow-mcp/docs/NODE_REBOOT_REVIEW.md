# 教學平台 Node 安全重啟檢查與驗收

以下說明重啟流程及安全檢查。範例與畫面使用隔離環境的模擬節點和工作負載。

新增[逐項與重啟前批次停止工作負載](WORKLOAD_STOPS.md)，說明擴充範圍、授權與限制。

## 原有架構

Dashboard 入口在 `src/kubeflow_mcp/node_health/static`。Notebook 控制器透過 owner reference 管理 StatefulSet，並依停止註記調整副本數。維護前應確認目標叢集的控制器版本、資源擁有關係及目前工作負載。

```mermaid
flowchart LR
 B[瀏覽器] --> N[nginx 登入與代理密鑰] --> W[web.py 管理員檢查]
 C[watch 唯讀收集器] --> F[state.json / workloads.json] --> W
 W --> M[management.py 記憶體操作表] --> A[audit.jsonl]
 M <-->|Unix socket 與 peer UID| E[power_executor.py 記憶體 job]
 E --> O[node_ops.py]
 T[server.py MCP 工具] --> O
 O --> K[Kubernetes API 與 Node annotation]
 O --> S[SSH / systemd]
 E --> L[workload_ops.py 個別停止 Notebook]
```

```mermaid
flowchart TD
 A[openPowerDialog] --> B[GET power-plan] --> C{預檢與人工確認}
 C -->|通過| D[POST power] --> E[precheck] --> F[cordon] --> G[drain]
 G --> H[wait_replacements] --> I[reboot] --> J[wait_ready] --> K[uncordon]
 C -->|不通過| X[阻擋並列原因]
 F & G & H & I & J & K -->|取得維護權後失敗| R[保留紀錄 待人工 resume]
```

資料路徑為 dashboard.js 的 openPowerDialog、renderPlan、submitPower → web.py 的 _node_get 路由及 _power → PowerOperations.plan/start → ExecutorClient.call → Executor.handle/_start/_run → node_ops.run_operation → NodeOperations.reboot。登入、帳號、POST 防護、報告時效、輸入名稱和原因、使用者通知、checkpoint、UID、暫存資料逐項確認均在後端有相應檢查。執行器另限 OS UID 和 Node 白名單。SSH 嚴格驗證 host key。未設 socket 時為明示模擬。實作由 deploy/node-health/dashboard/install.py 產生 systemd unit，權限見 deploy/node-health/power/*.yaml。開關機及獨立 Notebook 停止是其他路徑。

### 原七階段

下表方法在 node_ops.py，前置與錯誤由 reboot 串接。Kubernetes 單次 connect/read 為 5/20 秒，SSH 連線 5 秒、程序 20 秒。舊版預檢與副本快照在總期限外。從 cordon 前起共用執行器預設 1200 秒，MCP 預設 600 秒。迴圈每 2 秒重查，單次阻塞呼叫可能超出截止點。Web socket 每次 120 秒，_run_executor 約每 2 秒取一次 status，連失 31 次或超過 1800 秒停止追蹤。瀏覽器 pollOperations 忙時每秒、閒時每 15 秒讀 /api/operations。

|階段、目的及方法|前提、實際 API 與成功判定|失敗、超時及對工作的影響|
|---|---|---|
|precheck，確認身分與風險，preflight/diagnose/_host_checks|授權後讀 Node、Pod、events、PDB、PVC/PV，用 SSH cat /proc/sys/kernel/random/boot_id 比對 Node，systemctl is-active 與 nvidia-smi 查健康。批准的 UID、通知、備份與阻擋條件均通過才繼續|API 失敗、控制面、本機、已有維護、儲存或放置不符均停止。僅單次超時，唯讀。Dashboard 可維護健康主機，MCP 要有異常|
|cordon，停止排程，_state|確認清單後以 resourceVersion PATCH Node unschedulable=true 及 kubeflow-mcp/maintenance。原以寫入未報錯且未見新工作為準|409 最多 5 次再讀，其他錯誤中止。已執行的工作仍在|
|drain，移出工作，_drain/_evict|取得維護權後對非豁免 Pod 以 UID precondition POST pods/eviction，等待原 UID 消失且無新 Pod|429 重試至共用期限，404 視為已消失，其他失敗停止。程式中斷，DaemonSet 與鏡像留在原地|
|wait_replacements，確認接手，_replacement_snapshot/_wait_replacements|按 namespace 和直接 controller UID，比對驅逐前快照，其他節點新 UID 數量足夠且 Ready 或 Succeeded|共用期限到即停止，不重啟。部分工作可能已搬走，未追溯上層|
|reboot，主機重開，_state/_ssh|再列 Pod，紀錄 drained、reboot_requested，僅送一次 sudo -n systemctl reboot。0 或 255 只進入待驗證|SSH 程序 20 秒，其他退出碼失敗。未移出的服務中斷|
|wait_ready，驗證新開機，_verify/diagnose|同 Node UID、SSH 與 Node 新 Boot ID 一致，Ready、壓力、設定服務、GPU 數及已找到的 plugin 正常|API 例外重試，共用期限到保留 cordon，原本只有籠統逾時|
|uncordon，恢復原排程，_state|健康後 PATCH 還原原始值並清註記，原先未再讀確認|同 409 重試，寫入錯誤回報失敗。原已封鎖者保持。取得維護權後失敗嘗試釋放 lease，需確認後 resume|

### 缺口及設計決策

* _cannot_move 一律拒絕 VMI。獨立停止按鈕只寫 Notebook annotation，_wait_pods_gone 用標籤等待，無 VM 寫權，也不能由標籤證明所有權。直接驅逐 StatefulSet Pod 也不等於停止 Notebook。
* 既有預檢用裝置總量、taints、affinity 與 PDB，缺少已請求容量、上層控制器與停止後驗證。允許管理者一次確認與保護 PDB 有衝突時，保護規則優先。控制器縮容不經 Eviction，受 PDB 保護者不得靠縮容繞過。
* executor 僅留最新工作，Web 只記最近 50 筆於記憶體，_mark_stage 依階段順序補齊。輪詢漏掉的時刻無法還原。沿用 socket，由執行器記錄事件並落盤，斷線不重送。
* 原本 Node 寫入沒有回讀，GPU 預期值可能隨 capacity 一起下降。固定維護前基準，檢查服務、裝置與排程回讀，再清維護紀錄。主機 SSH 是既有連通性依據，ICMP 只作輔助。

## 修改後的架構

```mermaid
flowchart LR
 U[管理員確認視窗與資訊卡] <-->|同源 HTTP / 管理員驗證| W[web.py]
 W <--> P[PowerOperations 審查與追蹤]
 P --> A[原操作稽核 JSONL]
 P <-->|Unix socket: preflight / reboot / status / history| X[Executor UID 和 Node 白名單]
 X <-->|階段與觀測事件| H[reboot_history.py 持久化快照]
 X --> O[NodeOperations.reboot]
 O --> C[Controllers 驗證 owner UID 及授權]
 C --> K[Notebook / KubeVirt API]
 O --> D[Node annotation / Eviction / 容量與副本檢查]
 O --> S[SSH / 選用 ICMP / 健康復查]
 M[MCP 預設 plan] --> O
```

### 管理員會看到什麼

按下重啟，先看節點身分、容量、工作清單和阻擋原因。資料存好了、使用者也通知了，再輸入名稱和原因確認。伺服器會重查，清單變了就要求再看一次。它先關閉新排程，再請各工作自己的控制器停機，或請 Kubernetes 安排其他節點接手。只要原工作還在、替代工作還沒就緒，或任一安全檢查失敗，就不會送出重啟指令。

送出指令後 SSH 可能斷線。即使主機已能回應 Ping，還得看新的開機識別碼、Kubernetes、GPU 和系統服務。全數通過才恢復原來的排程設定，寫完還會再檢查。原本就禁止排程的機器會繼續保持。自行停止的 Notebook 和 VM 留在停止狀態，完成提示會顯示需手動啟動的數量，展開操作紀錄可查名稱。工作程式的記憶體和未存檔內容不會自動恢復。

```mermaid
flowchart TD
 A[Reboot 唯讀預檢與工作表] --> B{有阻擋或未取得同意}
 B -->|是| X[不執行，提示原因]
 B -->|否| P[1 precheck 重查身分與工作指紋]
 P -->|改變| X
 P --> C[2 cordon 寫入維護權並回讀]
 C --> D[3 drain 按控制器操作]
 D --> D1[註記 Notebook / VM Halted]
 D1 --> D2[核對副本歸零或 VMI 消失及 Pod 結束]
 D2 --> D3[其餘工作依 UID 送 Eviction，429 等待]
 D3 --> E[4 wait_replacements 驗證新 Pod 與原節點]
 E --> R[5 reboot 僅發一次 SSH]
 R --> V[6 wait_ready 連線與新 Boot ID]
 V --> T{Ready、服務、資源與裝置通過}
 T -->|未通過且未逾時| V
 T -->|通過| U[7 uncordon 還原排程與複查]
 U -->|通過| Z[清維護紀錄，列出手動啟動項目]
 U -->|複查失敗| Q[嘗試重新 cordon]
 T -->|逾時| F[保留紀錄與最後檢查，人工核對]
 C & D & D1 & D2 & D3 & E & R & Q -->|失敗或結果不明| F
```

停止清單或驅逐清單為空時略過相應操作。整個重啟仍有七階段，主機連線及健康驗證都在第六階段。節點資源數字是 Kubernetes allocatable / capacity，並非瞬時使用率。重啟是中斷性操作，不能保留程序記憶體。

### 需求與完成範圍

|需求|修改與限制|
|---|---|
|一次批准，自動處理|真實 SSH 模式使用伺服器重算的工作指紋與 Pod UID，原通知、checkpoint、暫存資料同意仍有效。不得從瀏覽器指定 patch 或 shell|
|辨識上層與保護資料|Controller reference 的 kind、API、name、namespace、UID 驗證，原物件版本條件寫入，不送任何 DELETE。Notebook 只改停止註記，VM 只改 runStrategy|
|確認視窗|工作表含系統 Pod、控制器、PVC、狀態、阻擋、影響與處置。缺資料維持阻擋。原 dry-run 仍使用收集器快照，不宣稱即時驗證|
|透明進度與重新連線|每階段保存真實時間、結果、觀測及最後等待原因。失敗保留，歷史可展開，離線標示最後紀錄。無百分比或前端計時成功判定|
|主機復原|Boot ID、Node UID、Ready 與壓力、kubelet、runtime、設定的服務、GPU 探測、原系統 DaemonSet、CPU／記憶體／GPU 容量及可分配量。寫回後複查，失敗嘗試重封|
|權限與重複操作|Web 管理員、操作者、代理驗證、peer UID、allow-node、Executor 鎖、Node 維護權、resourceVersion。維持一次一台，不開放並行重啟|
|驗證|離線自動測試、真 HTTP 和 Unix socket 的瀏覽器整合，主機和叢集仍為替身。未部署、未建鏡像、未操作正式機器|

### 資源處置

|辨識鏈（由上而下）|預檢、操作、完成條件與復原|
|---|---|
|Notebook → StatefulSet → Pod|CGU 的 v1beta1 和 v1 owner 都經 v1 GET 核對。只接受單副本且縮容不刪 PVC。需啟用既有 Notebook 停止權限。帶 UID 和 resourceVersion 設 kubeflow-resource-stopped、停止原因和工具標記。確認註記仍在、StatefulSet 期望與現況為 0、所有對應 Pod 消失。原環境變數、CPU、RAM、GPU、磁碟設定不改。健康後在 Kubeflow 按啟動|
|VirtualMachine → VirtualMachineInstance → launcher|需另核准 namespace 寫權與 Node 開關。限同名、Running、無進行中遷移、非零寬限期、磁碟皆可對應 launcher PVC 的 Always VM。改成 Halted 後等 VM 維持 Halted、原 VMI GET 回 404 且相關 Pod 消失。手動還原 Always，核對新 VMI 與磁碟。做法依 [KubeVirt 的 RunStrategy 定義](https://kubevirt.io/user-guide/compute/run_strategies/)。不提供熱遷移，不保證客體應用已自行存檔|
|無 VM owner 的 VMI、其他策略或複合控制器|阻擋。同 namespace 的 VM 即使以 controller=false 指向 Notebook，或只有 notebook-name 標籤匹配，仍阻擋單獨停止 Notebook。標籤只作輔助，不能授權控制另一個 VM。跨節點有同一受控副本、狀態異常、無法辨識磁碟、缺少授權或任何匹配 PDB 都不自動停機|
|Deployment → ReplicaSet → Pod、直接 ReplicaSet、一般 StatefulSet|先看 PDB、儲存、放置及容量，走 policy/v1 Eviction。以直接控制器 UID 對應原快照，其他節點的新 UID 必須 Ready。滾動更新更換 ReplicaSet 時可能保守逾時|
|Job、CronJob → Job|沿用有 checkpoint 確認的驅逐流程，暫停中的 Job 阻擋。替代 Pod 也可 Succeeded。不代表從原程式進度續跑|
|DaemonSet、靜態鏡像、系統服務|保留，系統必要 DaemonSet 及維護前已就緒的其他 DaemonSet 納入健康檢查。一般系統副本仍走驅逐。已結束 Pod 不參與。獨立 Pod 或未知 owner 阻擋，先人工處理|
|儲存與容量|hostPath、未綁定 PVC、local 或 nodeAffinity PV 保守阻擋。沿用原本可確認的暫存空間規則。估算扣除已配置 requests、init、sidecar、overhead、裝置與 Pod 名額，按可行節點逐筆保留。不是排程器，未涵蓋所有拓撲、配額與外掛。最後仍要看實際替代 Pod|

### API 與紀錄

* `GET /api/nodes/{node}/power-plan?action=reboot` 保留原欄位，新增 `live.node_info`、`live.inventory[]`、`live.review_id` 與 `live.require_review`。每列含 Pod、owner、chain、claims、action、blocks、recreates、evictable 和 migration。migration 表示是否規劃他處重建，不宣稱能熱遷移。控制器規格僅在執行器內作雜湊，沒有回傳環境變數。
* `POST /api/nodes/{node}/power` 除 action、confirm、reason、checkpoint、notified、approved_workload_uids、acknowledged_local_data_uids，正式執行器還需回傳 GET 的 review_id。指紋綁定 Node UID、初始 Boot ID、資源與排程、Pod UID、控制器、處理方式、停止目標的設定摘要及 PVC 名稱。變更回 409 或執行階段 precheck 失敗。格式、確認錯誤回 400，非管理員 403。202 只表示受理，成功需等終態。
* `GET /api/operations` 仍為管理員專用陣列。以 op_id 合併 executor_job，新增 ip、stage、updated_at、steps、events、stopped、command_at、ssh_exit、manual、timed_out 和 stale 等。步驟有 started_at、finished_at、detail、result、retry、last_wait、hint。時間為 UTC ISO 字串，瀏覽器按本地時區顯示、用時間差計算耗時。command_at 是 SSH 呼叫開始，退出碼 255 可能是連線中斷，不等於重啟完成。
* 內部 socket 增加 history。沿用 Web 最近 50 筆與 audit.jsonl，執行器獨立保存最近 20 筆，每筆含七階段、最近 20 則變化。檔案為服務 HOME 下 reboot-jobs.json，0600 暫存、fsync 後原子替換。記錄不含原始 SSH 輸出、Boot ID 或自由填寫的原因。Boot ID 只在維護判定及 Node 維護註記使用，Web 原有稽核保留已過濾的原因，仍不得填入憑證。
* SSAR 是查詢權限，無資源修改。實際停止仍須 RBAC 和 API 准許。沒有增加對 Pod、Notebook、VM、磁碟的 delete 授權。另見[設定與權限說明](../deploy/NODE_MANAGEMENT.md)。MCP 保持 plan 預設與健康節點保護，不透過 MCP 自動停機。

### 異常處理與恢復

|狀況|判定、重試與操作|
|---|---|
|身分不符、SSH 不通、API 無權限、資源未知、既有維護|預檢失敗，阻止執行。核對 inventory、SSH 指紋、Node UID、RBAC 和舊維護紀錄，重新開啟確認視窗|
|同時送出或審查過時|Web 的 Node 鎖、執行器全域鎖與維護 annotation 三層保護。重複 op_id 拒絕。POST 回應遺失時查看任務與稽核，不要重送|
|Cordon 不符或外部修改|用 Node resourceVersion 寫入，409 最多嘗試 5 次。重新核對 UID、原排程和維護擁有者，回讀不符不進行下一步|
|Notebook、VM 寫入被拒或無法結束|不盲目重送 patch。停止中重查控制器及整個 namespace 的子 Pod。即使只停一部分也中止，不刪 PVC、不自動重啟工作。展開操作紀錄檢查已停止項目及最後要求的目標，逐一核對真實狀態|
|驅逐失敗、遷移中、重建回原節點、容量不足|前置阻擋或執行中中止。429 在期限內重試，替代 Pod 未 Ready 時列出控制器及進度，等待至期限。確認排程事件、PDB、儲存、可用裝置。不得繞過 PDB|
|SSH 下令失敗、只有 Ping 成功、Boot ID 未換、NotReady、GPU 或服務未回報|僅嘗試一次 reboot。非 0/255 直接失敗，255 仍待新 Boot ID。恢復期 API 短暫中斷會重試。預設維護期限從 cordon 前起算共 1200 秒，等待迴圈約每 2 秒另加查詢時間，選用 Ping 程序最多 3 秒，API 和 SSH 沿用上表單次超時。超時不開放排程|
|Uncordon 寫入或後驗失敗|維護紀錄最後才清除。嘗試重封。若 API 或擁有權異常，顯示無法確認，立即人工核對。排程更新到複查間有短暫競爭窗口，跨資源無法原子回滾|
|Web 重啟、網路斷線、執行器中斷|瀏覽器忙時每秒查、失聯後 3 秒重試，online 事件立即查。Web 可重新讀取執行器紀錄。執行器重啟將未結案標人工，保留最後觀測，禁止自動續送。寫檔失敗阻止啟動，結案寫入失敗時標示磁碟錯誤|

人工復原先核對實際排程、執行器日誌、Boot ID、服務與停機清單。透過現有 resume-plan 或 repair.node_resume 的 plan 模式預覽。原維護 lease 有效時等待，不搶鎖。Web 使用 operation_id 確認同一筆維護。由管理員確認、服務健康且符合該階段的開機驗證後才恢復原排程。若已標記送出但主機實際沒有重開，既有流程要求新 Boot ID，因此不能直接用 resume 清除。由現場管理員另行核准並處理，不自動再開機。恢復排程不會代替啟動 Notebook、VM 或恢復訓練 checkpoint。

### 畫面

重啟時只在對應節點卡片的 Ready 上方顯示分段進度條、經過時間和等待原因。每格對應一個後端步驟。已完成的步驟填滿藍色，執行中的步驟顯示斜紋，未開始的步驟為灰色。斷線時停止動畫。格數代表步驟，不能用來估算剩餘時間。點開進度列能查看七個階段，再點一次收起。完成時原處顯示成功、失敗或逾時提示，5 秒後整列移除，不保留空白。重整或輪詢不會重播歷史提示。要查過往步驟和已停止的工作，請在「操作紀錄」展開該筆重啟。節點本身的健康警告、維護狀態仍依實際資料顯示。

以下為隔離環境 Chromium 實際操作截圖。畫面上的「實際執行」表示測試走 SSH 模式的程式路徑，目標是測試替身。秒數不可用來估計實機重啟時間。

[重啟前確認視窗](reboot/reboot-plan.png) · [等候新 Boot ID](reboot/reboot-wait.png) · [成功提示](reboot/reboot-success.png) · [提示消失後](reboot/reboot-cleared.png) · [逾時與人工介入](reboot/reboot-timeout.png)

[進度條特寫](reboot/progress-inline.png) · [手機版與舊版 API 格式](reboot/progress-mobile.png)

![等待畫面](reboot/reboot-wait.png)

![逾時提示](reboot/reboot-timeout.png)

### 修改清單

程式路徑相對於 src/kubeflow_mcp，前端三檔均在 node_health/static。

|檔案|原因|
|---|---|
|maintenance_workloads.py|新增控制器解析、規格摘要、SSAR、資源需求估算及停機驗證|
|node_ops.py|在原七階段串接停止、驅逐、回讀、觀測、健康基準及失敗補救|
|node_health/collect.py|共用健診報告只保留維護顯示欄位，丟棄原始 Boot ID 及其他註記內容|
|node_health/reboot_history.py|新增階段時間、最後等待原因、提示及執行器重啟時的中斷處理|
|node_health/power_executor.py|保存與讀取任務、權限參數、互斥、精簡回應與敏感輸出|
|node_health/management.py|審查指紋、狀態合併、失敗訊息與時間相容性|
|node_health/web.py|將管理員審查指紋轉交後端|
|dashboard.js、dashboard.css|沿用節點卡片和操作紀錄，加入暫時提示、表格、階段及重連顯示，沿用原配色和深色模式|
|deploy/node-health/power/nodes.example.json|示範選用 Ping、預設關閉 VM 自動停機|
|deploy/node-health/power/rbac-controllers.yaml、rbac-vm.example.yaml|分離唯讀控制器查詢與單一 namespace 的 VM patch|
|deploy/NODE_MANAGEMENT.md|設定與啟用條件|
|tests/test_node_ops.py、test_node_maintenance_failures.py|FakeCore 加入控制器 API 與 group，更新容量快照查詢次數|
|tests/test_node_health_power.py、test_node_health_deploy.py|檢查權限參數、逾時分類、新 RBAC 範圍及 API schema|
|tests/test_safe_reboot.py|整合控制器、資源競爭、權限、健康失敗、紀錄與中斷測試|
|tests/browser_reboot.py、browser_reboot.cjs|啟動隔離 HTTP、socket、真實瀏覽器，測重新載入、斷線與跨 Node 狀態|
|docs/NODE_REBOOT_REVIEW.md、docs/reboot/reboot-{plan,wait,success,cleared,timeout}.png|本報告及五張驗收截圖，另有 progress-{inline,mobile}.png 兩張特寫|

### 新版待實機驗證的項目與順序

1. 經管理員批准後在獨立測試叢集配置測試專用帳號和白名單。先驗證 RBAC、SSAR、CRD 版本、ownerReferences、runtime 名稱、SSH host key、sudoers、StateDirectory 權限。未核准的 VM namespace 必須阻擋。
2. 先用可離線、沒有使用者工作的非 GPU worker。紀錄最初排程、Boot ID、事件與時間。確認只送一次、確實換 Boot ID、kubelet 心跳恢復且原排程復原。另驗原已 cordon 的節點。
3. 使用可丟棄的 Notebook、共享 PVC、Always VM 與 Deployment。寫入測試檔並保留雜湊，分別測單一與混合負載。確認 Notebook spec 相同、VMI 真正退出、替代 Pod 在其他節點 Ready。手動啟動後比對檔案與虛擬磁碟，檢查客體是否正常關機。
4. 在隔離環境引入 PDB、容量不足、無法關機、NotReady、SSH 不通、GPU 裝置少報、執行器重啟、斷網與重複提交。核對時間軸、維護 lease、遮蔽結果、拒絕重送與人工恢復。
5. 最後才測 GPU worker，對照實際裝置、device plugin、allocatable、儲存掛載與測試工作。任何身分異常、關機資料不一致、排程誤開或紀錄不明都停止驗收，保持隔離並人工釐清。

仍有限制。只支援列出的控制器與磁碟組合，KubeVirt 的客體關機、關聯 Notebook 的第三方控制器與實際權限需現場核實。SSAR 不保證 admission 最終允許。跨物件更新仍有競爭時間，執行器快照是單機有限歷史，非高可用任務佇列。頁面斷線期間以最後觀測為準。維護硬期限未涵蓋所有預檢時間，單個 API 呼叫以及最後的健康複查可能延長總時間。解決權限或容量問題後須重新審查，不將舊任務自動重放。

### 隔離測試

在專案目錄使用 `.venv/bin/python -m pytest -q` 驗證預檢、工作保護、權限、重啟失敗及恢復路徑。測試使用模擬 Kubernetes API 及 SSH。

瀏覽器測試另需 Node.js、Playwright 及 Chromium。可用 `NODE_PATH` 指向安裝 Playwright 的 node_modules，`CHROMIUM_PATH` 指向 Chromium 執行檔。

```bash
.venv/bin/python -m pytest -q tests/browser_reboot.py tests/browser_workloads.py
```

測試在本機回環介面啟動臨時站台，透過 Unix socket 接上模擬執行器，涵蓋混合工作負載、七階段進度、重整、斷線重連、逾時與手機版畫面。可將 `REBOOT_SHOTS` 指向 Git 之外的現有目錄來保存測試截圖。
