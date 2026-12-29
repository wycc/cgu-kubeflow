# 教學工作負載停止與重啟前批次處理

## 管理員操作

* 平常打開「GPU 與閒置 Notebook」的「管理工作負載」，可搜尋節點、命名空間或名稱。一次停止一個上層工作，包括尚未排到節點的工作。輸入畫面上的完整類型及名稱，例如 `Deployment students/web`。
* 在節點卡片按「重啟」，於實際 SSH 重啟預檢頁選「批次停止此節點的工作」。只會列出允許的教學命名空間及該節點上的工作。管理員勾選本次要停的項目，輸入節點名稱確認，每批最多 100 項。此時尚未 cordon 或重啟。
* 核對中斷範圍、原副本數、VM 策略、資料與通知。未存檔內容和訓練程序會中斷，執行中的記憶體無法由 PVC 還原。若有可捨棄的暫存資料須另行勾選。更換選取項目會重設確認。
* 逐項等候控制器回讀與 Pod 結束。單項等待上限為 180 秒，API 呼叫與清單查詢另計。遇到失敗即停止後續項目，前面已成功的工作保持停止。重新開啟清單可追蹤進行中的任務。執行器記憶體保存最近 20 筆，重啟時不自動重送。Web 紀錄開始和結果，執行器日誌另記每項操作與恢復參考。
* 完成後按「重新執行重啟預檢」。先前的確認已失效。仍需審查剩餘工作與重啟計畫並再次確認。未選取的工作仍依原重啟流程處理，符合條件的 Notebook 和 VM 可能列為自動停止，請逐項核對。停止流程本身不會自動重啟主機。

[逐項停止畫面](reboot/stop-single.png) · [批次停止畫面](reboot/stop-batch.png)。均為隔離測試截圖。

## 支援範圍

|工作|實際操作與恢復|
|---|---|
|Notebook，含 GPU|設定 Kubeflow 停止註記，等待子 StatefulSet 歸零及 Pod 結束。從 Kubeflow 啟動|
|Notebook 管理的 VM|同命名空間以 owner UID、API、名稱及類別核對，同一筆管理。只操作 Notebook，等原平台停止關聯 VM、VMI 退出及 Pod 結束。原平台未連動時報逾時，不能自行宣告成功。單憑標籤不能操作 VM|
|獨立 KubeVirt VM|依既有規格使用 running=false 或 Halted，等待 VMI 和工作消失。恢復原策略，Manual VM 另需正常啟動。先核實持久磁碟與客體存檔。[KubeVirt 執行策略](https://kubevirt.io/user-guide/compute/run_strategies/)|
|Deployment、獨立 ReplicaSet、獨立 StatefulSet|透過 scale 子資源將整組副本縮至 0。原副本數記於確認畫面與執行器日誌。恢復時調回原值。若 [StatefulSet 縮容策略](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/#persistentvolumeclaim-retention) 可能刪除 PVC 就阻擋|
|Job、CronJob|暫停排程及所屬的進行中 Job。[暫停 Job](https://kubernetes.io/docs/concepts/workloads/controllers/job/#suspending-a-job) 會中斷 Pod。恢復時先核對 checkpoint、是否已有新工作及 [CronJob 補跑行為](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/#schedule-suspension)，再決定恢復哪些 Job 和排程|

不直接刪 Pod、VM、Notebook 或 PVC。獨立 Pod 缺少重建控制器，DaemonSet 和靜態 Pod 需保留。未知上層控制器、HPA、匹配 PDB、hostPath、臨時 PVC、關聯不明、VM 遷移中或磁碟無法確認時不執行。批次不會停止另有副本在別台或尚未排程的工作。逐項停止會影響整組，所有涉及的節點都須在白名單內。未排程工作的控制範圍由命名空間決定。

## 啟用與回復

正式環境仍需系統管理員安裝新版及叢集管理員授予核准的權限。舊執行器不宣告功能，前端隱藏入口。請先在隔離教學命名空間試跑。

1. 選擇已審核的程式版本。保留原 wheel、systemd unit、nodes.json 及權限清單。先確認沒有執行中作業。
2. 沿用 [既有部署說明](../deploy/NODE_MANAGEMENT.md) 的服務帳號和唯讀控制器權限。審查 [命名空間 Role 範例](../deploy/node-health/power/rbac-workloads.example.yaml)，將 Role 和 RoleBinding 的 maintenance-test 都替換為核准的命名空間。批次資源 patch 能力也允許修改其他欄位，請只在必要範圍授權。Notebook 需要 notebooks patch。獨立 VM 另需 [VM patch 權限](../deploy/node-health/power/rbac-vm.example.yaml)。所有寫入都會先做 SelfSubjectAccessReview。
3. 使用既有安裝程式產生 unit，加入 `--workload-namespace maintenance-test`。可重複給定，指定後會取代先前清單。啟用 Notebook 需 `--notebook-stop`。允許 VM 還需 `--allow-workload-vm-stop` 與已排程節點 nodes.json 的 allow_vm_stop。未排程 VM 由前述命名空間、VM 開關與權限管控。請勿把系統命名空間加入清單。
4. 由系統管理員安裝 wheel 和產生的 power unit，再執行 daemon-reload、重啟 power 執行器及 Web 服務。確認管理員入口、團隊帳號拒絕、教學帳號範圍和停止後的資料恢復。若要停用，安裝程式加 `--no-workload-stop`，更新 unit 並重啟執行器。撤回本次新增的命名空間權限。停用入口不會恢復已停止工作。

## API 與程式

管理員 GET `/api/workloads` 查詢單項清單，加 `?node=worker-1` 切換為該節點批次。POST `/api/workloads/stop` 需要同源自訂標頭、node（逐項傳空字串）、selected（後端審查指紋陣列）、confirm、reason、notified、checkpoint 和必要的 scratch 確認。202 僅代表接受任務。GET `/api/workloads/status?id=...` 讀取完成清單、當前項目和結果。操作者取自登入身分。權限、控制器與 Pod 在執行時重新核對，資源更新使用 UID 與 resourceVersion 條件。多物件寫入無跨資源交易保證。

主要程式為 workload_control.py、node_health/workload_stops.py、power_executor.py、web.py、cli.py 和 Dashboard 前端三檔。測試位於 test_workload_control.py、test_node_health_deploy.py 和 browser_workloads.py／.cjs。安裝程式為 deploy/node-health/dashboard/install.py。

## 隔離驗證

使用 `python -m pytest -q tests/test_workload_control.py tests/browser_workloads.py` 檢查逐項、批次、停止後重新預檢及保護條件。瀏覽器測試使用模擬 Kubernetes API 及 SSH，依賴說明見 [Node 安全重啟驗證](NODE_REBOOT_REVIEW.md)。正式啟用前仍需驗證目標環境的 VM 控制器、關機結果及持久化還原。
