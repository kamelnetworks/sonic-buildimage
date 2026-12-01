"""Render builder manifests with defaults and overrides, without a cluster."""
import os
from pathlib import Path
import subprocess
import unittest

import yaml


KUBERNETES_DIR = Path(__file__).resolve().parents[1]
RENDER = KUBERNETES_DIR / "render.sh"
MANIFESTS = ("builder.yaml", "ephemeral-builder.yaml", "preflight.yaml")
PLATFORM_SELECTOR = {
    "kubernetes.io/os": "linux",
    "kubernetes.io/arch": "amd64",
}


def render(manifest, **overrides):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("SONIC_BUILD_")}
    env.update({key: str(value) for key, value in overrides.items()})
    result = subprocess.run(
        ["bash", str(RENDER), str(KUBERNETES_DIR / manifest)],
        env=env, check=True, capture_output=True, text=True,
    )
    return [document for document in yaml.safe_load_all(result.stdout)
            if document is not None]


def pod_document(documents):
    return next(document for document in documents if document["kind"] == "Pod")


class RenderTest(unittest.TestCase):
    def test_defaults_keep_platform_selectors_and_omit_optional_fields(self):
        for manifest in MANIFESTS:
            with self.subTest(manifest=manifest):
                documents = render(manifest)
                pod = pod_document(documents)
                self.assertEqual(pod["spec"]["nodeSelector"], PLATFORM_SELECTOR)
                self.assertIsInstance(pod["metadata"]["namespace"], str)
                self.assertEqual(pod["metadata"]["namespace"], "sonic-build")

                if manifest != "builder.yaml":
                    continue
                namespace = next(document for document in documents
                                 if document["kind"] == "Namespace")
                pvc = next(document for document in documents
                           if document["kind"] == "PersistentVolumeClaim")
                self.assertIsInstance(namespace["metadata"]["name"], str)
                self.assertEqual(namespace["metadata"]["name"], "sonic-build")
                self.assertIsInstance(pvc["metadata"]["name"], str)
                self.assertEqual(pvc["metadata"]["name"], "sonic-work")
                self.assertIsInstance(pvc["metadata"]["namespace"], str)
                self.assertNotIn("storageClassName", pvc["spec"])
                claim = pod["spec"]["volumes"][0]["persistentVolumeClaim"]
                self.assertIsInstance(claim["claimName"], str)
                self.assertEqual(claim["claimName"], "sonic-work")
                storage = pvc["spec"]["resources"]["requests"]["storage"]
                self.assertIsInstance(storage, str)
                self.assertGreaterEqual(int(storage.removesuffix("Gi")), 300)

    def test_all_overrides_render_names_and_hostname_as_strings(self):
        overrides = {
            "SONIC_BUILD_NAMESPACE": "123",
            "SONIC_BUILD_PVC": "456",
            "SONIC_BUILD_STORAGE_CLASS": "789",
            "SONIC_BUILD_NODE": "123",
            "SONIC_BUILD_WORKSPACE_GIB": "400",
        }
        for manifest in MANIFESTS:
            with self.subTest(manifest=manifest):
                documents = render(manifest, **overrides)
                pod = pod_document(documents)
                selector = pod["spec"]["nodeSelector"]
                self.assertEqual(selector["kubernetes.io/os"], "linux")
                self.assertEqual(selector["kubernetes.io/arch"], "amd64")
                self.assertIsInstance(selector["kubernetes.io/hostname"], str)
                self.assertEqual(selector["kubernetes.io/hostname"], "123")
                self.assertIsInstance(pod["metadata"]["namespace"], str)
                self.assertEqual(pod["metadata"]["namespace"], "123")

                if manifest != "builder.yaml":
                    continue
                namespace = next(document for document in documents
                                 if document["kind"] == "Namespace")
                pvc = next(document for document in documents
                           if document["kind"] == "PersistentVolumeClaim")
                self.assertIsInstance(namespace["metadata"]["name"], str)
                self.assertEqual(namespace["metadata"]["name"], "123")
                self.assertIsInstance(pvc["metadata"]["name"], str)
                self.assertEqual(pvc["metadata"]["name"], "456")
                self.assertIsInstance(pvc["metadata"]["namespace"], str)
                self.assertEqual(pvc["metadata"]["namespace"], "123")
                self.assertIsInstance(pvc["spec"]["storageClassName"], str)
                self.assertEqual(pvc["spec"]["storageClassName"], "789")
                claim = pod["spec"]["volumes"][0]["persistentVolumeClaim"]
                self.assertIsInstance(claim["claimName"], str)
                self.assertEqual(claim["claimName"], "456")
                self.assertEqual(
                    pvc["spec"]["resources"]["requests"]["storage"], "400Gi")


if __name__ == "__main__":
    unittest.main()
