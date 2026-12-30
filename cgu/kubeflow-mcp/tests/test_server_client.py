"""Kubernetes client loading in the MCP server. No cluster: the loader is replaced."""

import os

from kubeflow_mcp import server


def test_renewed_kubeconfig_is_reloaded(tmp_path, monkeypatch):
    path = tmp_path / "config"
    path.write_text("old certificate")
    loads = []
    monkeypatch.setenv("KUBECONFIG", str(path))
    monkeypatch.delenv("KUBEFLOW_MCP_INCLUSTER", raising=False)
    monkeypatch.setattr(server, "_load_kube_config", lambda: loads.append(path.read_text()))
    monkeypatch.setattr(server, "_CLIENT_STAMP", object())

    server._ensure_client()
    server._ensure_client()
    assert loads == ["old certificate"]

    path.write_text("new certificate, renewed")
    os.utime(path, ns=(1, 1))  # a different mtime even on coarse filesystem clocks
    server._ensure_client()
    assert loads == ["old certificate", "new certificate, renewed"]


def test_failed_reload_is_retried(tmp_path, monkeypatch):
    path = tmp_path / "config"
    path.write_text("half written")
    calls = []

    def load():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("invalid kubeconfig")

    monkeypatch.setenv("KUBECONFIG", str(path))
    monkeypatch.delenv("KUBEFLOW_MCP_INCLUSTER", raising=False)
    monkeypatch.setattr(server, "_load_kube_config", load)
    monkeypatch.setattr(server, "_CLIENT_STAMP", object())
    try:
        server._ensure_client()
    except ValueError:
        pass
    server._ensure_client()
    server._ensure_client()
    assert len(calls) == 2


def test_in_cluster_loads_once(monkeypatch):
    loads = []
    monkeypatch.setenv("KUBEFLOW_MCP_INCLUSTER", "true")
    monkeypatch.setattr(server, "_load_kube_config", lambda: loads.append(1))
    monkeypatch.setattr(server, "_CLIENT_STAMP", object())
    server._ensure_client()
    server._ensure_client()
    assert loads == [1]
