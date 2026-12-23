import tempfile
import unittest
from pathlib import Path

from tarkan.commands.init.main import init


class InitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"

    def test_creates_layout(self):
        init(self.home)
        for name in ("agents", "blocks/access", "blocks/services", "var"):
            self.assertTrue((self.home / name).is_dir(), name)
        self.assertIn("registry:", (self.home / "config.yaml").read_text())
        self.assertEqual((self.home / ".gitignore").read_text(), "var/\n")

    def test_second_run_keeps_user_changes(self):
        init(self.home)
        config = self.home / "config.yaml"
        config.write_text("registry: mine\n")
        self.assertEqual(init(self.home), [])
        self.assertEqual(config.read_text(), "registry: mine\n")

    def test_fills_in_a_home_made_by_the_installer(self):
        # install.sh creates var/ before tarkan init runs.
        kubeconfig = self.home / "var" / "kubeconfig"
        kubeconfig.parent.mkdir(parents=True)
        kubeconfig.write_text("keep")
        init(self.home)
        self.assertTrue((self.home / "config.yaml").is_file())
        self.assertEqual(kubeconfig.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
