---
name: gpu-resource-triage
description: Who holds the cluster's GPUs, which notebooks look idle, and (with explicit approval) stopping an idle notebook to free its GPU. Use when users ask who is using the GPU, why no GPU is free, which notebooks are idle, or to release GPUs.
compatibility: opencode
---

## When to use me

- 「GPU 被誰占走了」「為什麼沒有 GPU 可以用」
- 想知道哪些 Notebook 可能閒置、占著資源沒在用
- 想停掉閒置的 Notebook 把 GPU 讓出來

如果是「我的 Notebook 卡在 Pending」，先用 `notebook-triage` 確認是不是 GPU 不足，再回來這裡看是誰占用。
如果是 Node 的 GPU 掉卡、device plugin 異常，改用 `node-maintenance`。

## 資料的限制（回答時一定要講）

- 叢集**沒有 DCGM exporter**：只知道「誰占用幾張卡」，**不知道 GPU 使用率**。
- 叢集**沒有 notebook culling**：沒有使用者活動紀錄。「閒置」是用 CPU 用量推測（`confidence_basis: cpu_heuristic`），不是事實。
- 訓練程式大多會用到一些 CPU，但 CPU 很低時 GPU 仍可能在算；說「可能閒置」，不要說「閒置」。

## Workflow

1. 呼叫 `observe.gpu_usage()`：列出每台 Node 的 GPU 總數／已配置／剩餘，以及占用 GPU 的 Pod、Notebook、已跑多久、CPU 平均與尖峰。
2. 呼叫 `observe.idle_notebooks(gpu_only=true)`：看占 GPU 的 Notebook 哪些是 `likely_idle`。使用者也想看沒占 GPU 的閒置 Notebook 時，改用 `gpu_only=false`。
   - `too_new`：跑不到觀察時間，不下結論。
   - `unknown`：沒有 CPU 資料，不下結論。
   - `kind: vm` 的 Notebook，CPU 已經把 VM 和 VNC Pod 加總。
3. 對 `likely_idle` 的候選，可以用 `observe.pod_logs(namespace, pod, tail_lines=50)` 看最近有沒有輸出，當作補充證據；權限不足（`reason: forbidden`）就說明讀不到，不要猜。
4. 回報（見 Output）。**到這裡就停**，除非操作者明確要求釋放 GPU。

## 停止 Notebook（L2，需明確同意）

只有操作者明確說要停某個 Notebook 時才做：

1. `repair.notebook_stop(namespace, notebook_name)`（plan=true）：列出會刪哪些 Pod、釋放幾張 GPU。
2. 把影響講清楚：Pod 會被刪、沒存檔的內容會遺失；Notebook 與 workspace PVC 保留，使用者可在 Kubeflow 介面重新啟動。
3. 確認兩件事：**已通知該 Notebook 的使用者**、**操作者同意停止**。缺一就不執行。
4. 執行 `repair.notebook_stop(namespace, notebook_name, plan=false, confirm_stop=true, stop_reason="<原因，含已通知誰>")`。
5. 回傳 `reason: forbidden` 代表目前的憑證沒有修改 Notebook 的權限：直接告訴操作者改用 Node 監控平台的「GPU 與閒置 Notebook」區（管理者登入）停止，那裡有確認流程與操作紀錄。**不要改用 kubectl 或其他方式繞過**。
6. 要恢復時用 `repair.notebook_start(namespace, notebook_name)`，同樣先 plan 再確認。

一次只停一個 Notebook；不要批次停止。

## Output 格式

- **GPU 總覽**：每台 Node 總數／已配置／剩餘
- **占用者**：namespace／Notebook、張數、已跑幾小時、CPU 平均與尖峰
- **可能閒置的候選**：證據（`evidence`）與推測分開寫
- **資料限制**：沒有 GPU 使用率、閒置是推測
- **建議**：先聯絡使用者；需要釋放時走上面的停止流程

回答使用使用者的語言。

## Post-repair Verification

1. 等約一分鐘，重新呼叫 `observe.gpu_usage()`，確認該 Node 的 `free` 增加、該 Notebook 不在占用者清單。
2. Pod 還在時再等一下重查，不要重複停止。
3. 向操作者回報「停止前 vs 停止後」的 GPU 配置。
