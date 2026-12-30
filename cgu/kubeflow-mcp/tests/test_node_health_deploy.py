"""Offline validation of deploy/node-health manifests against the Kubernetes client models."""

import json
import re
from pathlib import Path

import pytest
import yaml
from kubernetes import client

from kubeflow_mcp.node_health.evaluate import load_config

DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "node-health"
PRIMITIVES = {"str", "int", "bool", "float", "object", "datetime", "date"}
READ_VERBS = {"get", "list"}


def _docs():
    docs = []
    for name in yaml.safe_load((DEPLOY / "kustomization.yaml").read_text())["resources"]:
        docs += [d for d in yaml.safe_load_all((DEPLOY / name).read_text()) if d]
    return docs


def _check_fields(data, type_name, path):
    """Fail on any field the API schema does not define (catches typos the API would reject)."""
    if type_name in PRIMITIVES or data is None:
        return
    match = re.fullmatch(r"(?:Optional|List|list)\[(.+)\]", type_name)
    if match and type_name.startswith("Optional"):
        _check_fields(data, match.group(1), path)
        return
    if match:
        for i, item in enumerate(data):
            _check_fields(item, match.group(1), f"{path}[{i}]")
        return
    # Older clients write dict(str, T); client 31+ writes Dict[str, T].
    match = re.fullmatch(r"(?:dict\(str, (.+)\)|Dict\[str, (.+)\])", type_name)
    if match:
        for key, item in data.items():
            _check_fields(item, match.group(1) or match.group(2), f"{path}.{key}")
        return
    model = getattr(client.models, type_name)
    fields = {json_name: attr for attr, json_name in model.attribute_map.items()}
    for key, value in data.items():
        assert key in fields, f"unknown field {path}.{key}"
        _check_fields(value, model.openapi_types[fields[key]], f"{path}.{key}")


def _by_kind(kind, name=None):
    return [d for d in _docs() if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)]


@pytest.mark.parametrize("doc", _docs(), ids=lambda d: f"{d['kind']}/{d['metadata']['name']}")
def test_manifest_matches_api_schema(doc):
    type_name = f"V1{doc['kind']}"
    _check_fields(doc, type_name, doc["kind"])
    # Deserializing enforces required fields and enum values via client-side validation.
    obj = client.ApiClient()._ApiClient__deserialize(doc, type_name)
    assert obj.metadata.name == doc["metadata"]["name"]


def test_cronjob_schedule_and_safety_settings():
    (cronjob,) = _by_kind("CronJob")
    spec = cronjob["spec"]
    assert spec["schedule"] == "0 */4 * * *"
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["successfulJobsHistoryLimit"] > 0 and spec["failedJobsHistoryLimit"] > 0
    job = spec["jobTemplate"]["spec"]
    assert 0 < job["activeDeadlineSeconds"] <= 900
    assert job["backoffLimit"] <= 1
    pod = job["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["securityContext"]["runAsNonRoot"] is True
    (container,) = pod["containers"]
    security = container["securityContext"]
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"]["drop"] == ["ALL"]
    assert "limits" in container["resources"]
    assert container["args"][0] == "check"


def test_cronjob_references_existing_objects_and_persistent_reports():
    (cronjob,) = _by_kind("CronJob")
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    namespace = cronjob["metadata"]["namespace"]
    assert _by_kind("ServiceAccount", pod["serviceAccountName"])[0]["metadata"]["namespace"] == namespace
    volumes = {v["name"]: v for v in pod["volumes"]}
    claim = volumes["reports"]["persistentVolumeClaim"]["claimName"]
    assert _by_kind("PersistentVolumeClaim", claim)[0]["metadata"]["namespace"] == namespace
    configmap = _by_kind("ConfigMap", volumes["config"]["configMap"]["name"])[0]
    container = pod["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"]}
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    # Reports must land on the PVC, not the container filesystem, to outlive the Pod.
    assert env["NODE_HEALTH_REPORT_DIR"] == mounts["reports"]
    assert env["NODE_HEALTH_EXPECTED_GPUS"].startswith(mounts["config"] + "/")
    key = env["NODE_HEALTH_EXPECTED_GPUS"].rsplit("/", 1)[1]
    assert key in configmap["data"]


