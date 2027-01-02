"""Exercise Zitadel Secret delivery without real credentials or a cluster."""

import base64
import json
import os
import subprocess
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import refresh_zitadel as sync


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.meta = {"namespace": "demo", "name": "client"}
        self.fields = {"client-id": "id", "client-secret": "password"}
        self.values = {"client-id": "abc", "client-secret": "new"}
        self.secret = {key: base64.b64encode(self.values[prop].encode()).decode()
                       for prop, key in self.fields.items()}
        vault = patch.object(sync.subprocess, "check_output", return_value=json.dumps(
            {"data": {"data": self.values}}))
        self.vault = vault.start()
        self.addCleanup(vault.stop)
        kubectl = patch.object(sync, "kubectl")
        self.kube = kubectl.start()
        self.addCleanup(kubectl.stop)

    def refresh(self, written=()):
        sync.refresh("demo", self.meta, "login", self.fields, written)

    def test_discovery_only_uses_configured_clients_and_store(self):
        spec = {"secretStoreRef": {"kind": "ClusterSecretStore", "name": "vault-homelab"},
                "target": {"name": "login"},
                "data": [{"remoteRef": {"key": "oidc/demo", "property": key}, "secretKey": dest}
                         for key, dest in self.fields.items()]}
        items = [{"metadata": self.meta, "spec": spec}]
        self.assertEqual(list(sync.clients(items, ["demo"])), [("demo", self.meta, "login", self.fields)])
        self.assertFalse(list(sync.clients(items, ["other"])))
        spec["secretStoreRef"]["name"] = "other"
        self.assertFalse(list(sync.clients(items, ["demo"])))

    def test_current_secret_is_a_noop(self):
        self.kube.return_value = json.dumps({"data": self.secret})
        self.refresh()
        self.assertEqual(self.kube.call_count, 1)
        self.assertIn("get", self.kube.call_args.args)

    def test_secret_only_rotation_waits_for_both_fields(self):
        stale = json.dumps({"data": dict(self.secret, password="old")})
        self.kube.side_effect = [stale, "", stale, json.dumps({"data": self.secret}), ""]
        with patch.object(sync.time, "sleep") as sleep, patch.object(sync, "reload_consumers") as reload:
            self.refresh()
            sleep.assert_called_once_with(2)
            reload.assert_called_once_with("demo", "login")
        self.assertIn(sync.PENDING + "-", self.kube.call_args.args)

    def test_timeout_keeps_reload_pending(self):
        self.kube.return_value = ""
        with patch.object(sync.time, "monotonic", side_effect=[0, 121]), patch.object(sync, "reload_consumers") as reload:
            with self.assertRaises(TimeoutError):
                self.refresh()
            reload.assert_not_called()
        self.assertIn(sync.PENDING + "=true", self.kube.call_args_list[1].args)
        self.assertEqual(self.kube.call_count, 3)

    def test_written_or_pending_reloads_even_if_eso_already_synced(self):
        self.kube.return_value = json.dumps({"data": self.secret})
        with patch.object(sync, "reload_consumers") as reload:
            self.refresh(["demo"])
            self.meta["annotations"] = {sync.PENDING: "true"}
            self.refresh()
            self.assertEqual(reload.call_count, 2)

    def test_restart_only_consumers(self):
        def deployment(name, env):
            return {"metadata": {"name": name}, "spec": {"template": {"spec": {"containers": [env]}}}}
        self.kube.return_value = json.dumps({"items": [
            deployment("api", {"env": [{"valueFrom": {"secretKeyRef": {"name": "login"}}}]}),
            deployment("proxy", {"envFrom": [{"secretRef": {"name": "login"}}]}),
            deployment("other", {"envFrom": [{"secretRef": {"name": "different"}}]}),
        ]})
        sync.reload_consumers("demo", "login")
        self.assertEqual([c.args[-1] for c in self.kube.call_args_list[1:]], ["deployment/api", "deployment/proxy"])

    def test_interrupted_batch_recovers_clients_eso_already_synced(self):
        names = ["first", "second"]
        externals = [{
            "metadata": {"namespace": "demo", "name": name, "annotations": {}},
            "spec": {
                "secretStoreRef": {"kind": "ClusterSecretStore", "name": "vault-homelab"},
                "data": [{"remoteRef": {"key": "oidc/" + name, "property": key}, "secretKey": dest}
                         for key, dest in self.fields.items()],
            },
        } for name in names]
        annotations = {item["metadata"]["name"]: item["metadata"]["annotations"] for item in externals}
        delivered = set()

        def cluster(*args):
            _, _, action, _, name, *_ = args
            if action == "get":
                return json.dumps({"data": self.secret}) if name in delivered else ""
            self.assertEqual(action, "annotate")
            if sync.PENDING + "=true" in args:
                annotations[name][sync.PENDING] = "true"
            elif sync.PENDING + "-" in args:
                del annotations[name][sync.PENDING]

        self.kube.side_effect = cluster
        for name in names:
            sync.mark_pending(externals, name)
        with patch.object(sync.time, "monotonic", side_effect=[0, 121]), self.assertRaises(TimeoutError):
            for entry in sync.clients(externals, names):
                sync.refresh(*entry, written=set(names))
        self.assertTrue(all(sync.PENDING in annotations[name] for name in names))

        # ESO catches up before the next process starts with an empty write list.
        delivered.update(names)
        with patch.object(sync, "reload_consumers") as reload:
            for entry in sync.clients(externals, names):
                sync.refresh(*entry, written=set())
            self.assertEqual(reload.call_args_list, [call("demo", name) for name in names])
        self.assertTrue(all(sync.PENDING not in annotations[name] for name in names))

    def test_indirect_consumers(self):
        self.kube.return_value = json.dumps({"items": [{"metadata": {"name": "argocd-server"}}]})
        sync.reload_consumers("argocd", "argocd-oidc")
        self.kube.assert_called_with("-n", "argocd", "rollout", "restart", "deployment/argocd-server")
        sync.reload_consumers("authorino", "zitadel-introspection")
        self.assertIn("authconfig", self.kube.call_args.args)

    def jupyter_deployments(self):
        self.vault.return_value = json.dumps({"data": {"data": {"auth-token": "shared"}}})
        env = {"valueFrom": {"secretKeyRef": {"name": "jupyter-oidc"}}}
        return json.dumps({"items": [
            {"metadata": {"name": "hub"}, "spec": {"template": {"spec": {"containers": [{"env": [env]}]}}}},
            {"metadata": {"name": "proxy"}},
        ]})

    def test_both_jupyter_restarts_wait_for_proxy_token(self):
        key = "hub.config.ConfigurableHTTPProxy.auth_token"
        current = json.dumps({"data": {key: base64.b64encode(b"shared").decode()}})
        self.kube.side_effect = [self.jupyter_deployments(), json.dumps({"data": {key: "old"}}), current, "", ""]
        with patch.object(sync.time, "sleep") as sleep:
            sync.reload_consumers("jupyter", "jupyter-oidc")
            sleep.assert_called_once_with(2)
        self.assertEqual(self.vault.call_args.args[0][-1], "homelab/jupyter/proxy-auth")
        read = call("-n", "jupyter", "get", "secret", "hub", "-o", "json", "--ignore-not-found")
        self.assertEqual(self.kube.call_args_list[1:], [
            read, read,
            call("-n", "jupyter", "rollout", "restart", "deployment/hub"),
            call("-n", "jupyter", "rollout", "restart", "deployment/proxy"),
        ])

    def test_missing_proxy_token_blocks_both_restarts(self):
        self.kube.side_effect = [self.jupyter_deployments(), ""]
        with patch.object(sync.time, "monotonic", side_effect=[0, 121]), self.assertRaises(TimeoutError):
            sync.reload_consumers("jupyter", "jupyter-oidc")
        self.assertFalse(any("rollout" in c.args for c in self.kube.call_args_list))

    def test_failed_restart_leaves_pending_marker(self):
        self.kube.return_value = json.dumps({"data": self.secret})
        with patch.object(sync, "reload_consumers", side_effect=RuntimeError("restart failed")):
            with self.assertRaises(RuntimeError):
                self.refresh(["demo"])
        self.assertIn(sync.PENDING + "=true", self.kube.call_args_list[0].args)
        self.assertNotIn(sync.PENDING + "-", self.kube.call_args.args)

    def test_machine_targets_and_pending_retry(self):
        def external(ns, name, key):
            return {"metadata": {"namespace": ns, "name": name}, "spec": {
                "secretStoreRef": {"kind": "ClusterSecretStore", "name": "vault-homelab"},
                "data": [{"remoteRef": {"key": "api-keys/" + ns, "property": "token"}, "secretKey": key}],
            }}
        items = [external("ray-meeting", "meeting-api-key", "token"),
                 external("openwebui", "openwebui-openai-keys", "vllm"),
                 external("other", "unrelated", "token")]
        paths = ["api-keys/ray-meeting", "api-keys/openwebui"]
        entries = list(sync.clients(items, paths, machines=True))
        self.assertEqual([e[3] for e in entries], [{"token": "token"}, {"token": "api-keys"}])
        self.assertFalse(list(sync.clients(items, ["ray-meeting"])))
        sync.mark_pending(items, paths[0], machines=True)
        self.kube.assert_called_once_with("-n", "ray-meeting", "annotate", "externalsecret",
                                          "meeting-api-key", sync.PENDING + "=true", "--overwrite")
        items[0]["metadata"]["annotations"] = {sync.PENDING: "true"}
        self.vault.return_value = json.dumps({"data": {"data": {"token": "current"}}})
        self.kube.return_value = json.dumps({"data": {"token": "Y3VycmVudA=="}})
        with patch.object(sync, "reload_consumers") as reload:
            sync.refresh(*entries[0], written=set())
            reload.assert_called_once_with("ray-meeting", "meeting-api-key")
        self.assertEqual(self.vault.call_args.args[0][-1], "homelab/api-keys/ray-meeting")

    def test_stale_machine_token_cannot_trigger_restart(self):
        self.vault.return_value = json.dumps({"data": {"data": {"token": "current"}}})
        self.kube.return_value = json.dumps({"data": {"token": "old"}})
        with patch.object(sync.time, "monotonic", side_effect=[0, 121]), patch.object(sync, "reload_consumers") as reload:
            with self.assertRaises(TimeoutError):
                sync.refresh("api-keys/ray-meeting", self.meta, "meeting-api-key", {"token": "token"}, set())
            reload.assert_not_called()
        self.assertTrue(any(sync.PENDING + "=true" in c.args for c in self.kube.call_args_list))

    def test_only_matching_kuberay_heads_restart(self):
        def pod(name, secret="meeting-api-key", managed=True, terminating=False):
            env = {"valueFrom": {"secretKeyRef": {"name": secret}}}
            return {"metadata": {"name": name, "deletionTimestamp": "now" if terminating else None,
                                 "ownerReferences": [{"kind": "RayCluster", "controller": managed}]},
                    "spec": {"containers": [{"env": [env, env]}]}}
        self.kube.return_value = json.dumps({"items": [
            pod("active"), pod("unrelated", "other"), pod("unmanaged", managed=False),
            pod("old", terminating=True),
        ]})
        sync.reload_consumers("ray-meeting", "meeting-api-key")
        self.assertIn("ray.io/node-type=head", self.kube.call_args_list[0].args)
        self.assertEqual(self.kube.call_args_list[1:], [
            call("-n", "ray-meeting", "delete", "pod", "active", "--wait=false", "--ignore-not-found")
        ])


