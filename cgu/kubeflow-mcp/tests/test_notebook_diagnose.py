"""observe.notebook_diagnose for a notebook that will not start. Fakes only: no cluster."""

import json
from types import SimpleNamespace

import pytest
from kubernetes import client

from kubeflow_mcp import server

NS, NB = "alice", "train"


def notebook(annotations=None, ready="False", reason=None):
    return {
        "metadata": {"name": NB, "namespace": NS, "annotations": annotations or {}},
        "spec": {"template": {"spec": {"volumes": []}}},
        "status": {"conditions": [{"type": "Ready", "status": ready, "reason": reason}]},
    }


def pod(phase="Pending", scheduled=None, waiting=None, init_waiting=None):
    def status(name, image, why):
        state = client.V1ContainerState(
            waiting=client.V1ContainerStateWaiting(reason=why[0], message=why[1]) if why else None,
            running=None if why else client.V1ContainerStateRunning(),
        )
        return client.V1ContainerStatus(
            name=name, image=image, image_id="", ready=why is None, restart_count=0, state=state,
        )

    conditions = []
    if scheduled:
        conditions.append(client.V1PodCondition(type="PodScheduled", status="False", reason=scheduled[0], message=scheduled[1]))
    return client.V1Pod(
        metadata=client.V1ObjectMeta(name=f"{NB}-0", namespace=NS),
        spec=client.V1PodSpec(containers=[client.V1Container(name=NB)], node_name=None if scheduled else "worker-1"),
        status=client.V1PodStatus(
            phase=phase,
            conditions=conditions,
            container_statuses=None if scheduled else [status(NB, "registry/jupyter:v1", waiting)],
            init_container_statuses=[status("init", "registry/init:v1", init_waiting)] if init_waiting else None,
        ),
    )


def event(reason, message, name=NB):
    return {"type": "Warning", "reason": reason, "message": message, "involved_kind": "StatefulSet",
            "involved_name": name, "count": 3, "last_timestamp": None}


@pytest.fixture
def cluster(monkeypatch):
    """Healthy surroundings; each test sets the notebook, its Pod and the namespace events."""
    world = SimpleNamespace(
        notebook=notebook(), pod=None, events=[], quota_calls=0, logs="", log_reads=0
    )
    quota = SimpleNamespace(
        metadata=SimpleNamespace(name="kf-resource-quota"),
        status=SimpleNamespace(hard={"requests.nvidia.com/gpu": "1"}, used={"requests.nvidia.com/gpu": "1"}),
    )

    class Core:
        def read_namespaced_pod_log(self, name, namespace, container, tail_lines):
            assert (namespace, name) == (NS, world.pod.metadata.name)
            world.log_reads += 1
            return world.logs

        def list_namespaced_resource_quota(self, namespace):
            world.quota_calls += 1
            assert namespace == NS
            return SimpleNamespace(items=[quota])

    monkeypatch.setattr(server, "_get_notebook", lambda ns, name: world.notebook)
    monkeypatch.setattr(server, "_get_pod_for_notebook", lambda ns, name: world.pod)
    monkeypatch.setattr(server, "_collect_events", lambda ns: world.events)
    monkeypatch.setattr(server, "_service_for_notebook", lambda ns, name: SimpleNamespace(metadata=SimpleNamespace(name=NB)))
    monkeypatch.setattr(server, "_endpoints_for_service", lambda ns, name: None)
    monkeypatch.setattr(server, "_summarize_endpoints", lambda endpoints: {"ready": 1, "notReady": 0})
    monkeypatch.setattr(server, "_find_virtual_service", lambda ns, name: {"metadata": {"name": NB}, "spec": {}})
    monkeypatch.setattr(server, "_deployment_health", lambda ns, name: {"status": "Healthy"})
    monkeypatch.setattr(server, "_core_api", lambda: Core())
    return world


def diagnose():
    return server.notebook_diagnose(NS, NB, include_logs=True)


def categories(result):
    return {c.get("category") for c in result["suspected_causes"]}


def test_default_diagnosis_redacts_pod_logs_and_preserves_findings(cluster):
    cluster.pod = pod(waiting=("CrashLoopBackOff", "retrying"))
    cluster.logs = (
        "Jupyter: https://notebook.example.test/lab?token=mock-launch-value\n"
        "Authorization: Bearer mock-header-value\n"
        "Kernel failed to start"
    )
    result = server.notebook_diagnose(NS, NB)
    response = json.dumps(result)
    assert "mock-launch-value" not in response and "mock-header-value" not in response
    logs = next(f["detail"] for f in result["findings"] if f["title"] == "Pod logs")
    assert "lab?token=<redacted>" in logs and "Kernel failed to start" in logs
    assert "crash" in categories(result)


