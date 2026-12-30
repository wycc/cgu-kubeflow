"""Resolve Kubernetes controller UIDs. Never use a Pod label as authority to stop a CR."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone

from kubernetes import client
from kubernetes.client import ApiException
from kubernetes.utils import parse_quantity

from kubeflow_mcp.workload_ops import STOP_ANNOTATION, STOP_BY_ANNOTATION, STOP_REASON_ANNOTATION

RESOURCES = {
    "ReplicaSet": ("apps", "v1", "replicasets"),
    "Deployment": ("apps", "v1", "deployments"),
    "StatefulSet": ("apps", "v1", "statefulsets"),
    "Job": ("batch", "v1", "jobs"),
    "CronJob": ("batch", "v1", "cronjobs"),
    "Notebook": ("kubeflow.org", "v1", "notebooks"),
    "VirtualMachineInstance": ("kubevirt.io", "v1", "virtualmachineinstances"),
    "VirtualMachine": ("kubevirt.io", "v1", "virtualmachines"),
}
PARENTS = {
    "ReplicaSet": "Deployment",
    "StatefulSet": "Notebook",
    "VirtualMachineInstance": "VirtualMachine",
    "Job": "CronJob",
}
STOP = {"stop_notebook", "stop_vm"}
TIMEOUT = (5, 20)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def requests(pod):
    """Effective requests, including restartable init containers, overhead and devices."""

    def resources(container):
        r = container.resources
        if not r:
            return Counter()
        limits = {k: v for k, v in (r.limits or {}).items() if "/" in k}
        return Counter({k: parse_quantity(v) for k, v in {**limits, **(r.requests or {})}.items()})

    normal = sum((resources(c) for c in pod.spec.containers), Counter())
    init, sidecars = Counter(), Counter()
    for c in pod.spec.init_containers or []:
        need = resources(c)
        init |= sidecars + need
        if getattr(c, "restart_policy", None) == "Always":
            sidecars += need
    total = (normal + sidecars) | init
    for k, v in (getattr(getattr(pod.spec, "resources", None), "requests", None) or {}).items():
        total[k] = parse_quantity(v)
    for k, v in (pod.spec.overhead or {}).items():
        total[k] += parse_quantity(v)
    return total


def capacity_blockers(moving, candidates, resident, placement):
    # Reserve each estimate once. This is a conservative first fit, never a scheduling guarantee.
    free = {
        n.metadata.name: Counter(
            {k: parse_quantity(v) for k, v in (n.status.allocatable or {}).items()}
        )
        for n in candidates
    }
    for p in resident:
        if p.spec.node_name in free and p.status.phase not in ("Succeeded", "Failed"):
            space = free[p.spec.node_name]
            space.subtract(requests(p))
            space["pods"] -= 1
    for p in moving:
        need = requests(p)
        for n in candidates:
            space = free[n.metadata.name]
            if not placement(p, n):
                continue
            if "pods" in (n.status.allocatable or {}) and space["pods"] < 1:
                continue
            if all(space[k] >= v for k, v in need.items()):
                space.subtract(need)
                space["pods"] -= 1
                break
        else:
            yield {
                "target": f"{p.metadata.namespace}/{p.metadata.name}",
                "reason": "insufficient_free_resources",
                "detail": ", ".join(f"{k}={v}" for k, v in need.items()) or "pods",
            }


def _args(kind, ns, name):
    group, version, plural = RESOURCES[kind]
    return group, version, ns, plural, name


class Controllers:
    def __init__(self, api, notebook=False, vm=False):
        self.api = api
        self.notebook = notebook
        self.vm = vm
        self.cache = {}

    def _check_permission(self, ns, root):
        group, version, _, plural, name = _args(root["kind"], ns, root["name"])
        auth = getattr(self.api, "authorization_api", None)
        if auth is None:
            auth = client.AuthorizationV1Api(self.api.api_client)
        review = auth.create_self_subject_access_review(
            {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SelfSubjectAccessReview",
                "spec": {
                    "resourceAttributes": {
                        "group": group,
                        "version": version,
                        "namespace": ns,
                        "resource": plural,
                        "name": name,
                        "verb": "patch",
                    }
                },
            },
            _request_timeout=TIMEOUT,
        )
        if not review.status or review.status.allowed is not True:
            raise ValueError(f"缺少 {ns} 的 {plural} patch 權限，請人工停止")

    def read(self, ns, ref, fresh=False, terminating=False):
        key = _args(ref["kind"], ns, ref["name"])
        if fresh or key not in self.cache:
            obj = self.api.get_namespaced_custom_object(*key, _request_timeout=TIMEOUT)
            meta = obj["metadata"]
            if (
                not ref.get("uid")
                or meta["uid"] != ref["uid"]
                or (meta.get("deletionTimestamp") and not terminating)
                or meta["name"] != ref["name"]
                or meta["namespace"] != ns
            ):
                raise ValueError("控制器已更換或正在刪除，請重新預檢")
            self.cache[key] = obj
        obj = self.cache[key]
        if obj["metadata"]["uid"] != ref["uid"]:
            raise ValueError("控制器 UID 不符")
        return obj

    def _check_notebook_vms(self, ns, ref):
        # A CGU Notebook can own a differently named VM without controller=true.
        # It may have no scheduled launcher. Never infer a stop permission from its label.
        key = ("linked_vms", ns)
        if key not in self.cache:
            try:
                response = self.api.list_namespaced_custom_object(
                    "kubevirt.io", "v1", ns, "virtualmachines", _request_timeout=TIMEOUT
                )
            except ApiException as exc:
                raise ValueError(
                    f"無法核對 Notebook 關聯 VM，請檢查 KubeVirt 與 VM list 權限 (HTTP {exc.status})"
                ) from None
            if (response.get("metadata") or {}).get("continue"):
                raise ValueError("VM 清單不完整，請人工核對 Notebook 關聯")
            self.cache[key] = [v["metadata"] for v in response["items"]]
        for meta in self.cache[key]:
            references = meta.get("ownerReferences") or []
            linked = any(
                r.get("kind") == "Notebook"
                and r.get("apiVersion", "").startswith("kubeflow.org/")
                and r.get("uid") == ref["uid"]
                for r in references
            )
            if linked or (meta.get("labels") or {}).get("notebook-name") == ref["name"]:
                evidence = "關聯" if linked else "標籤疑似關聯"
                raise ValueError(
                    f"Notebook {evidence} VM {meta['name']}，請先由原平台核對並處理 VM，禁止單獨縮容"
                )

    def resolve(self, pod, summary):
        ns = pod.metadata.namespace
        owner = summary["owner"]
        claims = [
            v.persistent_volume_claim.claim_name
            for v in pod.spec.volumes or []
            if v.persistent_volume_claim is not None
        ]
        row = {
            **summary,
            "node": pod.spec.node_name,
            "claims": claims,
            "chain": [],
            "action": "retain" if summary["drain_exempt"] else "evict",
        }
        if owner:
            row["chain"].append(dict(owner))
        if summary["drain_exempt"]:
            return row
        if not owner:
            row["action"] = "manual"
            return row
        kind = owner["kind"]
        direct = next(r for r in pod.metadata.owner_references if r.controller)
        if kind not in PARENTS or direct.api_version != "/".join(RESOURCES[kind][:2]):
            row.update(
                action="manual",
                issue="virtual_machine_running"
                if kind == "VirtualMachineInstance"
                else "unsupported_controller",
            )
            return row
        try:
            obj = self.read(ns, owner)
            parents = [r for r in obj["metadata"].get("ownerReferences", []) if r.get("controller")]
            if parents:
                parent = parents[0]
                expected = PARENTS[kind]
                versions = {"/".join(RESOURCES[expected][:2])}
                # The CGU controller registers v1beta1. The CRD also serves the same UID at v1.
                if expected == "Notebook":
                    versions.add("kubeflow.org/v1beta1")
                if (
                    len(parents) != 1
                    or parent["kind"] != expected
                    or parent["apiVersion"] not in versions
                ):
                    raise ValueError("上層控制器不在支援範圍")
                ref = {k: parent[k] for k in ("name", "kind", "uid")}
                row["chain"].append(ref)
                root = self.read(ns, ref)
                if any(r.get("controller") for r in root["metadata"].get("ownerReferences", [])):
                    raise ValueError("另有上層控制器，請從根資源處理")
                if expected in ("Notebook", "VirtualMachine"):
                    row["spec_hash"] = fingerprint([root["spec"], obj["spec"]])
                    if not summary["user_work"]:
                        raise ValueError("系統命名空間禁止自動停機")
                    if expected == "Notebook":
                        row["action"] = "stop_notebook"
                        self._check_notebook_vms(ns, ref)
                        retention = obj["spec"].get("persistentVolumeClaimRetentionPolicy") or {}
                        if (
                            obj["spec"].get("replicas") != 1
                            or retention.get("whenScaled") == "Delete"
                        ):
                            raise ValueError("副本數異常或縮容會刪除 PVC")
                        if STOP_ANNOTATION in (root["metadata"].get("annotations") or {}):
                            raise ValueError("Notebook 已要求停止，請確認控制器完成縮容")
                        if not self.notebook:
                            raise ValueError("未啟用 Notebook 停止權限，請先在 Kubeflow 停止")
                    else:
                        row["action"] = "stop_vm"
                        vm_meta = root["metadata"]
                        if any(
                            r.get("kind") == "Notebook" for r in vm_meta.get("ownerReferences", [])
                        ) or (vm_meta.get("labels") or {}).get("notebook-name"):
                            raise ValueError(
                                "VM 與 Notebook 有關聯，請由原平台處理，禁止單獨變更 VM 策略"
                            )
                        self._check_vm(root, obj, pod)
                    self._check_permission(ns, ref)
            elif kind == "VirtualMachineInstance":
                raise ValueError("獨立 VMI 沒有 VM 控制器，請人工處理")
            elif kind == "StatefulSet" and (pod.metadata.labels or {}).get("notebook-name"):
                raise ValueError("Notebook 標籤沒有對應的控制器，請核對所有權")
            if kind == "Job" and obj["spec"].get("suspend"):
                raise ValueError("Job 已暫停，請等工作結束")
        except (ValueError, KeyError, ApiException) as exc:
            detail = (
                f"查詢控制器或授權失敗 HTTP {exc.status}"
                if isinstance(exc, ApiException)
                else "控制器資料不完整"
                if isinstance(exc, KeyError)
                else str(exc)
            )
            row.update(action="manual", issue="controller_review_required", detail=detail)
        return row

    def _check_vm(self, vm, vmi, pod):
        spec, status = vm["spec"], vmi.get("status") or {}
        if not self.vm:
            raise ValueError("VM 自動停機未授權，請從 KubeVirt 安全關機")
        if len(status.get("activePods") or {}) > 1:
            raise ValueError("VM 有多個 launcher，請先確認遷移狀態")
        if (
            spec.get("runStrategy") != "Always"
            or "running" in spec
            or vm["metadata"]["name"] != vmi["metadata"]["name"]
            or status.get("phase") != "Running"
            or status.get("nodeName") != pod.spec.node_name
            or (status.get("migrationState") and not status["migrationState"].get("completed"))
            or vmi["spec"].get("terminationGracePeriodSeconds") == 0
        ):
            raise ValueError("只支援穩定執行且有關機寬限期的 Always VM，請先確認遷移與關機策略")
        claims = {
            v.persistent_volume_claim.claim_name
            for v in pod.spec.volumes or []
            if v.persistent_volume_claim is not None
        }
        for source in (spec["template"]["spec"], vmi["spec"]):
            volumes = source.get("volumes") or []
            if not volumes or any(
                not ("persistentVolumeClaim" in v or "dataVolume" in v) for v in volumes
            ):
                raise ValueError("無法確認所有 VM 磁碟均為 PVC 或 DataVolume，請先備份並人工關機")

            for volume in volumes:
                claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
                disk = claim or (volume.get("dataVolume") or {}).get("name")
                if disk not in claims:
                    raise ValueError("磁碟與 launcher 掛載的 PVC 不符，需人工核對")

    def stop(self, row):
        ns = row["namespace"]
        child, root = row["chain"]
        # resolve() just fetched and authorized this exact version. Reuse it so an
        # intervening update to the parent gets a resourceVersion conflict.
        controller = self.read(ns, child)
        obj = self.read(ns, root)
        if fingerprint([obj["spec"], controller["spec"]]) != row["spec_hash"]:
            raise ValueError("工作設定已變更，請重新確認")
        patch = {
            "metadata": {"resourceVersion": obj["metadata"]["resourceVersion"], "uid": root["uid"]}
        }
        if row["action"] == "stop_notebook" and self.notebook:
            patch["metadata"]["annotations"] = {
                STOP_ANNOTATION: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                STOP_REASON_ANNOTATION: "Node maintenance",
                STOP_BY_ANNOTATION: "true",
            }
        elif row["action"] == "stop_vm" and self.vm:
            patch["spec"] = {"runStrategy": "Halted"}
        else:
            raise ValueError("未授權停止工作")
        self.api.patch_namespaced_custom_object(
            *_args(root["kind"], ns, root["name"]), patch, _request_timeout=TIMEOUT
        )

    def stopped(self, row, pods):
        ns = row["namespace"]
        child, root = row["chain"]
        obj = self.read(ns, root, fresh=True)
        if row["action"] == "stop_notebook":
            self.cache.pop(("linked_vms", ns), None)
            self._check_notebook_vms(ns, root)
            sts = self.read(ns, child, fresh=True)
            if (
                STOP_ANNOTATION not in (obj["metadata"].get("annotations") or {})
                or sts["spec"].get("replicas") != 0
                or (sts.get("status") or {}).get("replicas", 0) != 0
            ):
                return False
        else:
            if obj["spec"].get("runStrategy") != "Halted":
                return False
            try:
                self.read(ns, child, fresh=True, terminating=True)
                return False
            except ApiException as exc:
                if exc.status != 404:
                    raise
        return not any(
            p.metadata.uid == row["uid"]
            or any(
                r.controller and r.uid == child["uid"] for r in p.metadata.owner_references or []
            )
            for p in pods
        )
