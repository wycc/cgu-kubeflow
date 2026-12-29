"""Explicit stops for teaching namespaces. No eviction, SSH, deletion or arbitrary patches."""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timezone

from kubernetes import client

from kubeflow_mcp import node_ops as nodes
from kubeflow_mcp.maintenance_workloads import (
    RESOURCES,
    TIMEOUT,
    STOP_ANNOTATION,
    STOP_BY_ANNOTATION,
    STOP_REASON_ANNOTATION,
    fingerprint,
)

SCALE = {"Deployment", "StatefulSet", "ReplicaSet"}
ROOTS = SCALE | {"Job", "CronJob", "Notebook", "VirtualMachine"}
PARENT = {
    "ReplicaSet": "Deployment",
    "Job": "CronJob",
    "StatefulSet": "Notebook",
    "VirtualMachineInstance": "VirtualMachine",
    "VirtualMachine": "Notebook",
}
PROTECTED = nodes.SYSTEM_NAMESPACES | {
    "default",
    "kube-public",
    "kube-node-lease",
    "kubeflow",
    "istio-system",
    "kubevirt",
    "cdi",
    "argocd",
    "monitoring",
    "cert-manager",
    "nvidia-device-plugin",
}


def _complete(response):
    if (response.get("metadata") or {}).get("continue"):
        raise ValueError("清單不完整，請重新查詢")
    return response["items"]


def _meta(obj):
    return obj["metadata"]


def _job_active(obj):
    status = obj.get("status") or {}
    return not (
        status.get("completionTime")
        or any(
            c.get("type") in {"Complete", "Failed"} and c.get("status") == "True"
            for c in status.get("conditions", [])
        )
    )


def _enabled(kind, obj):
    spec = obj["spec"]
    if kind in SCALE:
        return spec.get("replicas", 1) > 0
    if kind in {"Job", "CronJob"}:
        return not spec.get("suspend") and (kind == "CronJob" or _job_active(obj))
    if kind == "Notebook":
        return STOP_ANNOTATION not in (_meta(obj).get("annotations") or {})
    if kind == "VirtualMachine":
        return spec.get("running") is True or spec.get("runStrategy") in {
            "Always",
            "RerunOnFailure",
        }
    return False


def _ref_ok(ref, kind, obj):
    versions = {"/".join(RESOURCES[kind][:2])}
    if kind == "Notebook":
        versions.add("kubeflow.org/v1beta1")
    return (
        ref.get("kind") == kind
        and ref.get("apiVersion") in versions
        and ref.get("name") == _meta(obj)["name"]
        and ref.get("uid") == _meta(obj)["uid"]
    )


def _parent(kind, obj, objects):
    refs = _meta(obj).get("ownerReferences") or []
    if not refs:
        return None
    if len(refs) != 1 or kind not in PARENT:
        return False
    ref = refs[0]
    key = ref.get("uid")
    if key not in objects or (kind != "VirtualMachine" and not ref.get("controller")):
        return False
    parent, resource = objects[key]
    if parent != PARENT[kind] or not _ref_ok(ref, parent, resource):
        return False
    return key


