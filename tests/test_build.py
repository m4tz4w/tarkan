import json
import tempfile
import unittest
from pathlib import Path

from tarkan.build import agent_dockerfile, build, golden_status, pushed_digest
from tarkan.config import ConfigError
from tarkan.commands.init.main import init

DIGEST = "sha256:" + "ab" * 32


class BuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        init(self.home)
        (self.home / "agents/coder").mkdir()
        (self.home / "agents/coder/agent.yaml").write_text("space: private")

    def test_digest_from_push_output(self):
        out = f"The push refers to repository [localhost:5001/coder]\nlatest: digest: {DIGEST} size: 856\n"
        self.assertEqual(pushed_digest(out), DIGEST)
        with self.assertRaisesRegex(ConfigError, "no digest"):
            pushed_digest("denied")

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
            build(self.home, "coder")

    def test_agent_dockerfile_keeps_the_project_user(self):
        text = agent_dockerfile("coder", "reg/coder-project:latest", "reg/tarkan-runtime:latest", "app", False)
        self.assertEqual(text.splitlines(), [
            "FROM reg/coder-project:latest",
            "USER root",
            "COPY --from=reg/tarkan-runtime:latest /opt/tarkan /opt/tarkan",
            "ENV PATH=/opt/tarkan/bin:$PATH",
            "ENV TARKAN_AGENT=coder",
            "USER app",
            'ENTRYPOINT ["python3", "-u", "/opt/tarkan/server.py"]',
        ])

    def test_agent_files_are_copied_into_the_runtime(self):
        text = agent_dockerfile("coder", "p", "r", "a", False, ["PROMPT.md", "setup.sh"])
        self.assertIn("COPY --chmod=0755 PROMPT.md /opt/tarkan/PROMPT.md", text)
        self.assertIn("COPY --chmod=0755 setup.sh /opt/tarkan/setup.sh", text)
        self.assertNotIn("setup.sh", agent_dockerfile("coder", "p", "r", "a", False))

    def test_warmup_runs_before_the_server(self):
        text = agent_dockerfile("coder", "p", "r", "a", False, ["warmup.sh"])
        self.assertIn("COPY --chmod=0755 warmup.sh /opt/tarkan/warmup.sh", text)
        self.assertEqual(text.splitlines()[-1],
                         'ENTRYPOINT ["sh", "-c", "bash /opt/tarkan/warmup.sh'
                         ' && exec python3 -u /opt/tarkan/server.py"]')

    def test_github_brings_git_and_root_is_the_default_user(self):
        text = agent_dockerfile("coder", "p", "r", "", True)
        self.assertIn("command -v git", text)
        self.assertIn("USER root\nENTRYPOINT", text)

    def test_runtime_files_ship_with_the_package(self):
        from importlib.resources import files
        runtime = files("tarkan").joinpath("runtime")
        self.assertTrue(runtime.joinpath("Dockerfile").is_file())
        self.assertTrue(runtime.joinpath("server.py").is_file())


if __name__ == "__main__":
    unittest.main()
