# 正式環境安裝指南（精簡版）

把開發機上的 kubeflow-mcp 轉移到正式操作機，用現成 kubeconfig 連正式叢集，
裝好 server 並確認 OpenCode 能呼叫工具即可。

> 路徑示範用 `/opt/kubeflow-mcp`，換成你實際路徑。
> **不要**複製開發機的 `.venv/` 與 `.opencode/node_modules/`，在目標機重建。

---

## 1. 目標機前置需求

- Python 3.10+（本專案鎖 3.10.14）
- OpenCode CLI
- Node.js 或 Bun（OpenCode plugin 依賴）
- 一份**已能連正式叢集**的 kubeconfig（`kubectl get pods -A` 跑得動就行）

```bash
python3 --version      # >= 3.10
opencode --version
node --version         # 或 bun --version
kubectl get nodes      # 確認 kubeconfig 通
```

---

## 2. 取得程式碼

```bash
git clone <your-repo-url> /opt/kubeflow-mcp
cd /opt/kubeflow-mcp
```

或從開發機 rsync（排除環境目錄）：

```bash
rsync -av --exclude='.venv' --exclude='node_modules' \
      --exclude='__pycache__' --exclude='*.egg-info' \
      ./cgu/kubeflow-mcp/ deploy@dashboard.example.org:/opt/kubeflow-mcp/
```

---

## 3. 建立 Python 環境

```bash
cd /opt/kubeflow-mcp
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
pip install -e .
python -c "import kubeflow_mcp; print('import ok')"
```

---

## 4. 建立 OpenCode plugin 依賴

```bash
cd /opt/kubeflow-mcp/.opencode
npm install        # 或：bun install
```

`.opencode/skills/` 與根目錄 `AGENTS.md` 隨程式碼一起搬。
將全域 `~/.config/opencode/skills` 連到 `/opt/kubeflow-mcp/.opencode/skills`，
可讓任何啟動目錄都使用同一份 skills；若該路徑已有內容，先保留原內容再建立連結。

---

## 5. 設定 OpenCode 連接 MCP

只維護操作機的 `~/.config/opencode/opencode.json`，不另建立專案內設定：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "kubeflow-mcp": {
      "type": "local",
      "command": ["/opt/kubeflow-mcp/.venv/bin/python", "-m", "kubeflow_mcp.server"],
      "enabled": true,
      "timeout": 2100000
    }
  }
}
```

說明：
- **不要**設 `KUBEFLOW_MCP_INCLUSTER`（這是 local kubeconfig 模式）。
- 預設讀 `~/.kube/config`。若要用別的 kubeconfig，在 MCP 設定中加入 `"environment": { "KUBECONFIG": "/path/to/kubeconfig" }`。
- 想開啟 monitor 自動修復再加 `"environment": { "KUBEFLOW_MCP_AUTO_REPAIR": "true" }`；
  `repair.*` 工具預設 `plan=True`，實際執行需呼叫時帶 `plan=false`。

---

## 6. 驗證

```bash
# (1) 純 Python 直呼，確認讀得到叢集
cd /opt/kubeflow-mcp && source .venv/bin/activate
python -c "from kubeflow_mcp.server import notebook_overview; import json; print(json.dumps(notebook_overview(), ensure_ascii=False)[:800])"
```

(2) 重啟 OpenCode 後，在裡面輸入：
```
呼叫 observe.notebook_overview
```
能回傳 notebook 列表即代表 MCP 連線成功。

---

## 權限備註（選用）

本指南直接沿用 kubeconfig 既有權限。若日後要做權限最小化或專用帳號，
可參考同目錄的 `rbac.yaml` 與 `make-kubeconfig.sh`（非必要，可忽略）。
