import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tarkan.commands.build.image import push
from tarkan.commands.build.main import build
from tarkan.commands.build.template import golden_status
from tarkan.commands.init.main import init
from tarkan.config import ConfigError

DIGEST = "sha256:" + "ab" * 32


class BuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        init(self.home)
        patcher = mock.patch("tarkan.constants.HOME", self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.home / "agents/coder").mkdir()
        (self.home / "agents/coder/agent.yaml").write_text("space: private")

    @mock.patch("tarkan.commands.build.image.run")
    def test_push_returns_the_digest(self, run):
        run.return_value = (f"The push refers to repository [localhost:5001/coder]\n"
                            f"latest: digest: {DIGEST} size: 856\n")
        self.assertEqual(push("localhost:5001/coder:latest"), DIGEST)
        run.return_value = "denied"
        with self.assertRaisesRegex(ConfigError, "no digest"):
            push("localhost:5001/coder:latest")

    def test_golden_status(self):
        listed = json.dumps({"actorTemplates": [
            {"metadata": {"name": "old"}, "status": {"goldenSnapshotStatus": {"goldenTag": {"name": "t1"}}}},
            {"metadata": {"name": "new"}, "status": {}},
            {"metadata": {"name": "bad"}, "status": {"goldenSnapshotStatus": {"errorMessage": "boom"}}},
        ]})
        self.assertEqual(golden_status(listed, "old"), ("t1", ""))
        self.assertEqual(golden_status(listed, "new"), ("", ""))
        self.assertEqual(golden_status(listed, "bad"), ("", "boom"))
        with self.assertRaisesRegex(ConfigError, "not listed"):
            golden_status(listed, "gone")

    def test_every_agent_needs_a_dockerfile(self):
        with self.assertRaisesRegex(ConfigError, "Dockerfile is missing"):
            build("coder")

    @mock.patch("tarkan.commands.build.main.wait_for_golden")
    @mock.patch("tarkan.commands.build.template.kubectl_ate")
    @mock.patch("tarkan.commands.build.image.run")
    def test_agent_files_go_into_the_image(self, run, kubectl_ate, wait):
        built = []

        def docker(argv, capture=False):
            context = Path(argv[-1])
            if (context / "files").is_dir():
                built.append(sorted(f.name for f in (context / "files").iterdir()))
                built.append((context / "Dockerfile").read_text())
            return f"digest: {DIGEST}" if argv[1] == "push" else ""

        def create(home, *args):
            created.append(yaml.safe_load(Path(args[-1]).read_text()))

        created = []
        run.side_effect = docker
        kubectl_ate.side_effect = create
        for file in ("Dockerfile", "PROMPT.md", "warmup.sh", "notes.txt"):
            (self.home / "agents/coder" / file).write_text("")
        template = build("coder")
        self.assertEqual(built[0], ["PROMPT.md", "server.py", "warmup.sh"])
        self.assertIn("FROM localhost:5001/coder-project:latest\n", built[1])
        self.assertIn("ENV TARKAN_AGENT=coder\n", built[1])
        self.assertEqual(created[0]["metadata"], {"atespace": "private", "name": template})
        self.assertEqual(created[0]["containers"][-1]["image"], f"localhost:5001/coder@{DIGEST}")


if __name__ == "__main__":
    unittest.main()
