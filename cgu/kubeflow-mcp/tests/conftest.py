import pytest
from types import SimpleNamespace

from kubeflow_mcp import node_ops


@pytest.fixture(autouse=True)
def fake_policy_api(monkeypatch):
    """Fake clusters have no PolicyV1Api: PDBs come from the fake core's `pdbs`."""
    def policy(core):
        def listing(**kwargs):
            pdbs = getattr(core, "pdbs", [])
            if isinstance(pdbs, Exception):
                raise pdbs
            return SimpleNamespace(items=pdbs)
        return SimpleNamespace(list_pod_disruption_budget_for_all_namespaces=listing)

    monkeypatch.setattr(node_ops, "_policy_api", policy)
