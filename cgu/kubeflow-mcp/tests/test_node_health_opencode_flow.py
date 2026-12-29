"""Dashboard → OpenCode shortcuts against a fake OpenCode that hands out a new id per session.

Checks what reaches OpenCode for "Notebook 無法啟動" and the GPU tool, and that every click opens
its own session: different tools never share one, and the same tool after the cooldown gets a
new one. No real OpenCode, model or cluster.
"""

import base64
import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from kubeflow_mcp.node_health import management, opencode, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health_management import ADMIN, SECRET, FakeSource, call, cluster

AUTH = "Basic " + base64.b64encode(b"opencode:oc-secret-password").decode()


class OpenCode(BaseHTTPRequestHandler):
    """POST /session gives each session its own id, like OpenCode 1.19."""

    sessions = {}
    prompts = []
    ids = itertools.count(1)

    def log_message(self, *args):
        pass

    def _reply(self, status, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Authorization") != AUTH:
            return self._reply(401)
        if self.path == "/path":
            return self._reply(200, {"directory": "/home/owner"})
        if self.path == "/skill":
            return self._reply(200, [{"name": n} for n in ("notebook-triage", "gpu-resource-triage")])
        self._reply(404)

    def do_POST(self):
        if self.headers.get("Authorization") != AUTH:
            return self._reply(401)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        url = urlsplit(self.path)
        if url.path == "/session":
            session_id = f"ses_{next(self.ids):04d}abc"
            type(self).sessions[session_id] = {**body, "directory": parse_qs(url.query)["directory"][0]}
            return self._reply(200, {"id": session_id, "directory": "/home/owner"})
        parts = url.path.split("/")
        if len(parts) == 4 and parts[1] == "session" and parts[3] == "prompt_async" and parts[2] in self.sessions:
            type(self).prompts.append((parts[2], body["parts"][0]["text"]))
            return self._reply(204)
        self._reply(404)


@pytest.fixture
def app(tmp_path, monkeypatch):
    OpenCode.sessions, OpenCode.prompts = {}, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenCode)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    source = FakeSource(cluster(("worker-1", "True")))
    client = opencode.OpenCodeClient(f"http://127.0.0.1:{server.server_port}", "https://oc.example:21004",
                                     "opencode", "oc-secret-password")
    tools = web.AdminTools.build(source, audit=management.AuditLog(), opencode=client)
    httpd = web.serve(source, ReportStore(str(tmp_path / "reports")), "127.0.0.1", 0, None, SECRET,
                      admin_user=ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, tools
    for s in (httpd, server):
        s.shutdown()
        s.server_close()


def open_tool(httpd, tool, **params):
    return call(httpd, "POST", "/api/opencode/session", body={"kind": "tool", "tool": tool, "params": params})


def session_url(session_id):
    encoded = base64.urlsafe_b64encode(b"/home/owner").decode().rstrip("=")
    return f"https://oc.example:21004/{encoded}/session/{session_id}"


def test_notebook_wont_start_reaches_opencode_with_its_parameters(app):
    httpd, tools = app
    response, result = open_tool(httpd, "notebook", namespace="alice", notebook="train-gpu")
    assert response.status == 201 and result["prompt_sent"] is True
    (session_id, session), = OpenCode.sessions.items()
    assert result["session_id"] == session_id and result["url"] == session_url(session_id)
    assert session["title"] == "Notebook 無法啟動" and session["metadata"] == {
        "source": "node-health", "kind": "tool", "tool": "notebook"}
    assert session["directory"] == "/home/owner"
    (prompted, text), = OpenCode.prompts
    assert prompted == session_id
    assert "`notebook-triage`" in text and "namespace alice" in text and "notebook train-gpu" in text
    assert "無法啟動" in text and "不要猜" in text and "plan=true" in text
    row = tools.audit.recent()[0]
    assert (row["event"], row["session_id"], row["skill"], row["result"]) == (
        "ai_session", session_id, "notebook-triage", "ok")


@pytest.mark.parametrize("params", [
    {"namespace": "alice"},                                     # notebook missing
    {"namespace": "Alice", "notebook": "train"},                # not a Kubernetes name
    {"namespace": "alice", "notebook": "train; rm -rf /"},
])
def test_bad_notebook_parameters_never_reach_opencode(app, params):
    httpd, _ = app
    response, result = open_tool(httpd, "notebook", **params)
    assert response.status == 400 and result["error"] == "invalid_params"
    assert OpenCode.sessions == {} and OpenCode.prompts == []


def test_gpu_tool_still_opens_opencode(app):
    httpd, _ = app
    response, result = open_tool(httpd, "gpu")
    assert response.status == 201
    session = OpenCode.sessions[result["session_id"]]
    assert session["title"] == "GPU 使用與閒置 Notebook" and session["metadata"]["tool"] == "gpu"
    assert "`gpu-resource-triage`" in OpenCode.prompts[0][1] and "不要停止任何 Notebook" in OpenCode.prompts[0][1]


def test_every_click_opens_its_own_session(app, monkeypatch):
    httpd, tools = app
    _, notebook = open_tool(httpd, "notebook", namespace="alice", notebook="train")
    _, gpu = open_tool(httpd, "gpu")
    assert notebook["session_id"] != gpu["session_id"] and notebook["url"] != gpu["url"]

    # The same tool again within the cooldown is refused, not sent to an old session.
    response, again = open_tool(httpd, "notebook", namespace="bob", notebook="other")
    assert response.status == 429 and again["error"] == "too_soon" and "bob" in again["prompt"]
    assert len(OpenCode.sessions) == 2

    monkeypatch.setattr(web, "SESSION_COOLDOWN_SECONDS", 0)
    _, later = open_tool(httpd, "notebook", namespace="bob", notebook="other")
    assert later["session_id"] not in (notebook["session_id"], gpu["session_id"])
    assert OpenCode.prompts[-1][0] == later["session_id"] and "namespace bob" in OpenCode.prompts[-1][1]
    assert len({r["session_id"] for r in tools.audit.recent() if r["event"] == "ai_session"}) == 3


# --- Tools under each Node card -----------------------------------------------


def open_node_tool(httpd, tool, node="worker-1", path="session"):
    return call(httpd, "POST", f"/api/opencode/{path}", body={"kind": "node_tool", "tool": tool, "node": node})


def test_node_tools_fit_the_node():
    ids = lambda node: [t["id"] for t in opencode.node_tools_for(node, "cp-main")]  # noqa: E731
    gpu_worker = {"name": "gpu-worker-1", "roles": [], "gpu": {"gpu_node": True}}
    assert ids(gpu_worker) == ["node-diagnose", "node-stuck-pods", "node-gpu", "node-preflight", "node-history"]
    assert "node-gpu" not in ids({"name": "cpu-worker-1", "roles": [], "gpu": {"gpu_node": False}})
    # No reboot check for control-plane Nodes or the host running the dashboard.
    assert "node-preflight" not in ids({"name": "gpu-worker-2", "roles": ["control-plane"], "gpu": {}})
    assert "node-preflight" not in ids({"name": "cp-main", "roles": [], "gpu": {}})


def test_node_tool_opens_a_session_for_that_node(app):
    httpd, tools = app
    response, result = open_node_tool(httpd, "node-gpu")
    assert response.status == 201
    session = OpenCode.sessions[result["session_id"]]
    assert session["title"] == "GPU 使用 worker-1"
    assert session["metadata"] == {"source": "node-health", "kind": "node_tool", "tool": "node-gpu", "node": "worker-1"}
    text = OpenCode.prompts[0][1]
    assert "`gpu-resource-triage`" in text and "只看 Node worker-1" in text and "先問我" in text
    assert tools.audit.recent()[0]["node"] == "worker-1"
    # The admin page lists the tools and where the dashboard runs, for the card filter.
    _, overview = call(httpd, "GET", "/api/admin")
    assert {t["id"] for t in overview["node_tools"]} >= {"node-diagnose", "node-preflight"}
    assert overview["dashboard_host"] == tools.power.hostname


def test_node_tool_prompt_names_the_node_and_stays_read_only(app):
    httpd, _ = app
    response, result = open_node_tool(httpd, "node-preflight", path="prompt")
    assert response.status == 200 and result["skill"] == "node-maintenance"
    assert 'observe.node_maintenance_preflight("worker-1")' in result["prompt"]
    assert "不要 cordon、drain 或 reboot" in result["prompt"]
    # A skill OpenCode has not loaded is refused before a session is created.
    response, result = open_node_tool(httpd, "node-diagnose")
    assert response.status == 409 and result["error"] == "skill_not_loaded"
    assert OpenCode.sessions == {}


@pytest.mark.parametrize("node,tool,status,error", [
    ("worker-1", "rm -rf", 404, "unknown_tool"),
    ("Bad;Node", "node-diagnose", 400, "invalid_node_name"),
    ("worker-9", "node-diagnose", 404, "node_not_in_report"),
])
def test_bad_node_tool_requests_never_reach_opencode(app, node, tool, status, error):
    httpd, _ = app
    response, result = open_node_tool(httpd, tool, node=node)
    assert response.status == status and result["error"] == error
    assert OpenCode.sessions == {} and OpenCode.prompts == []


# --- Preliminary results under the Node tools --------------------------------------


@pytest.fixture
def quick_app(tmp_path):
    """Dashboard with a workloads.json, no OpenCode: the preliminary result needs neither."""
    from kubeflow_mcp.node_health.notebooks import FileWorkloadSource

    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    snapshot = {
        "generated_at": now,
        "gpu_nodes": [{"node": "worker-1", "allocatable": 4, "allocated": 3, "free": 1}],
        "gpu_holders": [{"namespace": "alice", "pod": "train-0", "notebook": "train", "node": "worker-1",
                         "gpus": 3, "running_hours": 30.0}],
        "notebooks": [{"namespace": "alice", "notebook": "train", "node": "worker-1", "gpus": 3,
                       "verdict": "likely_idle", "evidence": "24 小時內平均 0.01 核"}],
        "notes": [],
        "node_work": {"worker-1": [{"namespace": "kubeflow", "name": "centraldashboard-1", "uid": "u1",
                                    "phase": "Running", "owner_kind": "ReplicaSet", "gpus": 0},
                                   {"namespace": "alice", "name": "train-0", "uid": "u2",
                                    "phase": "Running", "owner_kind": "StatefulSet", "gpus": 3}]},
        "stuck_pods": {"worker-1": {
            "not_starting": {"total": 1, "by_namespace": {"alice": 1}, "items": [
                {"namespace": "alice", "name": "job-1", "phase": "Pending", "age_seconds": 900,
                 "waiting_reasons": ["ContainerCreating"]}]},
            "terminating": {"total": 1, "by_namespace": {"bob": 1}, "items": [
                {"namespace": "bob", "name": "old-0", "phase": "Running", "terminating_seconds": 7200,
                 "waiting_reasons": []}]},
        }},
    }
    path = tmp_path / "workloads.json"
    path.write_text(json.dumps(snapshot))
    report = cluster(("worker-1", "True"), ("worker-2", "False"))
    source = FakeSource(report)
    store = ReportStore(str(tmp_path / "reports"))
    store.save(report)
    tools = web.AdminTools.build(source, audit=management.AuditLog(), workloads=FileWorkloadSource(str(path)))
    httpd = web.serve(source, store, "127.0.0.1", 0, None, SECRET, admin_user=ADMIN, admin=tools)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, tools
    httpd.shutdown()
    httpd.server_close()


def quick_result(httpd, tool, node="worker-1", user=ADMIN):
    return call(httpd, "GET", f"/api/nodes/{node}/quick?tool={tool}", user=user)


def test_quick_results_come_from_dashboard_data(quick_app):
    httpd, tools = quick_app
    for tool in ("node-diagnose", "node-stuck-pods", "node-preflight", "node-history"):
        response, result = quick_result(httpd, tool)
        assert response.status == 200 and result["tool"] == tool and result["headline"], tool
    _, stuck = quick_result(httpd, "node-stuck-pods")
    assert stuck["headline"] == "1 個啟動卡住、1 個刪除卡住" and stuck["tone"] == "crit"
    texts = [line["text"] for s in stuck["sections"] for line in s["lines"]]
    assert any("alice/job-1 · ContainerCreating" in t for t in texts)
    assert any("bob/old-0" in t for t in texts) and any("Node 層級" in t for t in texts)
    _, diag = quick_result(httpd, "node-diagnose", node="worker-2")
    assert diag["tone"] == "crit" and "Ready=False" in diag["headline"]
    _, history = quick_result(httpd, "node-history")
    assert "健診報告" in history["source"]
    # Nothing ran against the cluster or the executor, and nothing was audited as an action.
    assert tools.audit.recent() == [] and tools.power.recent() == []


def test_quick_gpu_lists_holders_and_idle_notebooks(quick_app):
    httpd, _ = quick_app
    response, result = quick_result(httpd, "node-gpu")
    assert response.status == 200
    assert result["headline"].startswith("GPU 4 張：已配置 3、剩 1") and result["tone"] == "warn"
    texts = [line["text"] for s in result["sections"] for line in s["lines"]]
    assert any("alice/train · 3 張" in t for t in texts) and any("占 3 張 GPU" in t for t in texts)


def test_quick_preflight_groups_work_and_flags_kubeflow_core():
    from kubeflow_mcp.node_health import quick

    plan = {"blockers": [], "warnings": [], "impact": ["2 個工作會被驅逐"],
            "work": {"known": True, "source": "executor", "status": "ok", "items": [
                {"namespace": "kubeflow", "name": "centraldashboard-1"},
                {"namespace": "alice", "name": "train-0"},
                {"namespace": "cert-manager", "name": "cm-1"}]}}
    result = quick.preflight("worker-1", plan)
    assert result["headline"] == "沒有擋下 · 會中斷 3 個工作 · 含 Kubeflow 核心服務"
    sections = {s["title"].split("（")[0]: [l["text"] for l in s["lines"]] for s in result["sections"]}
    assert sections["Kubeflow 核心服務"] == ["kubeflow：1 個（centraldashboard-1）"]
    assert sections["使用者的工作"] == ["alice：1 個（train-0）"]
    assert sections["平台服務"] == ["cert-manager：1 個（cm-1）"]
    blocked = quick.preflight("worker-1", {**plan, "blockers": [{"code": "x", "text": "其他節點未 Ready"}]})
    assert blocked["tone"] == "crit" and blocked["headline"].startswith("現在不能重啟")


def test_quick_history_tracks_when_a_problem_started():
    from kubeflow_mcp.node_health import quick

    def report(when, status, codes):
        return {"generated_at": when, "nodes": [{"name": "n1", "status": status, "findings": [
            {"code": c, "message": c, "severity": "critical"} for c in codes]}]}

    reports = [report("2026-12-03T03:00:00+00:00", "critical", ["down"]),
               report("2026-12-03T02:00:00+00:00", "critical", ["down"]),
               report("2026-12-03T01:00:00+00:00", "warning", ["slow"]),
               {"generated_at": "2026-12-03T00:30:00+00:00", "nodes": []},  # partial scope
               report("2026-12-03T00:00:00+00:00", "healthy", [])]
    result = quick.history("n1", reports)
    assert result["tone"] == "crit" and "連續 2 份" in result["headline"]
    sections = {s["title"]: [l["text"] for l in s["lines"]] for s in result["sections"]}
    assert len(sections["目前的問題"]) == 1 and "從" in sections["目前的問題"][0]
    assert sections["已恢復"][0].startswith("slow · 最後出現")
    assert len(sections["狀態變化"]) == 3


def test_quick_results_are_admin_only_and_validated(quick_app):
    httpd, _ = quick_app
    response, _ = quick_result(httpd, "node-diagnose", user="someone-else")
    assert response.status == 403
    response, result = quick_result(httpd, "node-diagnose", node="worker-9")
    assert response.status == 404 and result["error"] == "node_not_in_report"
    response, result = quick_result(httpd, "rm%20-rf")
    assert response.status == 404 and result["error"] == "unknown_tool"
    response, result = quick_result(httpd, "node-diagnose", node="Bad;Node")
    assert response.status == 400
