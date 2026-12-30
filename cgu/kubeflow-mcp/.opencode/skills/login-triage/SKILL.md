---
name: login-triage
description: Triage Kubeflow UI login, authentication, and ingress issues - Istio gateway, dex, oidc-authservice, OIDC config, RequestAuthentication. Use when users cannot reach the Kubeflow UI at all.
compatibility: opencode
---

## When to use me

- 使用者無法打開 Kubeflow UI
- 登入流程失敗 / 卡在 dex / OIDC 重導向
- centraldashboard 無法存取
- 懷疑 Istio gateway 或 ingress 異常
- OIDC 設定錯誤（issuer URL、client ID、redirect URI）

如果使用者已經登入成功、只是某個 notebook 打不開，改用 `notebook-triage`。

## Workflow

1. 呼叫 `observe.kubeflow_login_diagnose()`。
2. 依登入路徑順序逐層分析結果：

   ```
   istio-ingressgateway → Gateway spec → oidc-authservice → dex → centraldashboard
   ```

3. **OIDC 層的重點 findings**（新增）：
   - `oidc-authservice` — 可能是 Deployment 或 StatefulSet；工具自動偵測，直接看 `status`
   - `OIDC authservice config` — 檢查 `OIDC_PROVIDER`（issuer URL）、`CLIENT_ID`、`REDIRECT_URL` 是否存在且合理
   - `dex config` — 確認 `issuer` 與 `connector_types`；若 connector 為空代表 dex 未設定後端 IdP
   - `RequestAuthentication` — 若為空代表 Istio 沒有啟用 JWT 驗證，OIDC 流程不完整
   - `AuthorizationPolicy` — 確認存在保護 kubeflow namespace 的 policy
   - `oidc-authservice service endpoints` — ready=0 代表 OIDC proxy 無法接收流量

4. **常見 suspected_causes 對應處置**：

   | cause | 意義 | 建議動作 |
   |---|---|---|
   | `MissingGateway` | kubeflow-gateway 不存在 | 確認 istio-system 安裝狀態 |
   | `MissingRequestAuthentication` | Istio 未設 JWT 規則 | 確認 Kubeflow 安裝是否完整 |
   | `OIDCProviderNotConfigured` | OIDC_PROVIDER 未設定 | 編輯 `oidc-authservice-parameters` ConfigMap |
   | `OIDCServiceMissing` | oidc-authservice Service 不存在 | 重新 apply auth 層 manifest |
   | `OIDCServiceNoReadyEndpoints` | Pod 存在但 Service 無 ready endpoint | 檢查 Pod label selector 是否吻合 |
   | `DexIssuerMissing` | dex ConfigMap 沒有 issuer | 編輯 dex ConfigMap 並重啟 dex |
   | Deployment/StatefulSet `Degraded` | Pod 不健康 | `repair.rollout_restart(..., plan=true)` 驗證後執行 |

5. 檢視 `kubeflow`、`istio-system`、`auth` namespace 的 warning events。
6. 若問題在登入成功後侷限於單一 notebook，改載入 `notebook-triage`。
7. 若 control-plane deployment 降級，可提案 `repair.rollout_restart(..., plan=true)`；非 plan 模式必須等使用者明確同意。

## Output 格式

- **登入路徑中最可能損壞的環節**（gateway spec / oidc config / dex issuer / RequestAuthentication / dashboard / DNS / cert）
- **證據**（findings 內容）
- **解讀**（suspected_causes）
- **最小行動方案**
- **是否值得嘗試 plan 模式修復**
- **仍需要驗證的外部依賴**（DNS、TLS、IdP 上游）

證據與解讀分開呈現；回答使用使用者的語言。

## Post-repair Verification

1. 重新呼叫 `observe.kubeflow_login_diagnose()` 確認所有 deployment / StatefulSet 回到 `Healthy`
2. 依序確認路徑各環節：gateway → oidc-authservice（config + endpoints）→ dex（issuer + connectors）→ centraldashboard
   任一仍異常就停在該層，不往上報告正常
3. 確認 `RequestAuthentication` 存在、`OIDC_PROVIDER` 與 dex `issuer` 一致
4. 向使用者陳述每個環節的「修復前 vs 修復後」狀態
5. **外部依賴**（DNS、TLS、上游 IdP）無法透過工具驗證的，明確告知使用者需自行確認，不要假設已恢復
6. 若修復後 deployment 健康但使用者仍無法登入，引導使用者清除瀏覽器 cookie / session，再確認是否為客戶端快取問題
