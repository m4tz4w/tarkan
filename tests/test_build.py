import json
import tempfile
import unittest
from pathlib import Path

from tarkan.build import agent_dockerfile, build, golden_status, newest_ready, pushed_digest
from tarkan.config import ConfigError
from tarkan.init import init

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

    def test_github_brings_git_and_root_is_the_default_user(self):
        text = agent_dockerfile("coder", "p", "r", "", True)
        self.assertIn("command -v git", text)
        self.assertIn("USER root\nENTRYPOINT", text)

    def test_run_takes_the_newest_ready_template(self):
        def t(name, tag="g"):
            status = {"goldenSnapshotStatus": {"goldenTag": {"name": tag}}} if tag else {}
            return {"metadata": {"name": name}, "status": status}
        listed = json.dumps({"actorTemplates": [
            t("coder-20261221-142441"), t("coder-20261221-151204"),
            t("coder-20261221-160000", tag=""),      # golden still building
            t("coder-extra-20261222-000000"),        # another agent
            t("coder-20261220-1241"),                # older, minutes only
        ]})
        self.assertEqual(newest_ready(listed, "coder"), "coder-20261221-151204")
        with self.assertRaisesRegex(ConfigError, "tarkan build coder"):
            newest_ready(json.dumps({"actorTemplates": []}), "coder")

    def test_runtime_files_ship_with_the_package(self):
        from importlib.resources import files
        runtime = files("tarkan").joinpath("runtime")
        self.assertTrue(runtime.joinpath("Dockerfile").is_file())
        self.assertTrue(runtime.joinpath("server.py").is_file())


if __name__ == "__main__":
    unittest.main()
