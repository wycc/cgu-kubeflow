# OpenCode v2 與 Kubeflow MCP 升級可行性評估

評估日期：2026-10-21（Asia/Taipei）。本次只做檢查與離線驗證，未安裝 v2、未改動正式設定、未執行叢集修復。

## 判定

**有條件可行：建議先做隔離驗證，通過後再切換正式操作環境。**

現有 Kubeflow MCP 使用標準 stdio，Python 工具實作與 OpenCode plugin API 分離。依本機程式與官方相容性說明判斷，預期不需重寫 MCP server 或修改 Kubeflow 部署；主要工作在 OpenCode 設定、執行帳號、工具呈現方式與操作驗收。這是相容性評估，尚非 v2 實機驗收完成。

官方 changelog 在評估日列出的最新版本是 **2.1.2**。實作時應固定已驗證版本，避免直接追蹤 latest。[官方 changelog](https://opencode.ai/changelog)

## 評估基準

| 項目 | 檢查結果 |
| --- | --- |
| CLI | OpenCode 1.15.13 |
| MCP 啟動 | 在專案目錄執行 `.venv/bin/python -m kubeflow_mcp.server` |
| Transport | FastMCP stdio；本次握手協定 `2025-11-25` |
| Python 依賴 | 已安裝 `mcp 1.30.0`、`kubernetes 37.0.0`；宣告範圍為 `mcp>=1.2.0,<2` |
| 工具 | 握手後列出 19 個：10 個 observe、9 個 repair |
| 工具逾時 | 設定值 `2100000 ms`，即 35 分鐘 |
| Skills | 全域連結至專案的 6 個排障 skills |
| Plugin | 兩處 package.json 有 `@opencode-ai/plugin 1.4.5`；檢查範圍未發現自訂 plugin 程式或啟用設定 |

`mcp` Python 套件的 major 版本與 OpenCode 的 major 版本沒有對應關係；不能因 OpenCode 升至 v2 就將 Python MCP SDK 升至 v2。

## 移植項目與風險

| 項目 | 可行性與處理 |
| --- | --- |
| MCP server／Kubernetes API | 預期沿用現有 Python 程式、venv、RBAC 與工具名稱。驗證階段固定依賴，不同時升級 SDK。 |
| V1 設定 | v2 支援既有有效 V1 設定，先保留原檔最有利於回退；原生 v2 格式轉換可延後。 |
| Skills | 路徑與 SKILL.md 機制可沿用，仍需驗證六個 skill 的發現、載入及實際工具選擇。 |
| Plugins／自訂客戶端 | v2 的 plugin 與 server API 有破壞性變更；目前所檢查範圍未見 Kubeflow MCP 依賴這些 API。套件依賴存在本身不表示有 plugin 需移植。 |
| 工具呈現 | v2 預設 Code Mode。第一階段可對此 server 設 `codemode: false`，先驗證直接呼叫，再獨立評估 Code Mode。 |
| 帳號與憑證 | 必須確認 v2 server 的 UID、HOME、kubeconfig、模型登入、SSH 金鑰與節點 inventory。共用 opencode.json 不會同步這些資料。 |
| 長時間操作 | 工具 execution timeout 保留 35 分鐘作初始基準，另驗證 client/service 與後端逾時。逾時或取消後先確認後端狀態，不直接重送 reboot。 |
| Monitor | 現有 monitor 是 MCP 程序內的 daemon thread。v2 server 常駐後，關閉終端不宜視為監控已停止；需驗證 start/status/stop 與服務重啟行為。 |

V1 設定與破壞性變更依據：[官方移轉指南](https://dev.opencode.ai/v2/docs/migrate-v1/)。Skills 路徑依據：[官方 Skills 文件](https://dev.opencode.ai/v2/docs/skills/)。

v2 文件保留 stdio 與 legacy 握手（至 `2025-11-25`），提供 Code Mode 開關及分開的 timeout 設定。據此推論現有 server 具備協定移植條件。[官方 MCP 文件](https://dev.opencode.ai/v2/docs/mcp-servers/)

v2 預設由每個使用者的共享背景 server 執行工具，因此正式測試必須檢查 server 所在帳號。首次驗證可用 `--standalone` 減少共享服務狀態干擾。[官方 CLI 文件](https://dev.opencode.ai/v2/docs/cli/)

特別注意：`repair.monitor_start/stop/status` 沒有 `plan` 參數；不能把「所有 repair 都是預覽」當成驗收假設。程式中當 `KUBEFLOW_MCP_AUTO_REPAIR=true` 且服務降級時，monitor 會實際呼叫 rollout restart。隔離測試應明確設為 `false`。

## 原生 v2 設定草案

以下僅為待驗證草案，**未寫入正式 opencode.json**。先保留 V1 格式驗證也是可行路徑；切換此草案時應使用獨立設定副本。

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "kubeflow-mcp": {
        "type": "local",
        "command": [
          "/path/to/cgu/kubeflow-mcp/.venv/bin/python",
          "-m",
          "kubeflow_mcp.server"
        ],
        "disabled": false,
        "codemode": false,
        "protocol": "legacy",
        "environment": {
          "KUBEFLOW_MCP_AUTO_REPAIR": "false"
        },
        "timeout": {
          "startup": 30000,
          "catalog": 30000,
          "execution": 2100000
        }
      }
    }
  }
}
```

草案將原本單一 timeout 拆成啟動、目錄與執行三項；30 秒的啟動／目錄期限是待驗證的設定選擇，35 分鐘執行期限則沿用目前值。若改由其他帳號執行，需另指定該帳號可存取的 KUBECONFIG／inventory，不能直接假定可沿用 root 憑證。

權限規則應依實際正規化工具名稱設定，並驗證 observe 可執行、repair 預覽／執行的行為。保留工具內部的 plan、reboot 確認及 checkpoint 保護。[官方權限文件](https://dev.opencode.ai/v2/docs/permissions/)

## 已完成驗證與界線

- 本機 CLI 回報 `1.15.13`。
- 使用既有 Python MCP client 透過 stdio 完成 initialize 與 tools/list，共 19 個工具。
- 透過 MCP 傳入無效節點名稱，確認工具回傳結構化 `invalid_node_name`；此路徑在建立 Kubernetes client 前返回，不接觸叢集。
- 6 個具有 plan 參數的 repair 工具，其 schema 預設值皆為 true；另外 3 個是 monitor 控制／狀態工具。
- 在專案目錄執行 `.venv/bin/python -m pytest tests/test_node_ops.py -q -p no:cacheprovider`：**37 passed**，使用模擬 API／SSH。

上述結果驗證現有 server 基準與協定條件，**未驗證 v2 client、模型工具選擇、root 真實連線、長時間執行或實際節點維護**。

## 建議執行順序及通過條件

1. **保存回退資料。** 備份現有 binary、設定與 symlink 關係、六個 skills、目前未提交的 MCP 程式、依賴版本及各執行帳號的 OpenCode 資料／憑證。敏感備份留在私有位置。
2. **隔離試跑固定版本。** 使用獨立 binary、設定與 data/state/cache；先核對該版本的隔離選項，再啟動。採用原有 V1 設定或上述獨立草案，關閉 auto repair。官方目前的安裝流程使用相同的 `opencode` 命令，不能假定一般安裝會自動保留 V1。[官方安裝方式](https://dev.opencode.ai/v2/docs/)
3. **驗證操作環境。** 以正式預定帳號確認模型可用、MCP connected、19 個工具皆列出、六個 skills 可載入。以實際 UID／HOME 檢查 kubeconfig 與 SSH，避免把登入失敗誤判成 MCP 協定不相容。
4. **執行唯讀與預覽驗收。** 比較 notebook、PVC、登入、namespace、node 診斷與月報結果；對有效目標驗證 repair plan=true，確認沒有修改。確認 node_reboot 的真人確認與 checkpoint 條件仍受保護。
5. **測服務與逾時。** 用模擬延遲工具驗證長時間呼叫及取消；以 auto repair 關閉的 monitor 驗證關閉 client、重啟 service、stop/status，確認沒有意外重複監控。失敗時可依官方文件檢查 service 與 server logs。[官方排障文件](https://dev.opencode.ai/v2/docs/troubleshooting/)
6. **正式切換與觀察。** 前述驗收通過後才替換正式 binary；原生 v2 設定轉換與 Code Mode 可另行安排。實際修復／reboot 仍依現有授權與維護流程進行。

回退時先停止 v2 service、MCP 與 monitor，再恢復 V1 binary 和 V1 設定；若試跑改動共用資料，應在相關程序停止後按備份還原。不要讓 V1 讀取已轉為 v2 專用格式的檔案。共享設定會影響一般帳號與文件所述的 root 使用方式，應一起確認。

## 工作量估計

以目前未見自訂 plugin 的範圍，隔離設定與基本驗收估計 **0.5–1 個工作天**；含 root 環境、長時間工具、monitor 生命週期與回退演練，估計 **1–2 個工作天**。這是規劃估計，不含上游相容性問題修正、額外整合或需另安排的維護時段。

資料時效：官方部分入口仍可見早期 beta／opencode2 並存說明，本評估採當日 changelog 與較新的官方 dev 文件；實作前仍須對固定版本核對選項與 schema。
