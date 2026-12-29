"""Optional Chromium smoke test: browser -> real HTTP -> Unix socket -> fake K8s and SSH."""

import os
import subprocess
import threading
import time
from pathlib import Path

from pytest import MonkeyPatch

from kubeflow_mcp import node_ops as ops
from kubeflow_mcp.node_health import power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import ADMIN, SECRET, FakeSource, cluster
from test_node_ops import BOOT_B
from test_safe_reboot import Workloads, probes


class Source(FakeSource):
    def wait_for_change(self, version, timeout):
        if version == self.version:
            time.sleep(1)
        return self.version


def test_browser(tmp_path, monkeypatch: MonkeyPatch):
    cores = {"worker-1": Workloads(["Notebook", "VM", "Deployment"]), "worker-2": Workloads([])}
    cores["worker-2"].target.metadata.name = "worker-2"
    cores["worker-2"].target.metadata.uid = "worker-2-uid"
    cores["worker-2"].target.status.addresses[0].address = "192.0.2.22"
    first = cores["worker-1"]
    entry = probes(monkeypatch, first)
    original = ops._host_checks
    boot = {}

    def ssh(target, command):
        assert command[-1] == "reboot"
        boot[target["name"]] = time.monotonic()
        return {"returncode": 255}

    def host(target, expected):
        name = target["name"]
        if name in boot and name == "worker-1" and time.monotonic() - boot[name] > 5:
            first.target.status.node_info.boot_id = BOOT_B
        result = original(target, expected)
        result["boot_id"] = cores[name].target.status.node_info.boot_id
        return result

    monkeypatch.setattr(ops, "_ssh", ssh)
    monkeypatch.setattr(ops, "_host_checks", host)
    monkeypatch.setattr(ops, "_inventory", lambda name: dict(entry, name=name))

    def run(factory, operation, name, **kwargs):
        if operation == "reboot":
            kwargs["timeout"] = 15 if name == "worker-1" else 3
        return ops.run_operation(lambda: cores[name], operation, name, **kwargs)

    executor = power_executor.Executor(
        lambda: first,
        cores,
        run_operation=run,
        allow_notebook_stop=True,
        custom_factory=lambda: first,
        history_path=tmp_path / "history.json",
        require_review=True,
    )
    path = str(tmp_path / "test.sock")
    socket_server = power_executor.make_server(executor, path, os.getuid())
    source = Source(cluster(("worker-1", "True"), ("worker-2", "True")))
    tools = web.AdminTools.build(source, executor=power_executor.ExecutorClient(path))
    tools.power.poll_seconds = 0.1
    httpd = web.serve(
        source,
        ReportStore(str(tmp_path / "reports")),
        "127.0.0.1",
        0,
        None,
        SECRET,
        admin_user=ADMIN,
        admin=tools,
    )
    for server in (socket_server, httpd):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        subprocess.run(
            [
                "node",
                str(Path(__file__).with_suffix(".cjs")),
                str(httpd.server_port),
                str(tmp_path),
                ADMIN,
                SECRET,
            ],
            timeout=60,
            check=True,
        )
    finally:
        for server in (httpd, socket_server):
            server.shutdown()
            server.server_close()
    assert boot.keys() == cores.keys()
    assert not first.target.spec.unschedulable and cores["worker-2"].target.spec.unschedulable
