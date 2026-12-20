"""Deliver seeded Zitadel clients through ESO before restarting their consumers."""

import argparse
import base64
import json
import subprocess
import sys
import time

PENDING = "homelab.xiehang.com/oidc-reload-pending"


def kubectl(*args):
    return subprocess.check_output(["kubectl", *args], text=True)


def clients(externals, names, *, machines=False):
    paths = {name if machines else f"oidc/{name}": name for name in names}
    required = {"token"} if machines else {"client-id", "client-secret"}
    for item in externals:
        spec, meta = item["spec"], item["metadata"]
        store = spec.get("secretStoreRef", {})
        if (store.get("kind"), store.get("name")) != ("ClusterSecretStore", "vault-homelab"):
            continue
        fields = {}
        for field in spec.get("data", []):
            ref = field.get("remoteRef", {})
            path, key = ref.get("key"), ref.get("property")
            if path in paths and key in required:
                fields.setdefault(path, {})[key] = field["secretKey"]
        for path, keys in fields.items():
            if keys.keys() != required:
                raise ValueError(f"Incomplete Zitadel mapping for {path}")
            target = spec.get("target", {}).get("name") or meta["name"]
            # Open WebUI renders the token into a differently named key.
            if machines and (meta["namespace"], target) == ("openwebui", "openwebui-openai-keys"):
                keys = {"token": "api-keys"}
            yield paths[path], meta, target, keys


def mark_pending(externals, client, *, machines=False):
    for _, meta, _, _ in clients(externals, [client], machines=machines):
        kubectl("-n", meta["namespace"], "annotate", "externalsecret", meta["name"],
                f"{PENDING}=true", "--overwrite")


def vault_fields(path, keys):
    raw = subprocess.check_output(["vault", "kv", "get", "-format=json", f"homelab/{path}"])
    values = json.loads(raw)["data"]["data"]
    if not all(values.get(key) for key in keys):
        raise ValueError(f"Missing Vault fields for {path}")
    return {dest: base64.b64encode(values[key].encode()).decode() for key, dest in keys.items()}


def matches(namespace, target, expected):
    raw = kubectl("-n", namespace, "get", "secret", target, "-o", "json", "--ignore-not-found")
    data = json.loads(raw).get("data", {}) if raw else {}
    return all(data.get(k) == v for k, v in expected.items())


def wait_for_secret(namespace, target, expected):
    deadline = time.monotonic() + 120
    while not matches(namespace, target, expected):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{namespace}/{target} did not receive the expected Vault fields")
        time.sleep(2)


def uses_secret(pod, target):
    for container in pod.get("containers", []) + pod.get("initContainers", []):
        for env in container.get("env", []):
            if env.get("valueFrom", {}).get("secretKeyRef", {}).get("name") == target:
                return True
        if any(src.get("secretRef", {}).get("name") == target for src in container.get("envFrom", [])):
            return True
    return False


def restart_ray_heads(namespace, target):
    # These head-only services bind the PAT into the Serve replica at startup.
    # KubeRay replaces a terminated head without changing the RayService spec.
    pods = json.loads(kubectl("-n", namespace, "get", "pods", "-l", "ray.io/node-type=head", "-o", "json"))
    for pod in pods["items"]:
        meta = pod["metadata"]
        managed = any(owner["kind"] == "RayCluster" and owner.get("controller")
                      for owner in meta.get("ownerReferences", []))
        if managed and not meta.get("deletionTimestamp") and uses_secret(pod["spec"], target):
            print(f">>> Restarting {namespace}/pod/{meta['name']}", flush=True)
            kubectl("-n", namespace, "delete", "pod", meta["name"], "--wait=false", "--ignore-not-found")


def reload_consumers(namespace, target):
    if (namespace, target) in {("ray-vchat", "vchat-api-key"), ("ray-meeting", "meeting-api-key")}:
        restart_ray_heads(namespace, target)
        return

    # Authorino reads credentials when reconciling AuthConfigs.
    if (namespace, target) == ("authorino", "zitadel-introspection"):
        kubectl("-n", namespace, "annotate", "authconfig", "--all", f"homelab/reload={time.time_ns()}", "--overwrite")
        return

    # Argo CD references the Secret in oidc.config. Jupyter's proxy and hub
    # must start with the same proxy token after ESO merges it into Secret/hub.
    extra = {("argocd", "argocd-oidc"): "argocd-server", ("jupyter", "jupyter-oidc"): "proxy"}
    deployments = json.loads(kubectl("-n", namespace, "get", "deployments", "-o", "json"))
    consumers = [
        d["metadata"]["name"] for d in deployments["items"]
        if d["metadata"]["name"] == extra.get((namespace, target))
        or uses_secret(d["spec"]["template"]["spec"], target)
    ]
    if consumers and (namespace, target) == ("jupyter", "jupyter-oidc"):
        token = vault_fields("jupyter/proxy-auth", {"auth-token": "hub.config.ConfigurableHTTPProxy.auth_token"})
        wait_for_secret(namespace, "hub", token)

    for name in consumers:
        print(f">>> Restarting {namespace}/deployment/{name}", flush=True)
        kubectl("-n", namespace, "rollout", "restart", f"deployment/{name}")


def refresh(client, meta, target, keys, written):
    namespace, name = meta["namespace"], meta["name"]
    expected = vault_fields(client if "token" in keys else f"oidc/{client}", keys)
    # A new ExternalSecret can appear after marking and before the Vault write.
    if client not in written and PENDING not in meta.get("annotations", {}) and matches(namespace, target, expected):
        return
    print(f">>> Refreshing {namespace}/externalsecret/{name}", flush=True)
    annotate = ("-n", namespace, "annotate", "externalsecret", name, "--overwrite")
    kubectl(*annotate, f"force-sync={time.time_ns()}", f"{PENDING}=true")
    wait_for_secret(namespace, target, expected)
    reload_consumers(namespace, target)
    kubectl(*annotate, f"{PENDING}-")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--machines", action="store_true", help="Use machine PAT Vault paths instead of OIDC names")
    parser.add_argument("--mark-pending", metavar="CLIENT")
    parser.add_argument("written", nargs="*")
    args = parser.parse_args()
    externals = json.loads(kubectl("get", "externalsecrets", "-A", "-o", "json"))["items"]
    if args.mark_pending:
        mark_pending(externals, args.mark_pending, machines=args.machines)
    else:
        for entry in clients(externals, json.load(sys.stdin), machines=args.machines):
            refresh(*entry, written=set(args.written))
