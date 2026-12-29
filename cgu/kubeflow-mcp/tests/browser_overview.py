"""Optional dashboard chart test. Run with pytest tests/browser_overview.py."""

import subprocess
import threading
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from browser_reboot import Source
from kubeflow_mcp.node_health import web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import SECRET, cluster


def test_overview(tmp_path):
    live = cluster(("worker-a", "True"), ("worker-b", "False"))
    history = ReportStore(str(tmp_path))
    snapshot = deepcopy(live)
    for node, cores in zip(snapshot["nodes"], ("2", "8")):
        node["resources"]["allocatable"]["cpu"] = cores
        node["resources"]["usage"] = {
            "available": True,
            "raw": {"cpu": "500m", "memory": "125Gi"},
        }
    for age in (4, 28):
        when = datetime.fromisoformat(live["generated_at"]) - timedelta(hours=age)
        snapshot["generated_at"] = when.isoformat()
        snapshot["report_id"] = when.strftime("%Y%m%dT%H%M%SZ")
        history.save(snapshot)
    site = web.serve(Source(live), history, "127.0.0.1", 0, None, SECRET)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    try:
        subprocess.run(
            ["node", str(Path(__file__).with_suffix(".cjs")), str(site.server_port), SECRET],
            check=True,
            timeout=30,
        )
    finally:
        site.shutdown()
        site.server_close()
