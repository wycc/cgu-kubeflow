---
name: system-pod-repair
description: Monitor and repair cluster-wide Kubernetes node and Pod health issues, especially ImagePullBackOff, ImageInspectError, stale node image cache, and cross-namespace unhealthy Pods. Use when the user asks to watch the whole system, all nodes, all Pods, auto-repair, or generate a repair report.
compatibility: opencode
---

## When to use me

當使用者描述下列任一情境時載入：

- 監看整個系統、所有節點、所有 Pod
- 全叢集 Pod 巡檢、即時回報異常、嘗試自動修復
- 多個 namespace 出現 Pod 異常，但不限定單一 namespace
- `ImagePullBackOff`、`ErrImagePull`、`ImageInspectError`、`layer does not exist`
- 使用者要求「產生修復報告」且上下文是全系統巡檢或自動修復

如果問題只限單一 notebook，改用 `notebook-triage`。
如果問題只限同一 namespace 的多個 notebook，改用 `namespace-triage`。
如果主要症狀是 PVC Pending、FailedMount、FailedAttachVolume，改用 `pvc-triage`。

## Safety model

- 先觀察、後修復；沒有 events / pod status / node status 支撐時，不要斷言根因。
- 預設使用 MCP `observe.*` / `repair.*`。若 MCP 沒有節點或跨 namespace Pod 修復能力，可用 `kubectl` fallback，但報告必須標示 `fallback_used: true`。
- 單一 Pod delete/restart 是 L0，可在使用者已表示修復意圖時執行。
- `patch nodeSelector/tolerations/imagePullPolicy` 是 L1；先簡短說明影響與回復方式，使用者未反對即可繼續。
- `cordon/drain/reboot node` 是 L2；必須取得明確同意才可執行。
- 不做 PVC/PV 破壞性操作，不刪資料卷，不輸出 secrets。

## Workflow

1. 先確認範圍：若使用者說「節點」，同時檢查 Kubernetes Node 與全叢集 Pod，避免只看 Kubeflow core deployments。
2. 觀察 Node：執行 `kubectl get nodes -o wide`，並查 Node conditions 與 Node 事件。
3. 觀察 Pod：執行 `kubectl get pods -A` 與 `kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded`。
4. 對所有異常 Pod 做 `kubectl describe pod -n <namespace> <pod>`，收集 image、node、owner、events、waiting reason。
5. 依症狀分類：
   - `ImagePullBackOff` / `ErrImagePull`：檢查 event 是否為 `pull access denied`、registry 不存在、認證問題、節點沒有本地快取。
   - `ImageInspectError` + `layer does not exist`：高度懷疑該節點 container runtime image layer/cache 壞掉。
   - `FailedScheduling`：檢查 quota、GPU、nodeSelector、taints/tolerations。
   - `CrashLoopBackOff`：讀 container logs，避免只重建 Pod。
6. 先做最小修復：對 L0 目標刪 Pod 重建，等待新 Pod 出現後再驗證。
7. 如果 `ImagePullBackOff` 是私有/本地短名 image（例如沒有 registry 的 `name:tag`），優先找同 image 已 Running 的 Pod 與所在 Node，再考慮 L1 patch 到已確認可跑的 nodeSelector/tolerations。
8. 如果 `ImageInspectError` 集中在同一節點，優先修該節點的 image cache；若工作負載無硬體限制，可暫時 L1 patch 到健康節點。
9. 若需要 fallback 到 `kubectl` 執行節點本地 Docker image repair，只能針對單一明確 image 與單一明確 node，並清楚記錄命令與臨時 Pod 名稱。完成後刪除臨時 helper Pod。
10. 修復後重查全叢集非 Running/Succeeded Pod，只有結果為空或目標 Pod 全部 Running/Ready 才宣告成功。

## Image repair fallback pattern

只有在符合以下條件時使用：

- evidence 顯示 `ImageInspectError` / `layer does not exist`
- 問題集中於單一 node
- 目標 image 已明確，不涉及 secrets
- 使用者已表達修復意圖

可使用一次性 Pod 掛載該 node 的 Docker socket，執行 `docker rmi <image> || true; docker pull <image>`。這是 fallback，報告要標示：

- `fallback_used: true`
- `fallback_reason: capability_gap`
- `fallback_actions: [kubectl run ..., kubectl logs ..., kubectl delete pod ...]`

## Output format

每次回報至少包含：

- **Scope**：節點 / Pod / namespace 範圍
- **Findings**：Node 狀態、異常 Pod 清單、events 與 waiting reason
- **Suspected Causes**：根因推測與信心程度
- **Actions**：實際修復動作，分清楚 MCP tool 與 fallback kubectl
- **Risk**：L0 / L1 / L2 與影響說明
- **Result**：修復後 Pod/Node 狀態，包含修復前 vs 修復後
- **fallback_used**：是否繞過 MCP；若有，附原因與命令摘要
- **Follow-up**：避免復發的最小建議

## Report template

```markdown
**修復報告**

- Scope: <nodes/pods/namespaces>
- Time: <timestamp or current session>
- Result: <success/partial/failed>
- fallback_used: <true/false>

**Findings**
- <evidence>

**Suspected Causes**
- <cause + confidence>

**Actions**
- <action + target + outcome>

**Risk**
- <L0/L1/L2 + impact>

**Verification**
- Before: <bad states>
- After: <good states>

**Follow-up**
- <smallest durable fix>
```

## Post-repair verification

1. 重查 `kubectl get nodes -o wide` 與 Node conditions。
2. 重查 `kubectl get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded`。
3. 對剛修復的 Pod 執行 `kubectl get pod -n <namespace> <pod> -o wide`。
4. 若仍失敗，讀最新 namespace events；不要重複同一修復超過一次。
5. 只有在所有目標 Pod `Running` 且 readiness 通過，或清楚列出剩餘 blocker 後，才完成報告。
