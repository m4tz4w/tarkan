import base64
import unittest

from tarkan.config import ConfigError
from tarkan.commands.secret.secrets import parse_target, secret_data, secret_manifest


class SecretsTest(unittest.TestCase):
    def test_target(self):
        self.assertEqual(parse_target("private/claude"), ("private", "claude"))
        for bad in ("claude", "private/", "Private/claude", "a/b/c"):
            with self.subTest(bad), self.assertRaises(ConfigError):
                parse_target(bad)

    def test_plain_token(self):
        self.assertEqual(secret_data("claude", "token", " abc\n"), {"token": "abc"})

    def test_github_gets_basic_for_git(self):
        data = secret_data("github", "token", "ghx")
        self.assertEqual(data["token"], "ghx")
        self.assertEqual(base64.b64decode(data["basic"]).decode(), "x-access-token:ghx")

    def test_jira_basic_pairs_email_and_token(self):
        data = secret_data("jira", "token", "tok", "me@firm.com")
        self.assertEqual(data, {"basic": base64.b64encode(b"me@firm.com:tok").decode()})
        with self.assertRaisesRegex(ConfigError, "email"):
            secret_data("jira", "token", "tok", "")

    def test_empty_value_is_refused(self):
        with self.assertRaisesRegex(ConfigError, "empty"):
            secret_data("claude", "token", "  \n")

    def test_manifest(self):
        secret = secret_manifest("private", "claude", {"token": "abc"})
        self.assertEqual(secret["metadata"], {"name": "claude", "namespace": "private-secrets"})
        self.assertEqual(secret["data"], {"token": base64.b64encode(b"abc").decode()})


if __name__ == "__main__":
    unittest.main()