class WorkloadControl:
    """Construct the complete ownership graph before restricting the view to a Node."""

    def __init__(self, core, namespaces, allowed, notebook=False, vm=False):
        self.core = core
        self.api = getattr(core, "controller_api", None) or client.CustomObjectsApi(
            core.api_client
        )
        self.namespaces = sorted(set(namespaces))
        self.allowed = set(allowed)
        self.notebook = notebook
        self.vm = vm
        self._pod_uids = {}

    def _objects(self, ns):
        objects = {}
        for kind, (group, version, plural) in RESOURCES.items():
            for obj in _complete(
                self.api.list_namespaced_custom_object(
                    group, version, ns, plural, _request_timeout=TIMEOUT
                )
            ):
                meta = _meta(obj)
                if meta["namespace"] != ns or not meta["uid"] or meta["uid"] in objects:
                    raise ValueError("無法核對工作身分")
                objects[meta["uid"]] = kind, obj
        return objects

    def _groups(self, ns):
        objects = self._objects(ns)
        parents = {k: _parent(*item, objects) for k, item in objects.items()}
        roots, groups = {}, defaultdict(list)
        for uid, item in objects.items():
            root = uid
            while parents[root]:
                root = parents[root]
            roots[uid] = root
            groups[root].append(item)
        pods = defaultdict(list)
        unknown = set()
        result = self.core.list_namespaced_pod(ns, _request_timeout=TIMEOUT)
        if getattr(getattr(result, "metadata", None), "_continue", None):
            raise ValueError("Pod 清單不完整")
        for pod in result.items:
            if not nodes._live(pod):
                continue
            owner = nodes._owner(pod)
            if not owner or owner.uid not in objects:
                pods[None].append(pod)
                continue
            root = roots[owner.uid]
            kind, obj = objects[owner.uid]
            if (
                kind != owner.kind
                or owner.name != _meta(obj)["name"]
                or owner.api_version != "/".join(RESOURCES[kind][:2])
                or len([r for r in pod.metadata.owner_references if r.controller]) != 1
            ):
                unknown.add(root)
            pods[root].append(pod)
        # A label can veto a stop, never authorize it.
        by_name = {
            _meta(obj)["name"]: uid
            for uid, (kind, obj) in objects.items()
            if kind == "Notebook"
        }
        for uid, (kind, obj) in objects.items():
            label = (_meta(obj).get("labels") or {}).get("notebook-name")
            if (
                label
                and kind in {"VirtualMachine", "StatefulSet"}
                and by_name.get(label) != roots[uid]
            ):
                unknown.update([roots[uid], by_name.get(label)])
        return objects, parents, groups, pods, unknown

    def _targets(self, kind, obj, group):
        targets = [(kind, obj)]
        if kind == "CronJob":
            targets += [(k, x) for k, x in group if k == "Job" and _enabled(k, x)]
        return targets

    def _guard(self, ns, kind, obj, group, pods, node_names, scope, hpas, pdbs):
        if kind not in ROOTS or any(
            _meta(o).get("deletionTimestamp") for _, o in group
        ):
            return "控制器不支援或正在刪除"
        if not node_names <= self.allowed or (scope and node_names != {scope}):
            return "跨節點副本或節點未授權，請核對全部副本"
        if scope and any(not p.spec.node_name for p in pods):
            return "另有未排程的副本，請逐項核對"
        if any(p.metadata.deletion_timestamp for p in pods):
            return "Pod 正在結束，請重新整理"
        if any((k, _meta(o)["name"]) in hpas for k, o in group):
            return "由自動擴縮器管理，請先處理擴縮策略"
        if any(
            nodes._selects(b.spec.selector, p.metadata.labels or {})
            for p in pods
            for b in pdbs
        ):
            return "受 PDB 保護，不可透過縮容繞過"
        for p in pods:
            if (
                any(
                    ref.kind == "StatefulSet"
                    for ref in (p.metadata.owner_references or [])
                )
                and (p.metadata.labels or {}).get("notebook-name")
                and kind != "Notebook"
            ):
                return "Notebook 標籤缺少可信的上層控制器"
            if not nodes._local_data_acknowledgeable(p):
                return "使用 hostPath，請先人工確認本機資料"
            if any(
                getattr(v, "ephemeral", None) is not None
                for v in (p.spec.volumes or [])
            ):
                return "臨時 PVC 可能隨 Pod 移除"
        for k, o in group:
            if k == "StatefulSet":
                policy = o["spec"].get("persistentVolumeClaimRetentionPolicy") or {}
                if policy.get("whenScaled") == "Delete":
                    return "縮容會刪除 PVC"
            if k == "VirtualMachineInstance":
                status = o.get("status") or {}
                migration = status.get("migrationState")
                if (
                    (migration and not migration.get("completed"))
                    or len(status.get("activePods") or {}) > 1
                    or o["spec"].get("terminationGracePeriodSeconds") == 0
                ):
                    return "VM 遷移中或未允許正常關機"
        if kind == "Notebook" and not self.notebook:
            return "未啟用 Notebook 停止權限"
        vms = [o for k, o in group if k == "VirtualMachine"]
        if vms:
            if not self.vm or any(
                (nodes._inventory(n) or {}).get("allow_vm_stop") is not True
                for n in node_names
            ):
                return "VM 停機未授權"
            if (
                len(vms) != 1
                or sum(k == "VirtualMachineInstance" for k, _ in group) > 1
            ):
                return "多台 VM 共用上層，請人工處理"
            spec = vms[0]["spec"]
            if ("running" in spec) == ("runStrategy" in spec):
                return "無法核對 VM 執行策略"
            template = spec.get("template", {}).get("spec", {})
            if template.get("terminationGracePeriodSeconds") == 0:
                return "VM 未允許正常關機"
            volumes = template.get("volumes") or []
            disks = [
                v for v in volumes if "persistentVolumeClaim" in v or "dataVolume" in v
            ]
            if not disks or any(
                not set(v).intersection(
                    {
                        "persistentVolumeClaim",
                        "dataVolume",
                        "cloudInitNoCloud",
                        "cloudInitConfigDrive",
                        "configMap",
                        "secret",
                        "serviceAccount",
                    }
                )
                for v in volumes
            ):
                return "無法確認 VM 磁碟是否持久化"
            if kind == "VirtualMachine" and not (
                isinstance(spec.get("running"), bool)
                or spec.get("runStrategy")
                in {"Always", "RerunOnFailure", "Manual", "Halted"}
            ):
                return "不支援此 VM 執行策略"
        return None

    def _review(self, ns, scope):
        objects, parents, groups, pods, unknown = self._groups(ns)
        hpas = _complete(
            self.api.list_namespaced_custom_object(
                "autoscaling",
                "v2",
                ns,
                "horizontalpodautoscalers",
                _request_timeout=TIMEOUT,
            )
        )
        hpas = {
            (r["kind"], r["name"]) for r in (x["spec"]["scaleTargetRef"] for x in hpas)
        }
        policy = getattr(self.core, "policy_api", None) or nodes._policy_api(self.core)
        budgets = policy.list_namespaced_pod_disruption_budget(
            ns, _request_timeout=TIMEOUT
        )
        if getattr(getattr(budgets, "metadata", None), "_continue", None):
            raise ValueError("PDB 清單不完整")
        for uid, group in groups.items():
            kind, obj = objects[uid]
            active = pods[uid]
            names = {p.spec.node_name for p in active if p.spec.node_name}
            names.update(
                (o.get("status") or {}).get("nodeName")
                for k, o in group
                if k == "VirtualMachineInstance"
            )
            names.discard(None)
            if scope and scope not in names:
                continue
            if not active and not any(
                _enabled(k, o) or k == "VirtualMachineInstance" for k, o in group
            ):
                continue
            block = (
                "無法核對上層控制器，請從原平台處理"
                if parents[uid] is False or uid in unknown
                else self._guard(
                    ns, kind, obj, group, active, names, scope, hpas, budgets.items
                )
            )
            target = f"{kind} {ns}/{_meta(obj)['name']}"
            actions = self._targets(kind, obj, group)
            if kind in SCALE:
                effect = (
                    f"全部縮至 0，恢復時設回 {obj['spec'].get('replicas', 1)} 個副本"
                )
            elif kind in {"Job", "CronJob"}:
                effect = (
                    "暫停排程及現有 Job，恢復時需核對補跑"
                    if kind == "CronJob"
                    else "暫停 Job，恢復時可能重新執行"
                )
            elif kind == "Notebook":
                effect = "停止 Notebook，保留設定及磁碟"
                for k, o in group:
                    if k == "VirtualMachine":
                        effect += "，等待關聯 VM " + _meta(o)["name"] + " 關機"
            elif kind == "VirtualMachine":
                effect = "正常關機，原策略 " + str(
                    obj["spec"].get("runStrategy", obj["spec"].get("running"))
                )
            else:
                effect = "人工處理"
            scratch = sorted({v for p in active for v in nodes._local_volumes(p)})
            if scratch:
                effect += "，將失去暫存資料 " + "、".join(scratch)
            parts = sorted(
                (
                    k,
                    _meta(o)["uid"],
                    _meta(o)["name"],
                    fingerprint(o["spec"]),
                    fingerprint(_meta(o).get("ownerReferences")),
                    _enabled(k, o),
                )
                for k, o in group
            )
            review = fingerprint(
                [
                    scope,
                    target,
                    parts,
                    sorted(names),
                    sorted(p.metadata.uid for p in active),
                    scratch,
                ]
            )
            self._pod_uids[review] = {p.metadata.uid for p in active}
            row = dict(
                target=target,
                namespace=ns,
                nodes=sorted(names),
                pods=len(active),
                effect=effect,
                scratch=bool(scratch),
                blocked=block,
                review=review,
            )
            yield row, actions, group
        for pod in pods[None]:
            if scope and scope != pod.spec.node_name:
                continue
            owner = nodes._owner(pod)
            yield (
                dict(
                    target=f"Pod {ns}/{pod.metadata.name}",
                    namespace=ns,
                    nodes=[pod.spec.node_name or "未排程"],
                    pods=1,
                    effect=owner.kind if owner else "獨立 Pod",
                    review=None,
                    blocked="節點服務原地保留"
                    if nodes._ignored(pod)
                    else "無支援的上層控制器，不直接刪除",
                ),
                [],
                [],
            )

    def catalog(self, scope):
        if scope and scope not in self.allowed:
            raise ValueError("節點未授權")
        return [entry for ns in self.namespaces for entry in self._review(ns, scope)]

    def _authorize(self, targets):
        auth = getattr(
            self.api, "authorization_api", None
        ) or client.AuthorizationV1Api(self.api.api_client)
        for kind, obj in targets:
            group, version, plural = RESOURCES[kind]
            m = _meta(obj)
            attrs = dict(
                verb="patch",
                group=group,
                version=version,
                resource=plural,
                name=m["name"],
                namespace=m["namespace"],
            )
            if kind in SCALE:
                attrs["subresource"] = "scale"
            res = auth.create_self_subject_access_review(
                {
                    "apiVersion": "authorization.k8s.io/v1",
                    "kind": "SelfSubjectAccessReview",
                    "spec": {"resourceAttributes": attrs},
                },
                _request_timeout=TIMEOUT,
            )
            if not res.status or res.status.allowed is not True:
                raise ValueError(f"無權停止 {kind} {m['namespace']}/{m['name']}")

    def _patch(self, kind, obj, reason):
        m = _meta(obj)
        patch = {"metadata": {"uid": m["uid"], "resourceVersion": m["resourceVersion"]}}
        method = self.api.patch_namespaced_custom_object
        if kind in SCALE:
            patch["spec"] = {"replicas": 0}
            method = self.api.patch_namespaced_custom_object_scale
        elif kind in {"Job", "CronJob"}:
            patch["spec"] = {"suspend": True}
        elif kind == "Notebook":
            patch["metadata"]["annotations"] = {
                STOP_ANNOTATION: datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                STOP_REASON_ANNOTATION: reason,
                STOP_BY_ANNOTATION: "true",
            }
        elif kind == "VirtualMachine":
            patch["spec"] = (
                {"running": False}
                if "running" in obj["spec"]
                else {"runStrategy": "Halted"}
            )
        else:
            raise ValueError("不支援此控制器")
        group, version, plural = RESOURCES[kind]
        method(
            group,
            version,
            m["namespace"],
            plural,
            m["name"],
            patch,
            _request_timeout=TIMEOUT,
        )

    def _settled(self, ns, group, root):
        objects, parents, groups, pods, unknown = self._groups(ns)
        if root not in objects or parents[root] is not None or root in unknown:
            raise ValueError("停止期間控制器已更換，請人工核對")
        current = groups[root]
        expected = {
            _meta(o)["uid"]
            for k, o in group
            if k not in {"VirtualMachineInstance", "ReplicaSet"}
        }
        if not expected <= {_meta(o)["uid"] for k, o in current}:
            raise ValueError("子控制器已變更，請人工核對")
        live_vmi = {_meta(o)["uid"] for k, o in group if k == "VirtualMachineInstance"}
        if live_vmi.intersection(objects):
            return False
        if pods[root] or any(
            p.metadata.uid in self.original_pods
            for group_pods in pods.values()
            for p in group_pods
        ):
            return False
        for k, o in current:
            if _meta(o).get("deletionTimestamp"):
                raise ValueError("工作正在刪除，請核對實際狀態")
            if k == "VirtualMachineInstance" or _enabled(k, o):
                return False
            if k in SCALE and (o.get("status") or {}).get("replicas"):
                return False
            if k == "VirtualMachine":
                status = o.get("status") or {}
                if status.get("created") or status.get("ready"):
                    return False
                if (
                    _meta(o)["uid"] == root
                    and o["spec"].get("running") is not False
                    and o["spec"].get("runStrategy") != "Halted"
                ):
                    return False
        return True

    def _check_node(self, name):
        node = self.core.read_node(name, _request_timeout=TIMEOUT)
        if nodes.MAINTENANCE_KEY in (node.metadata.annotations or {}) or any(
            k in (node.metadata.labels or {})
            for k in (
                "node-role.kubernetes.io/master",
                "node-role.kubernetes.io/control-plane",
            )
        ):
            raise ValueError("控制平面或已有維護作業，無法停止")

    def execute(
        self,
        scope,
        selected,
        reason,
        progress,
        *,
        confirm,
        scratch=False,
        timeout=180,
        interval=2,
    ):
        # Validate the entire selection before writing anything. Never trust UI kinds or names.
        entries = {
            row["review"]: (row, actions, group)
            for row, actions, group in self.catalog(scope)
            if not row["blocked"]
        }
        if (
            not selected
            or len(set(selected)) != len(selected)
            or any(key not in entries for key in selected)
        ):
            raise ValueError("工作清單、授權或保護條件已改變，請重新整理")
        if (not scope and len(selected) != 1) or confirm != (
            scope or entries[selected[0]][0]["target"]
        ):
            raise ValueError("確認名稱不符")
        for name in {n for key in selected for n in entries[key][0]["nodes"]}:
            self._check_node(name)
        for key in selected:
            if entries[key][0]["scratch"] and not scratch:
                raise ValueError("尚未確認暫存資料遺失風險")
            self._authorize(entries[key][1])
        for key in selected:
            row = entries[key][0]
            ns = row["namespace"]
            fresh = next(
                (
                    e
                    for e in self._review(ns, scope)
                    if e[0]["review"] == key and not e[0]["blocked"]
                ),
                None,
            )
            if not fresh:
                raise ValueError("工作狀態已改變，請重新整理")
            row, targets, group = fresh
            for name in row["nodes"]:
                self._check_node(name)
            self._authorize(targets)
            root = _meta(targets[0][1])["uid"]
            # Reuse exactly the reviewed pod set, including drift to other controllers.
            self.original_pods = self._pod_uids.pop(key)
            progress(row, False)
            for kind, obj in targets:
                self._patch(kind, obj, reason)
            end = time.monotonic() + timeout
            while not self._settled(ns, group, root):
                if time.monotonic() >= end:
                    raise ValueError(
                        "等待控制器、Pod 或關聯 VM 停止逾時，請核對實際狀態，勿重送"
                    )
                time.sleep(interval)
            progress(row, True)
