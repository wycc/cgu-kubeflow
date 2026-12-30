#!/usr/bin/env bash
# 從 kubeflow-mcp ServiceAccount 產生一份 token kubeconfig，
# 供「操作機」上的 kubeflow-mcp 連線正式叢集使用。
#
# 前置：當前 kubectl 已指向正式叢集且有管理權限；deploy/rbac.yaml 已套用。
# 用法：./deploy/make-kubeconfig.sh > /etc/kubeflow-mcp/kubeconfig
#
# K8s 1.26 支援 `kubectl create token`（符合本叢集版本）。
set -euo pipefail

SA_NAME="${SA_NAME:-kubeflow-mcp}"   # 重啟執行器：SA_NAME=kubeflow-node-power
SA_NS="kube-system"
CONTEXT_NAME="${SA_NAME}-prod"
TOKEN_DURATION="${TOKEN_DURATION:-8760h}"   # 預設 1 年，到期需輪替

# 取得目前叢集的 API server 與 CA
CURRENT_CTX="$(kubectl config current-context)"
CLUSTER_NAME="$(kubectl config view -o jsonpath="{.contexts[?(@.name=='${CURRENT_CTX}')].context.cluster}")"
API_SERVER="$(kubectl config view -o jsonpath="{.clusters[?(@.name=='${CLUSTER_NAME}')].cluster.server}")"
CA_DATA="$(kubectl config view --raw -o jsonpath="{.clusters[?(@.name=='${CLUSTER_NAME}')].cluster.certificate-authority-data}")"

TOKEN="$(kubectl create token "${SA_NAME}" -n "${SA_NS}" --duration="${TOKEN_DURATION}")"

cat <<EOF
apiVersion: v1
kind: Config
clusters:
  - name: ${CLUSTER_NAME}
    cluster:
      server: ${API_SERVER}
      certificate-authority-data: ${CA_DATA}
contexts:
  - name: ${CONTEXT_NAME}
    context:
      cluster: ${CLUSTER_NAME}
      user: ${SA_NAME}
current-context: ${CONTEXT_NAME}
users:
  - name: ${SA_NAME}
    user:
      token: ${TOKEN}
EOF
