import json
import os
import stat
import threading
import time

import pytest

from kubeflow_mcp.node_health import cli, service, web
from kubeflow_mcp.node_health.history import ReportStore
from test_node_health import ReadOnlyCore, make_node
from test_node_health_web import Checks, healthy, not_ready, request


@pytest.fixture
def dirs(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    return state, tmp_path / "reports", tmp_path / "user" / "check-request"


def test_collector_writes_group_readable_state_and_saves_history(dirs):
    state_dir, report_dir, _ = dirs
    monitor = web.LiveMonitor(Checks(healthy(), not_ready(1)), 60)
    store = ReportStore(str(report_dir), file_mode=service.SHARED_FILE_MODE)
    collector = service.Collector(monitor, str(state_dir), store, 3600, 90)
    monitor.run_once()
    state_file = state_dir / service.STATE_FILE
    data = json.loads(state_file.read_text())
    assert data["report"]["overall_status"] == "healthy" and data["checking"] is False
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o640
    saved = store.report_ids()
    assert len(saved) == 1
    for path in report_dir.rglob("*.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
    monitor.run_once()  # inside save_every: state updates, history does not
    assert json.loads(state_file.read_text())["report"]["overall_status"] == "critical"
    assert store.report_ids() == saved
    collector.last_saved -= 3601
    monitor.run_once()
    assert len(store.report_ids()) == 2
    assert store.load(store.report_ids()[-1])["comparison"] is not None


def test_collector_never_saves_failed_checks(dirs):
    state_dir, report_dir, _ = dirs
    core = ReadOnlyCore()
    core.node_error = ConnectionRefusedError("refused")
    from test_node_health import run
    monitor = web.LiveMonitor(Checks(run(core)), 60)
    store = ReportStore(str(report_dir))
    service.Collector(monitor, str(state_dir), store, 1, 90)
    monitor.run_once()
    assert store.report_ids() == []
    assert json.loads((state_dir / "state.json").read_text())["report"]["error"]


def test_state_write_failure_does_not_stop_checks(dirs, monkeypatch):
    state_dir, _, _ = dirs
    monitor = web.LiveMonitor(Checks(healthy()), 60)
    service.Collector(monitor, str(state_dir), None, 0, 90)

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service, "atomic_write", broken)
    monitor.run_once()
    assert monitor.report["overall_status"] == "healthy"
    assert monitor.failure.startswith("state_write_failed")


def test_file_source_reads_state_and_detects_stale_collector(dirs):
    state_dir, _, request_file = dirs
    source = service.FileStateSource(str(state_dir), str(request_file))
    assert source.state()["failure"].startswith("收集器尚未產生")
    monitor = web.LiveMonitor(Checks(healthy()), 60)
    service.Collector(monitor, str(state_dir), None, 0, 90)
    monitor.run_once()
    assert source.poll() is True and source.poll() is False
    state = source.state()
    assert state["report"]["overall_status"] == "healthy" and state["failure"] is None
    old = time.time() - 1000
    os.utime(state_dir / "state.json", (old, old))
    source.poll()
    assert "沒有更新" in source.state()["failure"]


def test_check_request_round_trip_without_root_writes(dirs, monkeypatch):
    state_dir, _, request_file = dirs
    monkeypatch.setattr(service, "_REQUEST_POLL_SECONDS", 0.05)
    monitor = web.LiveMonitor(Checks(healthy()), 60)
    collector = service.Collector(monitor, str(state_dir), None, 0, 90, str(request_file))
    monitor.run_once()
    requested = threading.Event()
    monitor.request_check = lambda: requested.set() or True
    collector.start_request_watcher()
    source = service.FileStateSource(str(state_dir), str(request_file))
    source.poll()
    assert source.request_check() is True
    assert stat.S_IMODE(request_file.parent.stat().st_mode) == 0o700
    assert requested.wait(2)
    assert source.request_check() is False  # cooldown
    collector.stop()


def test_file_source_without_request_file_cannot_trigger(dirs):
    state_dir, _, _ = dirs
    assert service.FileStateSource(str(state_dir)).request_check() is False


def test_proxy_secret_mode_rejects_direct_local_access(dirs):
    state_dir, report_dir, _ = dirs
    monitor = web.LiveMonitor(Checks(healthy()), 60)
    service.Collector(monitor, str(state_dir), None, 0, 90)
    monitor.run_once()
    source = service.FileStateSource(str(state_dir))
    source.start()
    secret = "s" * 40
    httpd = web.serve(source, ReportStore(str(report_dir)), "127.0.0.1", 0, None, secret)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert request(httpd, "GET", "/api/live", cookie=None)[0].status == 401
        assert request(httpd, "GET", f"/?token={secret}", cookie=None)[0].status == 401
        headers = {"X-Node-Health-Proxy": secret}
        response, body = request(httpd, "GET", "/api/live", cookie=None, headers=headers)
        assert response.status == 200
        assert json.loads(body)["report"]["overall_status"] == "healthy"
        wrong = {"X-Node-Health-Proxy": "x" * 40}
        assert request(httpd, "GET", "/api/live", cookie=None, headers=wrong)[0].status == 401
    finally:
        source.stop()
        httpd.shutdown()
        httpd.server_close()


def test_cli_serve_and_watch_validate_inputs(tmp_path):
    short = tmp_path / "secret"
    short.write_text("short")
    with pytest.raises(ValueError):
        cli._read_secret(str(short))
    assert cli.main(["serve", "--host", "0.0.0.0", "--state-dir", str(tmp_path)]) == 3
    assert cli.main(["watch", "--state-dir", str(tmp_path), "--node", "Bad Name"]) == 3


@pytest.fixture
def proxied(dirs):
    state_dir, report_dir, _ = dirs
    monitor = web.LiveMonitor(Checks(not_ready()), 60)
    service.Collector(monitor, str(state_dir), None, 0, 90)
    monitor.run_once()
    source = service.FileStateSource(str(state_dir))
    source.start()
    secret = "s" * 40
    httpd = web.serve(source, ReportStore(str(report_dir)), "127.0.0.1", 0, None, secret,
                      admin_user="nodeowner", opencode_url="https://198.51.100.25:21004")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, secret
    source.stop()
    httpd.shutdown()
    httpd.server_close()


def as_user(secret, user):
    headers = {"X-Node-Health-Proxy": secret}
    if user:
        headers["X-Node-Health-User"] = user
    return headers


def test_handoff_is_admin_only(proxied):
    httpd, secret = proxied
    for user in ("node-health", None, "NODEOWNER"):
        response, _ = request(httpd, "GET", "/api/handoff?node=gpu-1", cookie=None,
                              headers=as_user(secret, user))
        assert response.status == 403
    # Without the proxy secret, a forged user header is not even authenticated.
    forged = {"X-Node-Health-User": "nodeowner"}
    assert request(httpd, "GET", "/api/handoff?node=gpu-1", cookie=None, headers=forged)[0].status == 401
    response, body = request(httpd, "GET", "/api/handoff?node=gpu-1", cookie=None,
                             headers=as_user(secret, "nodeowner"))
    assert response.status == 200
    prompt = json.loads(body)["prompt"]
    assert 'observe.node_diagnose("gpu-1")' in prompt and "node_not_ready" in prompt
    assert "等我明確同意後才執行" in prompt


def test_handoff_validates_node(proxied):
    httpd, secret = proxied
    admin = as_user(secret, "nodeowner")
    assert request(httpd, "GET", "/api/handoff?node=Bad;Name", cookie=None, headers=admin)[0].status == 400
    assert request(httpd, "GET", "/api/handoff?node=gpu-404", cookie=None, headers=admin)[0].status == 404


def test_viewer_and_opencode_link_only_for_admin(proxied):
    httpd, secret = proxied
    _, body = request(httpd, "GET", "/api/live", cookie=None, headers=as_user(secret, "node-health"))
    team = json.loads(body)
    assert team["viewer"] == {"user": "node-health", "is_admin": False}
    assert team["opencode_url"] is None
    _, body = request(httpd, "GET", "/api/live", cookie=None, headers=as_user(secret, "nodeowner"))
    admin = json.loads(body)
    assert admin["viewer"]["is_admin"] is True
    assert admin["opencode_url"] == "https://198.51.100.25:21004"


def test_opencode_url_must_be_an_origin(dirs):
    state_dir, report_dir, _ = dirs
    source = service.FileStateSource(str(state_dir))
    with pytest.raises(ValueError):
        web.serve(source, ReportStore(str(report_dir)), "127.0.0.1", 0, None, "s" * 40,
                  opencode_url="javascript:alert(1)")
