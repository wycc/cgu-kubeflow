"""Optional end-to-end test of the workload panel against an isolated fake cluster."""

import os
import subprocess
import threading
from pathlib import Path

from kubeflow_mcp import node_ops
from kubeflow_mcp.node_health import power_executor, web
from kubeflow_mcp.node_health.history import ReportStore
from browser_reboot import Source
from test_node_health_management import ADMIN, SECRET, cluster
from test_node_health_power import FakeOps
from test_workload_control import Teaching


def test_workloads_browser(tmp_path, monkeypatch):
    core = Teaching()
    core.link_vm()
    monkeypatch.setattr(node_ops, "_inventory", lambda node: {"allow_vm_stop": True})
    operations = FakeOps()
    ex = power_executor.Executor(
        lambda: core,
        ["worker-1"],
        run_operation=operations,
        custom_factory=lambda: core,
        workload_namespaces=["students"],
        allow_notebook_stop=True,
        allow_workload_vm_stop=True,
    )
    path = str(tmp_path / "control.sock")
    peer = power_executor.make_server(ex, path, os.getuid())
    source = Source(cluster(("worker-1", "True"), ("worker-2", "True")))
    tools = web.AdminTools.build(source, executor=power_executor.ExecutorClient(path))
    site = web.serve(
        source,
        ReportStore(str(tmp_path / "reports")),
        "127.0.0.1",
        0,
        None,
        SECRET,
        admin_user=ADMIN,
        admin=tools,
    )
    for server in (peer, site):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        subprocess.run(
            [
                "node",
                str(Path(__file__).with_suffix(".cjs")),
                str(site.server_port),
                str(tmp_path),
                ADMIN,
                SECRET,
            ],
            check=True,
            timeout=50,
        )
    finally:
        for server in (site, peer):
            server.shutdown()
            server.server_close()
    assert len(operations.calls) >= 2 and all(
        op == "preflight" for op, _, _ in operations.calls
    )
    assert sorted(k for k, _ in core.patches) == ["deployments", "jobs", "notebooks"]
    assert not core.pods and not core.actions
