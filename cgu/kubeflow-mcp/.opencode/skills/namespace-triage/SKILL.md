---
name: namespace-triage
description: Triage a Kubeflow namespace-level incident where multiple notebooks or workloads in the same namespace look unhealthy at the same time. Use for namespace-wide scans.
compatibility: opencode
---

## When to use me

- 同一個 namespace 內多個 notebook 同時異常
- 需要 namespace 層級的快速事件掃描
- 懷疑 namespace 共用資源（PVC、quota、network policy、image registry）出問題

如果只有單一 notebook 異常，改用 `notebook-triage`。

## Workflow

1. 從使用者訊息抽取 `namespace`。若缺少，先追問。
2. 呼叫 `observe.notebook_overview(namespace=...)` 找出不健康的 notebooks。
3. 呼叫 `observe.namespace_recent_events(namespace=..., since_minutes=120, severity=["Warning"])` 收集現有警告訊號。
4. 挑出最可疑的 notebooks，個別呼叫 `observe.notebook_diagnose` 深入。
5. 若單一 notebook 診斷顯示 PVC 相關症狀，呼叫 `observe.pvc_diagnose`。
6. 在多個 notebook 之間關聯重複的 event reason，再判斷可能的**共同根因**。不要把巧合誤認為相關。

## Output 格式

- **最高優先事件清單**
- **共同根因 或 單一 notebook 的關鍵問題**
- **支撐每個結論的證據**
- **最小行動方案**：修復先 `plan=true`
- **證據不足、需要再追查的項目**

回答時使用使用者的語言；分清楚證據與解讀。

## Post-repair Verification

1. 重新呼叫 `observe.notebook_overview(namespace=...)` 確認不健康 notebook 數量減少
2. 重新呼叫 `observe.namespace_recent_events(namespace=..., since_minutes=30, severity=["Warning"])` 確認新 Warning 事件已不再產生
3. 若有個別 notebook 做過修復，對每一個呼叫 `observe.notebook_diagnose` 確認 pod 狀態
4. 向使用者呈現「修復前 vs 修復後」的 namespace 健康概覽，讓使用者確認問題解除
