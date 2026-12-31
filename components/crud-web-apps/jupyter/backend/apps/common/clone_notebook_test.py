import unittest
from unittest import mock

from apps.common import clone_notebook
from kubernetes import client
from werkzeug.exceptions import BadRequest


def make_pv(**source):
    return client.V1PersistentVolume(
        api_version="v1",
        kind="PersistentVolume",
        metadata=client.V1ObjectMeta(name="pvc-1"),
        spec=client.V1PersistentVolumeSpec(
            access_modes=["ReadWriteOnce"],
            capacity={"storage": "50Gi"},
            storage_class_name="any",
            volume_mode="Filesystem",
            **source
        ),
    )


def make_pvc(volume_name="pvc-1"):
    return client.V1PersistentVolumeClaim(
        api_version="v1",
        kind="PersistentVolumeClaim",
        metadata=client.V1ObjectMeta(name="src", namespace="a"),
        spec=client.V1PersistentVolumeClaimSpec(
            access_modes=["ReadWriteOnce"],
            storage_class_name="any",
            volume_mode="Filesystem",
            volume_name=volume_name,
            resources=client.V1ResourceRequirements(
                requests={"storage": "50Gi"}),
        ),
    )


ISCSI = client.V1CSIPersistentVolumeSource(
    driver="csi.trident.qnap.io", volume_handle="pvc-1")
NFS = client.V1NFSVolumeSource(server="10.0.0.1", path="/export/a")


class TestClonePvc(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(clone_notebook, "core_api")
        self.api = patcher.start()
        self.addCleanup(patcher.stop)

    def clone(self, pv, pvc=None):
        self.api.read_namespaced_persistent_volume_claim.return_value = (
            pvc or make_pvc())

        def read_pv(name):
            if name == "pvc-1":
                return pv
            raise client.rest.ApiException(status=404)

        self.api.read_persistent_volume.side_effect = read_pv
        clone_notebook.CloneNotebook().clone_pvc(
            "a", "src", "b", "new-source-volume", clone=True)

    def assert_cluster_untouched(self):
        for name in ("create_persistent_volume",
                     "delete_persistent_volume",
                     "create_namespaced_persistent_volume_claim",
                     "delete_namespaced_persistent_volume_claim"):
            getattr(self.api, name).assert_not_called()

    def test_non_nfs_source_is_rejected_before_any_change(self):
        with self.assertRaises(BadRequest) as ctx:
            self.clone(make_pv(csi=ISCSI))
        self.assertIn("a/src", ctx.exception.description)
        self.assert_cluster_untouched()

    def test_unbound_source_is_rejected_before_any_change(self):
        with self.assertRaises(BadRequest):
            self.clone(make_pv(nfs=NFS), make_pvc(volume_name=None))
        self.assert_cluster_untouched()

    def test_nfs_source_keeps_its_own_server_and_path(self):
        self.clone(make_pv(nfs=NFS))
        body = self.api.create_persistent_volume.call_args[1]["body"]
        self.assertEqual(body["spec"]["nfs"]["server"], "10.0.0.1")
        self.assertEqual(body["spec"]["nfs"]["path"], "/export/a")
        self.assertEqual(
            body["spec"]["persistentVolumeReclaimPolicy"], "Retain")
        pvc = self.api.create_namespaced_persistent_volume_claim
        self.assertEqual(
            pvc.call_args[1]["body"]["spec"]["volumeName"],
            "pvc-1-b-new-source-volume")


if __name__ == "__main__":
    unittest.main()