def test_diagnosis_redacts_before_taking_the_log_tail(cluster):
    cluster.pod = pod(phase="Running")
    # Slicing first would remove the token label but leave part of its value.
    cluster.logs = "." * 2100 + "?token=" + "mock-value-" * 200 + "\nKernel ready"
    result = diagnose()
    logs = next(f["detail"] for f in result["findings"] if f["title"] == "Pod logs")
    assert len(logs) == 2000
    assert logs.endswith("?token=<redacted>\nKernel ready")
    assert "mock-value" not in json.dumps(result)


def test_diagnosis_without_logs_skips_the_log_request(cluster):
    cluster.pod = pod(phase="Running")
    result = server.notebook_diagnose(NS, NB, include_logs=False)
    assert cluster.log_reads == 0
    assert all(f["title"] != "Pod logs" for f in result["findings"])


def test_quota_exceeded_is_named_and_shows_quota_usage(cluster):
    cluster.events = [event("FailedCreate", 'create Pod train-0 in StatefulSet train failed error: pods "train-0" is forbidden: exceeded quota: kf-resource-quota, requested: requests.nvidia.com/gpu=1, used: requests.nvidia.com/gpu=1, limited: requests.nvidia.com/gpu=1')]
    result = diagnose()
    quota = next(c for c in result["suspected_causes"] if c.get("category") == "quota")
    assert quota["cause"] == "Quota exceeded" and "requests.nvidia.com/gpu" in quota["evidence"]
    usage = next(f for f in result["findings"] if f["title"] == "ResourceQuota")["detail"]
    assert usage == [{"name": "kf-resource-quota", "hard": {"requests.nvidia.com/gpu": "1"},
                      "used": {"requests.nvidia.com/gpu": "1"}}]
    assert any(c["cause"] == "PodNotCreated" for c in result["suspected_causes"])
    assert result["undetermined"] is False


def test_scheduling_failure(cluster):
    message = "0/4 nodes are available: 1 Insufficient nvidia.com/gpu, 3 node(s) didn't match Pod's node affinity."
    cluster.pod = pod(scheduled=("Unschedulable", message))
    cluster.events = [event("FailedScheduling", message, name=f"{NB}-0")]
    result = diagnose()
    scheduling = [c for c in result["suspected_causes"] if c.get("category") == "scheduling"]
    assert {c["cause"] for c in scheduling} == {"Pod pending: Unschedulable", "Scheduling failure"}
    assert all("Insufficient nvidia.com/gpu" in c["evidence"] for c in scheduling)


@pytest.mark.parametrize("reason", ["ErrImagePull", "ImagePullBackOff", "InvalidImageName"])
def test_image_pull_failure_in_main_container(cluster, reason):
    cluster.pod = pod(waiting=(reason, 'pull access denied for registry/jupyter, repository does not exist'))
    pulls = [c for c in diagnose()["suspected_causes"] if c.get("category") == "image_pull"]
    assert [c["cause"] for c in pulls] == [reason]
    assert "registry/jupyter:v1" in pulls[0]["evidence"] and "pull access denied" in pulls[0]["evidence"]


def test_image_pull_failure_in_init_container(cluster):
    cluster.pod = pod(phase="Pending", waiting=("PodInitializing", None), init_waiting=("ErrImagePull", "not found"))
    pulls = [c for c in diagnose()["suspected_causes"] if c.get("category") == "image_pull"]
    assert len(pulls) == 1 and "'init' (registry/init:v1)" in pulls[0]["evidence"]


def test_stopped_notebook_is_not_reported_as_a_missing_pod(cluster):
    cluster.notebook = notebook({
        "kubeflow-resource-stopped": "2026-11-11T08:00:00Z",
        "kubeflow-mcp/stop-reason": "gpu-worker-1 維護（nodeadmin，Node 監控平台）",
    })
    causes = diagnose()["suspected_causes"]
    stopped = next(c for c in causes if c["cause"] == "NotebookStopped")
    assert "gpu-worker-1 維護" in stopped["evidence"]
    assert not any(c["cause"] == "PodNotCreated" for c in causes)


def test_wrong_namespace_or_name_says_so(cluster):
    cluster.notebook = None
    causes = diagnose()["suspected_causes"]
    assert [c["cause"] for c in causes if c.get("category") == "not_found"] == ["NotebookNotFound"]


def test_nothing_matched_is_reported_as_undetermined(cluster):
    cluster.notebook = notebook(ready="True")
    cluster.pod = pod(phase="Running")
    result = diagnose()
    assert result["suspected_causes"] == [] and result["undetermined"] is True
    assert {f["title"] for f in result["findings"]} >= {"Pod status", "Service endpoints", "VirtualService"}
    assert cluster.quota_calls == 0