def test_rbac_is_read_only_and_bound_to_health_service_account():
    for role in _by_kind("ClusterRole"):
        for rule in role["rules"]:
            assert set(rule["verbs"]) <= READ_VERBS, rule
            assert "secrets" not in rule["resources"]
    for binding in _by_kind("ClusterRoleBinding") + _by_kind("RoleBinding"):
        assert binding["subjects"] == [
            {"kind": "ServiceAccount", "name": "kubeflow-node-health", "namespace": "kube-system"}
        ]
        assert _by_kind("ClusterRole", binding["roleRef"]["name"])


def test_rbac_covers_every_api_the_check_calls():
    rules = [rule for role in _by_kind("ClusterRole") for rule in role["rules"]]

    def allowed(group, resource, verb):
        return any(
            group in r["apiGroups"] and resource in r["resources"] and verb in r["verbs"]
            for r in rules
        )

    assert allowed("", "nodes", "list") and allowed("", "nodes", "get")
    assert allowed("", "pods", "list")
    assert allowed("metrics.k8s.io", "nodes", "list")
    namespaces = {b["metadata"]["namespace"] for b in _by_kind("RoleBinding")}
    assert namespaces == {"kube-system", "gpu-operator", "nvidia-device-plugin"}


def test_shipped_expected_gpu_configs_load(tmp_path):
    (configmap,) = _by_kind("ConfigMap")
    path = tmp_path / "expected-gpus.yaml"
    path.write_text(configmap["data"]["expected-gpus.yaml"])
    assert load_config(str(path)).nodes == {}
    example = load_config(str(DEPLOY / "expected-gpus.example.yaml"))
    assert example.expected_for("dgx-01") == 8 and example.expected_for("cpu-worker-01") == 0


def _installer():
    import importlib.util

    spec = importlib.util.spec_from_file_location("nh_install", DEPLOY / "dashboard" / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dashboard_nginx_switches_accounts_and_forwards_identity(tmp_path):
    meta = {"root": str(tmp_path), "host": "127.0.0.1", "https_port": 21900,
            "backend_port": 41900, "user": "nodeowner", "admin_user": "nodeadmin"}
    conf = _installer().nginx_config(meta, "p" * 40, "node-health")
    # Exact matches win over the regexes, so the current account is redirected, not re-challenged.
    assert '"admin:nodeadmin" 2;' in conf and '"team:node-health" 2;' in conf
    assert '"~^admin:" 1;' in conf and '"~^team:" 1;' in conf
    assert "add_header WWW-Authenticate 'Basic realm=\"Node Health\"' always;" in conf
    assert conf.count("proxy_set_header X-Node-Health-User $remote_user;") == 2
    assert conf.count("auth_basic off;") == 1
    upgrade = conf.split("location = /api/terminal/socket {")[1].split("location / {")[0]
    assert "auth_basic off;" in upgrade and "$remote_user" not in upgrade
    assert 'proxy_set_header X-Node-Health-User "";' in upgrade
    assert '$request_uri != "/api/terminal/socket"' in upgrade and "$request_method != GET" in upgrade
    assert conf.count('proxy_set_header Authorization "";') == 3
    assert conf.count("proxy_set_header Upgrade $http_upgrade;") == 1
    assert "location = /api/terminal/socket" in conf


def test_reboot_executor_unit_and_rbac_stay_narrow(tmp_path):
    installer = _installer()
    meta = {"root": str(tmp_path), "web_binary": "/repo/.venv/bin/kubeflow-node-health",
            "backend_port": 41900, "admin_user": "nodeadmin", "uid": 1004,
            "power_nodes": ["gpu-worker-1", "cpu-worker-1"]}
    unit = installer.power_unit(meta)
    assert "User=kubeflow-node-power" in unit and "NoNewPrivileges=true" in unit
    assert "/opt/kubeflow-node-health/bin/kubeflow-node-health power-executor" in unit
    assert "--allow-uid 1004" in unit and "--allow-node gpu-worker-1 --allow-node cpu-worker-1" in unit
    assert "--power-socket /run/kubeflow-node-power/power.sock" in installer.web_unit(meta)
    assert "--power-socket" not in installer.web_unit({**meta, "power_nodes": []})

    docs = list(yaml.safe_load_all((DEPLOY / "power" / "rbac.yaml").read_text()))
    (role,) = [d for d in docs if d["kind"] == "ClusterRole"]
    granted = {(r, v) for rule in role["rules"] for r in rule["resources"] for v in rule["verbs"]}
    assert ("pods/eviction", "create") in granted and ("nodes", "patch") in granted
    assert not {("pods", "delete"), ("secrets", "get"), ("nodes", "delete")} & granted
    # Outside the core API it may only list PodDisruptionBudgets (the reboot preflight).
    assert [r for r in role["rules"] if r["apiGroups"] != [""]] == [
        {"apiGroups": ["policy"], "resources": ["poddisruptionbudgets"], "verbs": ["list"]}]
    inventory = json.loads((DEPLOY / "power" / "nodes.example.json").read_text())
    assert set(inventory) == {"gpu-worker-1", "cpu-worker-1"}


def test_notebook_stop_is_opt_in_and_its_rbac_only_patches_notebooks(tmp_path):
    installer = _installer()
    meta = {"root": str(tmp_path), "uid": 1004, "power_nodes": ["gpu-worker-1"]}
    assert "--allow-notebook-stop" not in installer.power_unit(meta)
    assert installer.power_unit({**meta, "notebook_stop": True}).count("--allow-notebook-stop") == 1

    docs = list(yaml.safe_load_all((DEPLOY / "power" / "rbac-notebooks.yaml").read_text()))
    (role,) = [d for d in docs if d["kind"] == "ClusterRole"]
    assert role["rules"] == [{"apiGroups": ["kubeflow.org"], "resources": ["notebooks"], "verbs": ["get", "patch"]}]
    (binding,) = [d for d in docs if d["kind"] == "ClusterRoleBinding"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "kubeflow-node-power", "namespace": "kube-system"}]