class MachineSeedTest(unittest.TestCase):
    def run_machine(self, user, token):
        script = Path(sync.__file__).with_name("seed-zitadel.sh").read_text()
        start = script.index("ensure_machine() {")
        function = script[start:script.index("\n}", start) + 2]
        harness = """
set -eu
SCRIPT_DIR=scripts KV_MOUNT=homelab MACHINE_ERRORS=0
api() {
    if [[ "$2" == /v2/users ]]; then
        jq -nc --arg id "$USER_ID" '{result:[{userId:$id}]}'
    else
        echo 'unexpected credential issuance' >&2
        return 99
    fi
}
vault() { echo "$TOKEN"; }
ensure_user_grant() { :; }
pat_valid() { return 1; }
python3() { echo "$*" >&2; return 42; }
"""
        return subprocess.run(
            ["bash", "-c", harness + function + """\nensure_machine '{"name":"demo","vault":"api-keys/demo"}'"""],
            env={"PATH": os.environ["PATH"], "USER_ID": user, "TOKEN": token}, text=True, capture_output=True)

    def test_marker_failure_blocks_creation_and_issuance(self):
        for user, token in [("", "stale"), ("existing", "")]:
            with self.subTest(user=user):
                result = self.run_machine(user, token)
                self.assertEqual(result.returncode, 42, result.stderr)
                self.assertEqual(result.stderr.strip(), "scripts/refresh_zitadel.py --machines --mark-pending api-keys/demo")

    def test_manual_rotation_instructions(self):
        result = self.run_machine("existing", "stale")
        self.assertEqual(result.returncode, 0, result.stderr)
        mark = result.stderr.index("--machines --mark-pending api-keys/demo")
        write = result.stderr.index("vault kv put homelab/api-keys/demo")
        self.assertLess(mark, write)
        self.assertLess(write, result.stderr.index("scripts/seed-zitadel.sh"))
