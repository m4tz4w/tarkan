import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tarkan.cli import main
from tarkan.config import ConfigError, load_agent
from tarkan.commands.render.actor_template import merge, render_template
from tarkan.commands.render.egress import render_egress

BUNDLE = "/run/ate/egress-trust-bundle/trust-bundle.pem"


class RenderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def write(self, path, text):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def agent(self, text):
        self.write("agents/coder/agent.yaml", text)
        return load_agent(self.home, "coder")

    def template(self, text):
        return render_template(self.agent(text), "coder-1", "reg/coder@sha256:abc")

    def app_env(self, text):
        app = self.template(text)["containers"][-1]
        return {e["name"]: e["value"] for e in app["env"]}

    def assert_error(self, text, *parts):
        with self.assertRaises(ConfigError) as caught:
            agent = self.agent(text)
            render_template(agent, "coder-1", "image")
            render_egress(agent)
        for part in parts:
            self.assertIn(part, str(caught.exception))

    def test_json_is_what_the_dispatcher_reads(self):
        agent = self.agent("space: work\naccess: [claude]\n")
        output = io.StringIO()
        with mock.patch("tarkan.constants.HOME", self.home):
            with contextlib.redirect_stdout(output):
                self.assertFalse(main(["render", "coder", "--json"]))
        self.assertEqual(json.loads(output.getvalue()),
                         {"space": "work", "egress": render_egress(agent)})

    def test_full_coder(self):
        # The hand-written template this replaces, which ran on a real cluster.
        text = """
space: work
access: [claude, github]
services:
- postgres: {db: shop, user: shop, password: shop, max_locks: 10000}
- redis
resources: {cpu: 2, memory: 6Gi}
warmup_timeout: 900
env: {DB_PORT: 5432, DB_SSL: false}
"""
        template = self.template(text)
        postgres, redis, app = template["containers"]
        self.assertEqual(postgres["securityContext"], {"runAsUser": 70, "runAsGroup": 70})
        self.assertEqual(postgres["env"], [
            {"name": "POSTGRES_USER", "value": "shop"},
            {"name": "POSTGRES_PASSWORD", "value": "shop"},
            {"name": "POSTGRES_DB", "value": "shop"},
        ])
        self.assertEqual(postgres["args"], [
            "postgres", "-c", "listen_addresses=127.0.0.1", "-c", "fsync=off",
            "-c", "synchronous_commit=off", "-c", "full_page_writes=off",
            "-c", "max_locks_per_transaction=10000", "-c", "max_connections=30"])
        self.assertEqual(redis["command"], [
            "redis-server", "--bind", "127.0.0.1", "--save", "", "--appendonly", "no"])
        self.assertNotIn("env", redis)
        self.assertEqual(app["image"], "reg/coder@sha256:abc")
        self.assertEqual({e["name"]: e["value"] for e in app["env"]}, {
            "NODE_EXTRA_CA_CERTS": BUNDLE, "SSL_CERT_FILE": BUNDLE,
            "REQUESTS_CA_BUNDLE": BUNDLE, "GIT_SSL_CAINFO": BUNDLE,
            "ANTHROPIC_API_KEY": "sk-ant-api03-placeholder",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "GH_TOKEN": "placeholder", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic placeholder",
            "DB_PORT": "5432", "DB_SSL": "false",
        })
        self.assertEqual(app["wakeupProbe"],
                         {"httpGet": {"path": "/healthz", "port": 8080}, "timeoutSeconds": 900})
        self.assertEqual(template["metadata"], {"atespace": "work", "name": "coder-1"})
        self.assertEqual(template["resources"],
                         {"limits": {"cpuMillicores": 2000, "memoryBytes": 6442450944}})

        def rule(host, secret, **header):
            uri = f"ate-secret://k8s.io/default/work-secrets/{secret}"
            return {"https": {"hostnames": [host], "effects": {"replaceHeaders": [
                {**header, "credentialUri": uri}]}}}
        self.assertEqual(render_egress(self.agent(text)), {"rules": [
            rule("api.anthropic.com", "claude/token", header="x-api-key"),
            rule("github.com", "github/basic", header="Authorization", prefix="Basic "),
            rule("api.github.com", "github/token", header="Authorization", prefix="Bearer "),
        ]})

    def test_jira_block(self):
        text = "{space: work, access: [{jira: {site: example.atlassian.net, cloud_id: abc-123}}]}"
        env = self.app_env(text)
        self.assertEqual(env["JIRA_URL"], "https://example.atlassian.net")
        self.assertEqual(env["JIRA_CLOUD_ID"], "abc-123")
        self.assertEqual(env["JIRA_API_TOKEN"], "placeholder")
        [rule] = render_egress(self.agent(text))["rules"]
        self.assertEqual(rule["https"]["hostnames"], ["example.atlassian.net", "api.atlassian.com"])
        self.assertEqual(rule["https"]["effects"]["replaceHeaders"][0]["credentialUri"],
                         "ate-secret://k8s.io/default/work-secrets/jira/basic")

    def test_minimal_agent_has_no_network(self):
        agent = self.agent("space: home")
        self.assertEqual(render_egress(agent), {"rules": []})
        self.assertEqual(len(render_template(agent, "n", "i")["containers"]), 1)

    def test_own_block_wins_over_builtin(self):
        self.write("blocks/access/claude.yaml", "env: {MINE: 1}")
        env = self.app_env("{space: home, access: [claude]}")
        self.assertEqual(env["MINE"], "1")
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_egress_without_secret_is_passed_through(self):
        self.write("blocks/access/web.yaml", "egress: [{hosts: ['*']}]")
        self.assertEqual(render_egress(self.agent("{space: home, access: [web]}")), {"rules": [
            {"tlsPassthrough": {"hostnames": ["*"], "ports": {"numbers": [443]}}}]})

    def test_conflicting_blocks_need_a_decision(self):
        self.write("blocks/access/a.yaml", "env: {MODE: one}")
        self.write("blocks/access/b.yaml", "env: {MODE: two}")
        self.assert_error("{space: home, access: [a, b]}", "'a' and 'b'", "MODE")
        env = self.app_env("{space: home, access: [a, b], env: {MODE: three}}")
        self.assertEqual(env["MODE"], "three")

    def test_same_host_in_two_blocks(self):
        self.write("blocks/access/a.yaml", "egress: [{hosts: [x.com]}]")
        self.write("blocks/access/b.yaml", "egress: [{hosts: [x.com]}]")
        self.assert_error("{space: home, access: [a, b]}", "'a' and 'b'", "x.com")

    def test_raw_template_adds_without_dropping(self):
        template = self.template("""
space: home
template:
  volumes: [{name: cache, durableDir: {}}]
  containers:
  - name: app
    volumeMounts: [{name: cache, mountPath: /cache}]
""")
        self.assertEqual([v["name"] for v in template["volumes"]], ["system-info", "cache"])
        [app] = template["containers"]
        self.assertEqual(len(app["volumeMounts"]), 2)
        self.assertEqual(app["image"], "reg/coder@sha256:abc")

    def test_merge_keeps_one_volume_at_two_paths(self):
        mounts = [{"name": "c", "mountPath": "/a"}, {"name": "c", "mountPath": "/b"}]
        self.assertEqual(merge([], mounts), mounts)

    def test_mistakes_are_explained(self):
        for text, *parts in (
            ("access: [claude]", "'space' is required"),
            ("{space: home, acess: []}", "unknown acess", "access"),
            ("{space: home, services: [postgress]}", "postgress", "postgres, redis"),
            ("{space: home, services: [{postgres: {dbname: x}}]}", "unknown dbname", "db"),
            ("{space: home, services: [redis, redis]}", "unique: redis, redis, app"),
            ("{space: home, access: [../../x]}", "lowercase"),
            ("{space: home, access: claude}", "must be a list"),
            ("{space: home, access: [jira]}", "'jira' needs a value for site"),
            ("{space: home, resources: {memory: 6G}}", "6Gi"),
            ("{space: home, resources: {cpu: two}}", "cpu"),
            ("{space: home, env: {A: }}", "env A"),
            ("{space: home, template: {metadata: {name: x}}}", "set by tarkan"),
            ("{space: home", "not valid YAML"),
        ):
            with self.subTest(text):
                self.assert_error(text, *parts)

    def test_build_contexts(self):
        (self.home / "src").mkdir()
        agent = self.agent("{space: home, build: {contexts: {code: ../../src}}}")
        self.assertEqual(agent.contexts, {"code": (self.home / "src").resolve()})
        self.assert_error("{space: home, build: {contexts: {code: /no/such/dir}}}", "not a directory")
        self.assert_error("{space: home, build: {context: x}}", "unknown context", "contexts")

    def test_missing_agent(self):
        with self.assertRaisesRegex(ConfigError, "no agent 'nope'"):
            load_agent(self.home, "nope")


if __name__ == "__main__":
    unittest.main()
