---
name: pvc-triage
description: Triage Kubeflow PVC and notebook storage issues. Distinguish provisioning failures, attach failures, and mount failures. Use for FailedMount, FailedAttachVolume, or Pending PVCs.
compatibility: opencode
---

## When to use me

- Workspace storage `Pending` 或無法 mount
- Pods 回報 `FailedMount` / `FailedAttachVolume`
- Notebook 啟動因為 volume 卡住

如果使用者只是說「notebook 開不起來」、還不確定是不是儲存問題，先用 `notebook-triage`，它在發現 PVC 症狀時會自動轉到這裡。

## Workflow

1. 從使用者訊息抽取 `namespace` 與 `pvc_name`。若缺少，先追問。
2. 呼叫 `observe.pvc_diagnose(namespace=..., pvc_name=...)`。
3. 優先檢查 `Pending` 狀態、缺少 PV binding、以及 mount 相關事件。
4. 若該 PVC 被某 notebook 使用，呼叫 `observe.notebook_diagnose` 看 workload 影響。
5. 若 namespace 層級也出現儲存症狀，呼叫 `observe.namespace_recent_events(namespace=..., since_minutes=120, severity=["Warning"])`。
6. **明確分辨**三類失敗：
   - **Provisioning failure**：PVC 卡 Pending、StorageClass / provisioner 問題
   - **Attach failure**：PV 已 bound 但無法 attach 到 node（CSI、節點狀態）
   - **Mount failure**：已 attach 但 pod mount 失敗（權限、檔案系統、subPath）

## Output 格式

- **儲存失敗類別**（provisioning / attach / mount）
- **證據**
- **Workload 影響**
- **最小行動方案**
- **是否需要 plan 模式修復或上報儲存團隊**

回答時使用使用者的語言；證據只是暗示時要說明。

## Post-repair Verification

儲存問題修復後驗證順序：從最底層往上確認。

1. 重新呼叫 `observe.pvc_diagnose(namespace=..., pvc_name=...)` 確認 PVC 狀態為 `Bound`
2. 若是 provisioning failure 修復後：確認 PV 已建立並 bound 到 PVC
3. 若是 attach / mount failure 修復後：確認 pod events 中 `FailedMount` / `FailedAttachVolume` 不再出現
4. 呼叫 `observe.notebook_diagnose` 確認使用該 PVC 的 notebook pod 已正常 Running
5. **注意**：mount 修復有時需要 pod 完整重建（非 rolling restart）才能生效；若仍失敗，告知使用者可能需要強制刪除 pod 或由儲存管理員介入