def test_logins_rename_keeps_passwords(tmp_path):
    install = _installer()
    path = tmp_path / "login.json"
    first = install.logins(path, None, "nodeadmin")
    assert first["username"] == "nodeuser" and first["admin_username"] == "nodeadmin"
    assert (path.stat().st_mode & 0o777) == 0o600

    path.write_text(json.dumps({**first, "username": "node-health"}))
    assert install.logins(path, None, "nodeadmin")["username"] == "node-health"  # kept unless asked
    renamed = install.logins(path, "nodeuser", "boss")
    assert (renamed["username"], renamed["admin_username"]) == ("nodeuser", "boss")
    assert (renamed["password"], renamed["admin_password"]) == (first["password"], first["admin_password"])
    assert json.loads(path.read_text()) == renamed

    for team, admin in (("Bad Name", "nodeadmin"), ("same", "same")):
        with pytest.raises(SystemExit):
            install.logins(path, team, admin)
    assert json.loads(path.read_text()) == renamed


def test_reboot_controller_read_and_vm_change_are_separate():
    read, binding = yaml.safe_load_all((DEPLOY / "power" / "rbac-controllers.yaml").read_text())
    assert all(set(r["verbs"]) <= {"get", "list"} and "secrets" not in r["resources"] for r in read["rules"])
    assert [r for r in read["rules"] if "list" in r["verbs"]] == [
        {"apiGroups": ["kubevirt.io"], "resources": ["virtualmachines"], "verbs": ["get", "list"]}]
    change, scoped = yaml.safe_load_all((DEPLOY / "power" / "rbac-vm.example.yaml").read_text())
    assert change["kind"] == "Role" and scoped["kind"] == "RoleBinding"
    assert change["metadata"]["namespace"] == scoped["metadata"]["namespace"] == "maintenance-test"
    assert change["rules"] == [{"apiGroups": ["kubevirt.io"], "resources": ["virtualmachines"], "verbs": ["patch"]}]
    for d in (read, binding, change, scoped):
        _check_fields(d, "V1" + d["kind"], d["kind"])


def test_reviewed_workloads_are_scoped_and_opt_in():
    meta = {"uid": 1004, "power_nodes": ["worker-1"]}
    installer = _installer()
    assert "--workload-namespace" not in installer.power_unit(meta)
    unit = installer.power_unit(dict(meta, workload_namespaces=["students"], workload_vm_stop=True))
    assert "--workload-namespace students" in unit and "--allow-workload-vm-stop" in unit
    role, binding = yaml.safe_load_all((DEPLOY / "power" / "rbac-workloads.example.yaml").read_text())
    assert role["kind"] == "Role" and binding["kind"] == "RoleBinding"
    for doc in (role, binding):
        assert doc["metadata"]["namespace"] == "maintenance-test"
        _check_fields(doc, "V1" + doc["kind"], doc["kind"])
    writes = {name for rule in role["rules"] if "patch" in rule["verbs"] for name in rule["resources"]}
    assert writes == {"deployments/scale","statefulsets/scale","replicasets/scale","jobs","cronjobs"}
    assert all(set(rule["verbs"]) <= {"list", "patch"} for rule in role["rules"])
