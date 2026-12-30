# 在新叢集安裝 Node 健診網站

這份文件說明怎麼把 Node 健診網站（含重啟執行器、終端機、AI 修復）裝到一個新的 Kubernetes 叢集。
每一步都附上指令；`<尖括號>` 裡的內容要換成新叢集的實際值。

網站直接裝在主機上（systemd + nginx），不跑在 Kubernetes 裡。重啟節點要用到 SSH 金鑰和叢集維護權限，這樣可以讓它們留在獨立的系統帳號裡，網站本身碰不到。

## 0. 先決定這三件事

| 項目 | 說明 | 範例 |
|---|---|---|
| 裝在哪台主機 | 叢集的控制節點（能用 root 讀到叢集管理員 kubeconfig） | `cp-main` |
| 由哪個帳號負責網站 | 一般 Linux 帳號，要有 sudo；網站以這個帳號執行 | `<網站帳號>` |
| 瀏覽器用什麼位址連 | 主機的 IP 或 DNS 名稱 | `<主機 IP>` |

## 1. 要先有什麼

在要安裝的主機上：

```bash
python3 --version          # 3.10 以上
nginx -v                   # 只用來當 HTTPS 入口，不用啟動系統的 nginx 服務
openssl version
which ssh setsid           # 重啟執行器、終端機會用到
sudo test -f /root/.kube/config && echo "root kubeconfig OK"
```

- 套件不夠時（Ubuntu）：`sudo apt install python3-venv nginx openssl openssh-client util-linux`
- 收集器以 root 身分、用 `/root/.kube/config` 讀叢集（只讀）。kubeadm 叢集通常可以從 `/etc/kubernetes/admin.conf` 複製一份：
  `sudo install -D -m 0600 /etc/kubernetes/admin.conf /root/.kube/config`
- 讓網站帳號登出後服務繼續執行：`sudo loginctl enable-linger <網站帳號>`

## 2. 取得程式碼

下列步驟適用於 Dashboard 已合入 `cgu-1.8` 後。審查期間請使用 PR 的程式碼進行本機測試。以下指令以 `<網站帳號>` 執行，只有標示 sudo 的步驟需要提升權限。

```bash
git clone --branch cgu-1.8 https://github.com/wycc/cgu-kubeflow.git ~/cgu-kubeflow
cd ~/cgu-kubeflow/cgu/kubeflow-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/pip install pytest websocket-client && .venv/bin/python -m pytest -q   # 選做：全部通過再繼續
```

網站直接從這份程式碼的 `.venv` 執行，所以不要刪掉或搬走這個資料夾。

## 3. 設定 GPU 預期數量（有 GPU 節點才需要）

```bash
cp deploy/node-health/expected-gpus.example.yaml ~/expected-gpus.yaml
nano ~/expected-gpus.yaml     # nodes: 改成 kubectl get nodes 的名稱與每台應有的 GPU 數
```

## 4. 安裝網站（只讀模式）

