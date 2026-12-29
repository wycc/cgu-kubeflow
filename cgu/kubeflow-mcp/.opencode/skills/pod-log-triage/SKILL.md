---
name: pod-log-triage
description: Read and explain the logs of any Pod (not only notebooks) - crash reasons, restarts, errors - with secrets masked. Use when the user names a Pod and wants to know what its logs say or why it keeps restarting.
compatibility: opencode
---

## When to use me

- 使用者給了 namespace 和 Pod 名稱，想看 log 在說什麼
- Pod 一直重啟（CrashLoopBackOff）、被 OOMKilled，想知道原因
- 系統元件（不是 Notebook）出錯，要看它的 log

如果是 Notebook 打不開，先用 `notebook-triage`（它會一起看 Pod 狀態、事件與 log）。

## Workflow

1. 從使用者訊息取得 `namespace` 與 Pod 名稱；缺少就先問，不要猜。只知道工作名稱時，用 `observe.namespace_recent_events(namespace=...)` 或 `observe.notebook_overview` 找出 Pod。
2. 呼叫 `observe.pod_logs(namespace, pod_name, tail_lines=200)`。
   - 多個 container 時預設讀 Notebook 主 container 或第一個；要看別的就傳 `container`（清單在 `containers`）。
   - `reason: forbidden`：目前的憑證不能讀這個 namespace 的 log。直接說明，**不要改用 kubectl 繞過**。
3. `restart_count > 0` 或 `last_termination` 有值時，再呼叫 `observe.pod_logs(..., previous=true)` 看崩潰前的 log；`reason: no_previous` 代表沒有上一次。
4. 必要時呼叫 `observe.namespace_recent_events(namespace=..., since_minutes=60, severity=["Warning"])` 對照事件。
5. 從 log 找出錯誤：例外訊息、`Error`／`Traceback`／`panic`、連線失敗、權限錯誤、`OOMKilled`（exit code 137）。

## 隱私

- log 可能含使用者資料。工具會遮蔽明顯的密碼、token、金鑰（`masked_secrets` 為遮蔽數量），但只是盡力而為。
- 回答時**只引用和問題有關的幾行**，不要整段貼出 log；看到疑似密碼或個資就不要引用。

## Output 格式

- **結論**：一句話說明 log 顯示的問題
- **關鍵 log**：最多 10 行相關內容（證據）
- **解讀**：可能原因，證據不足要明說
- **重啟資訊**：次數、上次結束原因與 exit code
- **建議**：下一步要查什麼；需要修復時交給對應 skill（例如 `notebook-triage`），修復一律先 plan

回答使用使用者的語言。這個 skill 只讀，不做任何修改。
