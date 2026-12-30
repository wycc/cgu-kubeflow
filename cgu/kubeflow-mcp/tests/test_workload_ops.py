"""GPU holders, idle notebooks, Pod logs and notebook stop/start. Fakes only: no cluster or Prometheus."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace as NS
from urllib import request

import pytest
from kubernetes.client import ApiException

from kubeflow_mcp import server, workload_ops as wo
from kubeflow_mcp.node_health import cli

NOW = datetime.now(timezone.utc)


def pod(namespace, name, node="worker-1", gpus=0, notebook=None, owner="StatefulSet", hours=48,
        containers=None, restarts=0, last=None, volumes=None):
    names = containers or [notebook or name]
    resources = NS(limits={"nvidia.com/gpu": str(gpus)} if gpus else {}, requests={})
    return NS(
        metadata=NS(namespace=namespace, name=name, uid=f"{name}-uid", annotations={},
                    labels={"notebook-name": notebook} if notebook else {},
                    owner_references=[NS(kind=owner, name=f"{name}-owner", uid=f"{name}-owner-uid",
                                         controller=True)] if owner else []),
        spec=NS(node_name=node, volumes=volumes, containers=[NS(name=n, resources=resources if i == 0 else None)
                                                             for i, n in enumerate(names)]),
        status=NS(phase="Running", start_time=NOW - timedelta(hours=hours),
                  container_statuses=[NS(name=n, restart_count=restarts, last_state=NS(terminated=last))
                                      for n in names]),
    )


class FakeCore:
    def __init__(self, pods=(), nodes=(), log="", forbidden=False):
        self.pods = list(pods)
        self.nodes = list(nodes)
        self.log = log
        self.forbidden = forbidden
        self.log_calls = []

    def _deny(self):
        if self.forbidden:
            raise ApiException(status=403, reason="Forbidden")

    def list_node(self):
        return NS(items=self.nodes)

    def list_pod_for_all_namespaces(self, field_selector=None, label_selector=None):
        self._deny()
        pods = self.pods
        if label_selector:
            pods = [p for p in pods if label_selector in p.metadata.labels]
        return NS(items=pods)

    def list_namespaced_pod(self, namespace, label_selector=None):
        key, value = label_selector.split("=")
        return NS(items=[p for p in self.pods if p.metadata.namespace == namespace
                         and p.metadata.labels.get(key) == value])

    def read_namespaced_pod(self, name, namespace):
        self._deny()
        for p in self.pods:
            if (p.metadata.namespace, p.metadata.name) == (namespace, name):
                return p
        raise ApiException(status=404, reason="Not Found")

    def read_namespaced_pod_log(self, **kwargs):
        self.log_calls.append(kwargs)
        if kwargs["previous"] and not self.log:
            raise ApiException(status=400, reason="Bad Request")
        return self.log


class FakeCustom:
    def __init__(self, annotations=None, forbidden_patch=False):
        self.notebook = {"metadata": {"name": "nb", "annotations": dict(annotations or {})}}
        self.patches = []
        self.forbidden_patch = forbidden_patch

    def get_namespaced_custom_object(self, group, version, namespace, plural, name):
        assert (group, version, plural) == ("kubeflow.org", "v1", "notebooks")
        return self.notebook

    def patch_namespaced_custom_object(self, group, version, namespace, plural, name, body):
        if self.forbidden_patch:
            raise ApiException(status=403, reason="Forbidden")
        self.patches.append((namespace, name, body))


def node(name, gpus):
    return NS(metadata=NS(name=name), status=NS(allocatable={"nvidia.com/gpu": str(gpus)} if gpus else {}))


def prom_for(cpu):
    """cpu: {(namespace, pod): (avg, peak)}; answers the two subqueries cpu_by_pod sends."""
    queries = []

    def prom(query):
        queries.append(query)
        index = 0 if query.startswith("avg_over_time") else 1
        return [{"metric": {"namespace": ns, "pod": p}, "value": [0, str(v[index])]}
                for (ns, p), v in cpu.items()]

    prom.queries = queries
    return prom


@pytest.mark.parametrize("setting", [None, "  "])
def test_missing_prometheus_does_not_attempt_requests(monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("PROMETHEUS_URL", raising=False)
    else:
        monkeypatch.setenv("PROMETHEUS_URL", setting)

    def unexpected(*args, **kwargs):
        pytest.fail("unconfigured metrics must not trigger an HTTP or ConfigMap request")

    monkeypatch.setattr(request, "urlopen", unexpected)
    monkeypatch.setattr(server, "_core_api", unexpected)
    args = cli.build_parser().parse_args(["watch", "--state-dir", "/tmp"])
    assert args.prometheus_url == setting
    core = FakeCore(pods=[pod("lab", "nb-0", gpus=1, notebook="nb")])
    gpu = wo.gpu_usage(core, wo.prometheus_query(args.prometheus_url))
    assert gpu["status"] == "OK" and gpu["holders"][0]["gpus"] == 1
    assert gpu["holders"][0]["cpu_avg_cores"] is None
    assert "PROMETHEUS_URL" in gpu["warnings"][0]
    idle = wo.idle_notebooks(core, server._prom_query)
    assert idle["notebooks"][0]["verdict"] == "unknown" and idle["idle_gpus"] == 0
    assert "PROMETHEUS_URL" in idle["warnings"][0]
    report = server.monthly_report("lab")
    assert report["status"] == "FAIL" and "PROMETHEUS_URL" in report["error"]


def test_prometheus_environment_and_watch_override(monkeypatch):
    calls = []

    def urlopen(url, timeout):
        calls.append((url, timeout))
        return BytesIO(b'{"status":"success","data":{"result":[{"value":[1,"2"]}]}}')

    monkeypatch.setattr(request, "urlopen", urlopen)
    monkeypatch.setenv("PROMETHEUS_URL", "https://metrics.example.org/prom/")
    parser = cli.build_parser()
    watch = ["watch", "--state-dir", "/tmp"]
    assert parser.parse_args(watch).prometheus_url == "https://metrics.example.org/prom/"
    args = parser.parse_args(watch + ["--prometheus-url", "http://override.example.org:9090"])
    expected = [{"value": [1, "2"]}]
    assert wo.prometheus_query(args.prometheus_url, timeout=5)("up") == expected
    assert server._prom_query("up") == expected
    assert server._prom_query_range("up", 1, 2, 1) == expected
    assert calls == [
        ("http://override.example.org:9090/api/v1/query?query=up", 5),
        ("https://metrics.example.org/prom/api/v1/query?query=up", 30),
        ("https://metrics.example.org/prom/api/v1/query_range?query=up&start=1&end=2&step=1", 30),
    ]


def test_gpu_usage_lists_holders_and_free_cards_without_claiming_utilisation():
    core = FakeCore(
        pods=[pod("team-a", "train-0", "gpu-1", gpus=2, notebook="train"),
              pod("team-b", "web", "gpu-1", owner="ReplicaSet")],
        nodes=[node("gpu-1", 4), node("cpu-1", 0)],
    )
    prom = prom_for({("team-a", "train-0"): (0.8, 2.5)})
    result = wo.gpu_usage(core, prom, window_hours=12)
    assert result["status"] == "OK" and result["gpu_utilisation"] is None
    assert result["nodes"] == [{"node": "gpu-1", "allocatable": 4, "allocated": 2, "free": 2}]
    [holder] = result["holders"]
    assert holder["notebook"] == "train" and holder["gpus"] == 2
    assert (holder["cpu_avg_cores"], holder["cpu_peak_cores"]) == (0.8, 2.5)
    assert "DCGM" in result["notes"][0]
    assert all('namespace=~"team-a"' in q and "[12h:10m]" in q for q in prom.queries)


def test_gpu_usage_reports_prometheus_and_permission_failures():
    def down(query):
        raise ValueError("connection refused")

    result = wo.gpu_usage(FakeCore(pods=[pod("a", "x-0", gpus=1)]), down)
    assert result["status"] == "OK" and "Prometheus" in result["warnings"][0]
    assert result["holders"][0]["cpu_avg_cores"] is None
    denied = wo.gpu_usage(FakeCore(forbidden=True), prom_for({}))
    assert denied["status"] == "FAIL" and denied["reason"] == "forbidden"
    assert wo.gpu_usage(FakeCore(), prom_for({}), window_hours=0)["status"] == "FAIL"


def test_idle_notebooks_sums_vm_pods_so_a_busy_vm_is_not_idle():
    core = FakeCore(pods=[
        pod("lab", "quiet-0", gpus=1, notebook="quiet"),
        pod("lab", "vm-0", notebook="vm"),
        pod("lab", "virt-launcher-vm-abc", node="worker-2", notebook="vm", owner="VirtualMachineInstance"),
        pod("lab", "vnc-bridge-vm-1", notebook="vm", owner="ReplicaSet"),
        pod("lab", "fresh-0", notebook="fresh", hours=2),
        pod("lab", "nodata-0", notebook="nodata"),
        pod("lab", "vnc-bridge-orphan", notebook="orphan", owner="ReplicaSet"),
    ])
    prom = prom_for({
        ("lab", "quiet-0"): (0.002, 0.004),
        ("lab", "vm-0"): (0.001, 0.002),
        ("lab", "virt-launcher-vm-abc"): (0.15, 0.3),
        ("lab", "fresh-0"): (0.0, 0.0),
    })
    result = wo.idle_notebooks(core, prom)
    verdicts = {r["notebook"]: r["verdict"] for r in result["notebooks"]}
    assert verdicts == {"quiet": "likely_idle", "vm": "active", "fresh": "too_new", "nodata": "unknown"}
    vm = next(r for r in result["notebooks"] if r["notebook"] == "vm")
    assert vm["kind"] == "vm" and vm["cpu_avg_cores"] == 0.151 and len(vm["pods"]) == 3
    assert vm["node"] == "worker-2"  # where virt-launcher runs, not the notebook Pod
    assert "沒有 CPU 資料" in vm["evidence"]  # the bridge had no series
    assert result["notebooks"][0]["notebook"] == "quiet" and result["idle_gpus"] == 1
    assert result["confidence_basis"] == "cpu_heuristic" and "推測" in result["notes"][0]
    gpu_only = wo.idle_notebooks(core, prom, gpu_only=True)
    assert [r["notebook"] for r in gpu_only["notebooks"]] == ["quiet"]


def test_idle_notebooks_validates_thresholds():
    assert wo.idle_notebooks(FakeCore(), prom_for({}), cpu_threshold_cores=0)["status"] == "FAIL"
    assert wo.idle_notebooks(FakeCore(), prom_for({}), window_hours=500)["status"] == "FAIL"


def test_pod_logs_picks_the_notebook_container_and_masks_secrets():
    core = FakeCore(
        pods=[pod("lab", "nb-0", notebook="nb", containers=["istio-proxy", "nb"], restarts=2,
                  last=NS(reason="OOMKilled", exit_code=137, finished_at=NOW))],
        log=("start\npassword=hunter2 token: abc123\nAuthorization: Bearer abcdefghijkl\n"
             "url https://x/?token=zzz&a=1\nkey sk-abcdefghijklmnopqrstu\n"),
    )
    result = wo.pod_logs(core, "lab", "nb-0", tail_lines=50, since_minutes=30)
    assert result["status"] == "OK" and result["container"] == "nb"
    assert result["restart_count"] == 2 and result["last_termination"]["reason"] == "OOMKilled"
    for secret in ("hunter2", "abc123", "abcdefghijkl", "zzz", "sk-abcdefghijklmnopqrstu"):
        assert secret not in result["log"]
    assert result["masked_secrets"] >= 5 and result["log"].startswith("start")
    call = core.log_calls[0]
    assert call["tail_lines"] == 50 and call["since_seconds"] == 1800 and call["limit_bytes"] == wo.MAX_LOG_BYTES


def test_pod_logs_rejects_bad_input_and_explains_errors():
    core = FakeCore(pods=[pod("lab", "nb-0", notebook="nb")])
    assert wo.pod_logs(core, "Lab", "nb-0")["status"] == "FAIL"
    assert wo.pod_logs(core, "lab", "nb-0; rm -rf /")["status"] == "FAIL"
    assert wo.pod_logs(core, "lab", "nb-0", tail_lines=5000)["status"] == "FAIL"
    assert wo.pod_logs(core, "lab", "nb-0", container="other")["containers"] == ["nb"]
    assert wo.pod_logs(core, "lab", "missing")["reason"] == "not_found"
    assert wo.pod_logs(core, "lab", "nb-0", previous=True)["reason"] == "no_previous"
    assert wo.pod_logs(FakeCore(forbidden=True), "lab", "nb-0")["reason"] == "forbidden"
    assert [c["previous"] for c in core.log_calls] == [True]  # only the previous-log attempt reached the API


def test_notebook_stop_plans_then_needs_confirmation_and_reason():
    core = FakeCore(pods=[pod("lab", "nb-0", gpus=1, notebook="nb"),
                          pod("lab", "virt-launcher-nb-x", notebook="nb", owner="VirtualMachineInstance")])
    custom = FakeCustom()
    plan = wo.notebook_stop(custom, core, "lab", "nb")
    assert plan["status"] == "PLAN" and plan["risk"] == "L2"
    assert plan["impact"]["gpus_released"] == 1 and len(plan["impact"]["pods"]) == 2
    assert any("PVC" in e for e in plan["effects"]) and custom.patches == []
    for kwargs in ({"confirm_stop": False, "stop_reason": "閒置三天"}, {"confirm_stop": True, "stop_reason": "x"}):
        assert wo.notebook_stop(custom, core, "lab", "nb", plan=False, **kwargs)["status"] == "FAIL"
    assert custom.patches == []
    done = wo.notebook_stop(custom, core, "lab", "nb", plan=False, confirm_stop=True, stop_reason="閒置三天，已通知")
    assert done["status"] == "OK" and done["result"] == "stop_requested"
    [(namespace, name, body)] = custom.patches
    annotations = body["metadata"]["annotations"]
    assert (namespace, name) == ("lab", "nb") and annotations[wo.STOP_ANNOTATION]
    assert annotations[wo.STOP_REASON_ANNOTATION] == "閒置三天，已通知"


def test_notebook_stop_and_start_are_idempotent_and_report_permissions():
    stopped = FakeCustom({wo.STOP_ANNOTATION: "2026-11-01T00:00:00Z", wo.STOP_REASON_ANNOTATION: "idle"})
    assert wo.notebook_stop(stopped, FakeCore(), "lab", "nb", plan=False, confirm_stop=True,
                            stop_reason="again")["result"] == "already_stopped"
    assert wo.notebook_start(FakeCustom(), "lab", "nb", plan=False, confirm_start=True)["result"] == "already_running"
    plan = wo.notebook_start(stopped, "lab", "nb")
    assert plan["status"] == "PLAN" and plan["stop_reason"] == "idle"
    assert wo.notebook_start(stopped, "lab", "nb", plan=False)["status"] == "FAIL"
    assert wo.notebook_start(stopped, "lab", "nb", plan=False, confirm_start=True)["result"] == "start_requested"
    assert all(v is None for v in stopped.patches[0][2]["metadata"]["annotations"].values())
    denied = wo.notebook_stop(FakeCustom(forbidden_patch=True), FakeCore(), "lab", "nb",
                              plan=False, confirm_stop=True, stop_reason="閒置三天")
    assert denied["reason"] == "forbidden"
    assert wo.notebook_stop(FakeCustom(), FakeCore(), "lab", "Bad_Name")["status"] == "FAIL"


def test_server_registers_the_new_tools():
    import asyncio

    from kubeflow_mcp import server

    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"observe.gpu_usage", "observe.idle_notebooks", "observe.pod_logs",
            "repair.notebook_stop", "repair.notebook_start"} <= names


@pytest.mark.parametrize("text", ["no secrets here", "passwordless login ok"])
def test_redact_leaves_plain_text_alone(text):
    assert wo.redact(text) == (text, 0)