要在工作負載清單顯示 Notebook CPU 和閒置判定，請依[收集器設定](deploy/NODE_MANAGEMENT.md#gpu-與閒置-notebook)在主機上設定 `PROMETHEUS_URL`。未設定時仍可查看節點狀態和 GPU 配置。

```bash
python3 deploy/node-health/dashboard/install.py --host <主機 IP> --expected-gpus ~/expected-gpus.yaml
```

腳本會：

- 在 `~/.config/kubeflow-node-health-web/` 產生登入帳密、自簽憑證（90 天）和 nginx 設定
- 在 `~/.config/systemd/user/` 寫好網站的兩個 user service
- **印出需要 sudo 的指令**（建立 `/var/lib/kubeflow-node-health`、在 `/opt/kubeflow-node-health` 安裝程式、安裝並啟動 root 收集器）

照印出的指令執行完，再啟動網站：

```bash
systemctl --user daemon-reload
systemctl --user enable --now kubeflow-node-health-web.service kubeflow-node-health-https.service
python3 deploy/node-health/dashboard/install.py credentials    # 印出網址與兩組帳密
```

- 網址是 `https://<主機 IP>:<port>/`，port 從 21900 開始找空的。防火牆要開這個 port。
- 兩組登入：`nodeadmin`（管理員，可操作）與 `nodeuser`（團隊，只能看基本資訊）。帳號名稱可用 `--admin-user`、`--team-user` 改。
- 瀏覽器會提醒憑證不受信任，這是自簽憑證的正常現象。

到這裡網站已經能看節點狀態。重啟、開機、關機按鈕都還是「模擬」，不會真的動到節點。

## 5. 啟用真的重啟（選做）

需要 root 和叢集管理員。下面以 `gpu-worker-1`、`cpu-worker-1` 兩台為例。
**控制節點、裝網站的這台主機不能被網站重啟**，執行器會直接拒絕。

**5-1 每台要被重啟的節點**：建立只能執行 `systemctl reboot` 的帳號 `nodeops`

```bash
sudo useradd --create-home --shell /bin/bash nodeops
sudo visudo -cf sudoers.example && sudo install -m 0440 sudoers.example /etc/sudoers.d/nodeops
```

`sudoers.example` 在 `deploy/node-health/power/`，先複製到該節點。

**5-2 裝網站的主機**：建立執行器帳號與設定目錄

```bash
sudo useradd --system --home-dir /var/lib/kubeflow-node-power --shell /usr/sbin/nologin kubeflow-node-power
sudo install -d -m 0750 -o root -g kubeflow-node-power /etc/kubeflow-node-power
```

**5-3 Kubernetes 權限與 kubeconfig**

```bash
sudo -v
sudo kubectl --kubeconfig /etc/kubernetes/admin.conf apply -f deploy/node-health/power/rbac.yaml
sudo kubectl --kubeconfig /etc/kubernetes/admin.conf apply -f deploy/node-health/power/rbac-controllers.yaml
sudo env KUBECONFIG=/etc/kubernetes/admin.conf SA_NAME=kubeflow-node-power deploy/make-kubeconfig.sh \
  | sudo install -m 0640 -o root -g kubeflow-node-power /dev/stdin /etc/kubeflow-node-power/kubeconfig
```

- token 一年到期，到期前重跑最後一行。
- 要讓重啟時自動停止 Notebook：再 apply `rbac-notebooks.yaml`，第 5-6 步加 `--notebook-stop`。
- 要停止其他工作（Deployment、VM 等）：照 `rbac-workloads.example.yaml`、`rbac-vm.example.yaml` 為每個核准的 namespace 建立權限，第 5-6 步加 `--workload-namespace <namespace>`（可重複）。這兩項權限較大，先取得核准。

**5-4 節點清單**：照 `deploy/node-health/power/nodes.example.json` 填寫，名稱要和 `kubectl get nodes` 一樣，`host` 填 `kubectl get nodes -o wide` 的 INTERNAL-IP，`services` 填 `kubelet` 加上實際的容器執行環境（`docker` 或 `containerd`）。

```bash
sudo install -m 0644 nodes.json /etc/kubeflow-node-power/nodes.json
```

**5-5 SSH 金鑰**：在裝網站的主機產生，公鑰放到每台節點的 `~nodeops/.ssh/authorized_keys`

```bash
sudo install -d -m 0700 -o kubeflow-node-power -g kubeflow-node-power /var/lib/kubeflow-node-power/.ssh
sudo -u kubeflow-node-power ssh-keygen -t ed25519 -N "" -f /var/lib/kubeflow-node-power/.ssh/id_ed25519
sudo cat /var/lib/kubeflow-node-power/.ssh/id_ed25519.pub
# 先核對節點的 host key 指紋，再寫入 known_hosts（執行器不會自動接受新的 host key）
ssh-keyscan -t ed25519 <節點 IP> | sudo -u kubeflow-node-power tee -a /var/lib/kubeflow-node-power/.ssh/known_hosts
sudo -u kubeflow-node-power ssh nodeops@<節點 IP> cat /proc/sys/kernel/random/boot_id    # 只讀，確認連得到
```

**5-6 安裝執行器服務**

```bash
python3 deploy/node-health/dashboard/install.py --power-node gpu-worker-1 --power-node cpu-worker-1 --notebook-stop
```

照印出的指令重裝 `/opt` 的程式、安裝 `kubeflow-node-power.service`，再重啟網站：

```bash
systemctl --user restart kubeflow-node-health-web.service
sudo systemctl status kubeflow-node-power
```

第一次真的重啟，請挑沒有使用者工作的時段，先從非 GPU 節點開始，並在旁邊看
`sudo journalctl -fu kubeflow-node-power` 和 `kubectl get node -w`。

## 6. 網頁終端機（選做）

讓管理員在網頁上 SSH 到節點。建立 `~/.config/kubeflow-node-health-web/terminal.json`（權限 600）：

```json
{
  "origin": "https://<主機 IP>:<port>",
  "control": "cp-main",
  "login": "<共用的 SSH 帳號，可省略>",
  "nodes": {
    "cp-main": {"ip": "<IP>", "port": 22, "key": "ssh-ed25519 <cp-main 的 host 公鑰>"},
    "gpu-worker-1": {"ip": "<IP>", "key": "ssh-ed25519 <host 公鑰>"}
  }
}
```

- `origin` 要和瀏覽器網址列的開頭完全一樣。
- `key` 是節點的 `/etc/ssh/ssh_host_ed25519_key.pub` 內容（公鑰，不是私鑰）。`control` 那台一定要填。
- `login` 有填時，所有連線都固定用這個帳號；沒填則每次讓使用者輸入。密碼一律由使用者在終端機輸入，網站不儲存。

再讓網站讀這個檔案：

```bash
mkdir -p ~/.config/systemd/user/kubeflow-node-health-web.service.d
printf '[Service]\nEnvironment=NODE_HEALTH_TERMINAL_CONFIG=%s\n' ~/.config/kubeflow-node-health-web/terminal.json \
  > ~/.config/systemd/user/kubeflow-node-health-web.service.d/terminal.conf
systemctl --user daemon-reload && systemctl --user restart kubeflow-node-health-web.service
```

## 7. AI 修復與 MCP（選做）

- 網站的「AI 修復」會在 OpenCode Web 建立工作階段。OpenCode Web 是另外安裝的服務，**不在這個資料夾**。
  沒有 OpenCode 時，第 4 步加 `--no-opencode-api`，網頁只提供「複製提示」。
- 讓 OpenCode 使用本專案的 MCP 工具與 skills：照 [deploy/INSTALL.md](deploy/INSTALL.md)。
- 要使用月報或 Notebook CPU 統計，另在 [MCP 啟動環境](README.md#環境變數)設定 `PROMETHEUS_URL`。MCP 不會繼承收集器的 systemd 設定。

## 8. 確認安裝成功

- [ ] `systemctl --user is-active kubeflow-node-health-web kubeflow-node-health-https` 都是 `active`
- [ ] `sudo systemctl is-active kubeflow-node-health-collector` 是 `active`
- [ ] 用 `nodeadmin` 登入，看得到所有節點；按「立即檢查」後時間會更新
- [ ] 用 `nodeuser` 登入，只看得到基本資訊，看不到操作按鈕
- [ ] （有第 5 步）在節點卡片展開「管理與詳細資訊」，按「檢查主機」，SSH、kubelet、GPU 都通過
- [ ] （有第 6 步）終端機能連到 `control` 那台並執行 `kubectl get nodes`

## 9. 之後更新程式

```bash
cd ~/cgu-kubeflow && git pull
cd cgu/kubeflow-mcp && .venv/bin/pip install -e .
python3 deploy/node-health/dashboard/install.py      # 重跑會沿用之前的設定，不用再給 --host
```

照印出的指令重裝 `/opt` 的程式並重啟收集器、執行器，最後：

```bash
systemctl --user restart kubeflow-node-health-web.service
```

網頁的 HTML、JS、CSS 直接從這份程式碼讀取，`git pull` 後重新整理網頁就會生效；Python 的改動要重啟服務才會生效。

## 常見問題

- **憑證過期（90 天）**：刪掉 `~/.config/kubeflow-node-health-web/server.crt` 和 `server.key`，重跑 `install.py`，再 `systemctl --user restart kubeflow-node-health-https.service`。
- **登出後網站停了**：沒有做 `loginctl enable-linger`。
- **重啟失敗、節點留在 cordon**：網站會顯示卡在哪一步。主機恢復後，在節點卡片按「清除維護紀錄」。
- 請依目標主機重新檢查 systemd 覆寫設定、執行路徑及目錄權限。機敏設定只放在主機上。

更多說明：[deploy/NODE_HEALTH.md](deploy/NODE_HEALTH.md)（健診項目）、[deploy/NODE_MANAGEMENT.md](deploy/NODE_MANAGEMENT.md)（管理功能與安全設計）。
