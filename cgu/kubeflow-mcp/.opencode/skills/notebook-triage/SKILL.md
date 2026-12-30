---
name: notebook-triage
description: Diagnose a single Kubeflow notebook that is Pending, CrashLoopBackOff, ImagePullBackOff, stuck on readiness, or otherwise unreachable. Use when one specific notebook is broken.
compatibility: opencode
---

## When to use me

當使用者回報下列任一情況時載入：

- Notebook 無法打開 / 無法啟動 / 卡住 / Pending
- Notebook pod 啟動失敗、CrashLoopBackOff、ImagePullBackOff
- Notebook readiness probe 異常
- 單一 notebook 無法存取（且問題不是登入路徑）

如果是「同一個 namespace 內多個 notebook 一起出問題」，改用 `namespace-triage`。
如果是「整個 Kubeflow UI 打不開、登入失敗」，改用 `login-triage`。

## Workflow

1. 從使用者訊息抽取 `namespace` 與 `notebook_name`。若缺少任一必要參數，**先向使用者追問**，不要猜。
2. 呼叫 `observe.notebook_diagnose(namespace=..., notebook_name=..., include_logs=true)`。
3. 先讀 `suspected_causes`，再用 `findings`（events、pod status、logs）驗證解讀是否成立。把證據與解讀分開。依 `category` 判斷「無法啟動」的類型：
   - `quota`：namespace 配額不足，Pod 沒被建立。對照 `findings` 的 `ResourceQuota`（hard／used）說明哪一項超過；不要自行調整配額，請使用者找管理員。
   - `scheduling`：沒有 Node 能放這個 Pod（例如 `Insufficient nvidia.com/gpu`）。GPU 不夠時可轉 `gpu-resource-triage` 看誰占用。
   - `image_pull`：映像拉不到或名稱錯誤。列出 evidence 裡的映像與錯誤訊息（含 init container）。
   - `stopped`：Notebook 是被停止的（`kubeflow-resource-stopped`），不是故障；說明誰、為何停止，請使用者在 Kubeflow 按「啟動」。
   - `not_found`：namespace 或 notebook 名稱可能打錯，先請使用者確認。
   - `undetermined: true`：沒有符合的原因。**不要猜**，直接列出目前查到的 Pod 狀態、Notebook conditions、events 與 logs 摘要，並說明還缺哪些資訊。
4. 若診斷顯示 PVC Pending、缺少 volume、或 mount 錯誤，對每一個受影響的 PVC 呼叫 `observe.pvc_diagnose`。
5. 若 pod 本身看起來健康但 notebook 仍無法存取，呼叫 `observe.kubeflow_login_diagnose()` 排除 ingress / auth 路徑問題。
6. 只有在已陳述證據後才提案 `repair.*`；預設 `plan=true`，除非使用者明確要求執行。

## Output 格式

- **最可能根因**（一句話）
- **具體證據**：events、pod 狀態、logs 片段
- **最小行動方案**
- **是否值得嘗試 plan 模式修復**
- **證據不足時要繼續查的項目**

回答時使用使用者的語言；證據弱時要明確說出來，不要誇大確定性。

## Post-repair Verification

修復執行後（無論是 rollout restart 或 delete pod），**等 pod 重建完成**再驗證，不要提早宣告成功：

1. 重新呼叫 `observe.notebook_diagnose(namespace=..., notebook_name=..., include_logs=true)`
2. 確認 pod status 為 `Running` 且 readiness probe 通過
3. 確認 `findings` 中原本的錯誤 events / log 訊息已消失或不再新增
4. 若 pod 仍在 Pending / CrashLoop：**不要重複修復**，先比對新舊 logs 差異，再決定下一步
5. 向使用者陳述：「修復前 vs 修復後」的狀態對比，讓使用者自行確認 notebook 可正常存取
