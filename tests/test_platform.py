import tempfile
import unittest
from pathlib import Path

from tarkan.config import ConfigError
from tarkan.init import init
from tarkan.platform import load_workers, render_platform, worker_image


class PlatformTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        init(self.home)

    def test_pool_from_starter_config(self):
        (self.home / "var/worker-images.txt").write_text(
            "# abc\nateworker-gvisor: reg/g@sha256:1\nateworker-microvm: reg/m@sha256:2\n")
        namespace, pool = render_platform(load_workers(self.home), worker_image(self.home))
        self.assertEqual(namespace["metadata"]["name"], "tarkan")
        self.assertEqual(pool["metadata"]["labels"], {"workload": "tarkan"})
        self.assertEqual(pool["spec"]["replicas"], 3)
        self.assertEqual(pool["spec"]["workerImage"], "reg/m@sha256:2")
        self.assertEqual(pool["spec"]["template"]["resources"], {
            "limits": {"cpu": "3", "memory": "6656Mi"},
            "requests": {"cpu": "250m", "memory": "6656Mi"},
        })

    def test_worker_image_needs_install(self):
        with self.assertRaisesRegex(ConfigError, "run install.sh"):
            worker_image(self.home)

    def test_bad_settings(self):
        for text, part in (
            ("workers: {replicas: 0}", "replicas"),
            ("workers: {memory: 6G}", "6Gi"),
            ("workers: {cpu: lots}", "cpu"),
            ("worker: {}", "unknown worker"),
        ):
            with self.subTest(text):
                (self.home / "config.yaml").write_text(text)
                with self.assertRaisesRegex(ConfigError, part):
                    load_workers(self.home)


if __name__ == "__main__":
    unittest.main()
