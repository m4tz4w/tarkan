import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tarkan.commands.apply.cluster import render_cluster
from tarkan.commands.apply.config import load_spaces, load_workers, worker_image
from tarkan.commands.apply.main import create_atespace
from tarkan.commands.init.main import init
from tarkan.config import ConfigError


class ApplyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        init(self.home)

    def test_pool_from_starter_config(self):
        (self.home / "var/worker-images.txt").write_text(
            "# abc\nateworker-gvisor: reg/g@sha256:1\nateworker-microvm: reg/m@sha256:2\n")
        namespace, pool, policy = render_cluster(
            load_workers(self.home), worker_image(self.home), [])
        self.assertEqual(namespace["metadata"]["name"], "tarkan")
        self.assertEqual(pool["metadata"]["labels"], {"workload": "tarkan"})
        self.assertEqual(pool["spec"]["replicas"], 3)
        self.assertEqual(pool["spec"]["workerImage"], "reg/m@sha256:2")
        self.assertEqual(pool["spec"]["template"]["resources"], {
            "limits": {"cpu": "3", "memory": "6656Mi"},
            "requests": {"cpu": "250m", "memory": "6656Mi"},
        })

    def test_spaces_come_from_agents(self):
        for agent, space in (("a", "work"), ("b", "private"), ("c", "work")):
            (self.home / "agents" / agent).mkdir()
            (self.home / "agents" / agent / "agent.yaml").write_text(f"space: {space}")
        (self.home / "agents" / "notes").mkdir()  # no agent.yaml: not an agent
        spaces = load_spaces(self.home)
        self.assertEqual(spaces, ["private", "work"])

        manifests = render_cluster(load_workers(self.home), "img", spaces)
        names = [(m["kind"], m["metadata"]["name"]) for m in manifests]
        self.assertIn(("Namespace", "private-secrets"), names)
        self.assertIn(("Namespace", "work-secrets"), names)
        policy = manifests[-1]
        self.assertEqual(policy["metadata"]["namespace"], "ate-system")
        self.assertEqual(policy["data"]["namespace-policy.yaml"], (
            "policies:\n"
            "- atespace: private\n  allowedNamespaces:\n  - private-secrets\n"
            "- atespace: work\n  allowedNamespaces:\n  - work-secrets\n"))

    @mock.patch("tarkan.kubectl.subprocess.run")
    def test_atespace_call_puts_no_flag_before_the_plugin(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", "Atespace x already exists")
        create_atespace(self.home, "private")
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["kubectl", "ate", "create", "atespace", "private"])
        self.assertEqual(run.call_args.kwargs["env"]["KUBECONFIG"],
                         str(self.home / "var" / "kubeconfig"))

    @mock.patch("tarkan.kubectl.subprocess.run")
    def test_atespace_that_cannot_be_created(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "", "no --token-file\nno connection")
        with self.assertRaisesRegex(ConfigError, "create atespace failed:\nno connection"):
            create_atespace(self.home, "private")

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
