# homelab

Single-cluster Kubernetes homelab on Proxmox. Terraform provisions VMs, Ansible bootstraps the cluster, Argo CD owns everything thereafter.

## Architecture

```
Terraform → Proxmox VMs / disks / cloud-init
   ↓
Ansible  → OS, kubeadm, API VIP, Cilium (full lifecycle), NVIDIA host stack,
           minimal Argo CD + AppProjects, one Vault bootstrap Secret,
           apply root Application (Argo CD then reconciles on its own)
   ↓
Argo CD  → everything else, including its own chart/config
```

### Ownership

- **Terraform** never touches Kubernetes objects.
- **Ansible** owns bootstrap only. It applies the root Application and hands reconciliation to Argo CD, then applies Cilium post-bootstrap features — waiting only for the specific platform resources those features depend on. Platform and workload Applications are otherwise left for Argo CD to reconcile after bootstrap.
- **Argo CD** reconciles all other in-cluster state via the root Application and the workload ApplicationSets. The one deliberate exception is Cilium, which Ansible owns end-to-end.

### Argo CD shape

The root Application (App-of-Apps over `gitops/cluster/applications/`) manages
every node below; arrows show sync-wave order — the root app applies each
wave's child Applications before the next wave's. Waves stagger rollout but do
not gate on child workload health: no `argoproj.io/Application` health
customization is configured, so each child app syncs and retries on its own
schedule once created. Apps sharing a wave are applied concurrently.

```mermaid
flowchart TD
    root["root Application"]
    argocd["argocd (no wave; self-manages)"]
    root --> argocd
    root --> secrets

    subgraph secrets["100s — secrets/PKI, gateway"]
        cert-manager["cert-manager (100)"] --> external-secrets["external-secrets (110)"]
        external-secrets --> stores["external-secrets-stores (120)"]
        stores --> cm-config["cert-manager-config (130)"]
        cm-config --> gateway-routes["gateway-routes (140)"]
    end

    subgraph storage["200s — storage"]
        rook-ceph["rook-ceph (200)"] --> csi["ceph-csi-drivers (210)"]
        csi --> ceph-cluster["rook-ceph-cluster (220)"]
    end

    subgraph cluster-svcs["300s — cluster services"]
        metrics-server["metrics-server (300)"] --> descheduler["descheduler (310)"]
        descheduler --> kafka-operator["kafka-operator (320)"]
        kafka-operator --> kafka["kafka (330)"]
    end

    subgraph observability["400s — observability"]
        metrics["grafana / kube-state-metrics / mimir (400)"] --> telemetry["alloy / loki / tempo (410)"]
    end

    subgraph operators["500s — operators"]
        nfd["nfd (530)"] --> nvidia["nvidia-device-plugin (540)"]
        nvidia --> kuberay["kuberay-operator (550)"]
        kuberay --> redis-op["redis-operator (560)"]
        redis-op --> mysql-op["mysql-operator (570)"]
        mysql-op --> scylla-op["scylla-operator (580)"]
        scylla-op --> flink-op["flink-operator (590)"]
    end

    subgraph platform-svcs["600s — platform services"]
        cnpg["postgres-cnpg (610)"] --> pg-cluster["postgres-cluster (620)"]
        pg-cluster --> trust-manager["trust-manager (630)"]
    end

    subgraph workloads["700s — workloads"]
        wl-helm["workloads-helm (710; ApplicationSet)"]
        wl-raw["workloads-raw (710; ApplicationSet)"]
        wl-speech["workloads-speech (710; ApplicationSet)"]
    end

    secrets --> storage --> cluster-svcs --> observability --> operators --> platform-svcs --> workloads

    wl-helm --> helm-apps["gitops/workloads/helm/*<br>(config.json + values.yaml + extras/)"]
    wl-raw --> raw-apps["gitops/workloads/raw/*<br>(manifests/)"]
    wl-speech --> speech-apps["gitops/workloads/speech/*<br>(manifests/)"]
```

ApplicationSet-generated workloads sync concurrently within wave 710. Enabled workloads come from explicit `elements` lists in `workloads-helm.yaml`, `workloads-raw.yaml` and `workloads-speech.yaml`; commenting out a line disables and prunes that workload.

### Persistent stores

- **HashiCorp Vault** (external) — only persistent source of truth besides Git. Auth via AppRole with `secret_id_ttl=0` and `secret_id_num_uses=0`.
- **Rook-Ceph** — block (`rook-ceph-block`, default), CephFS (`rook-cephfs`, RWX), and an object store consumed through `ExternalSecret`-driven copies of Rook-produced RGW Secrets.
- **CloudNativePG** — three-instance Postgres cluster behind transaction-mode PgBouncer poolers `postgres-cluster-pooler-{rw,ro}.postgres-cluster.svc`. Every application connection goes through a pooler; only admin work (bootstrap Jobs, backup, restore, deployment) connects directly to `postgres-cluster-rw.postgres-cluster`. Airflow, Superset, Hive, Jupyter, Grafana, and Open WebUI create their users/databases with Sync-hook Jobs before the app starts, and Trino creates a read-only `trino` role (`pg_read_all_data`) the same way for its `postgres_*` catalogs; superuser credentials flow from Vault into a `postgres-cluster-superuser` Secret.

### Runtime jar cache

Trino, HDFS, the Hive metastore, and the Spark history server all need jars their images do not ship — the jmx_prometheus agent, the PostgreSQL JDBC driver, hadoop-aws, and the AWS SDK bundle. Those used to be `wget`ed from GitHub Releases and Maven Central on every pod start, which put a public-internet dependency on the data platform's startup path and moved 558 MiB per cold start in the metastore's case.

They now come from a `jars` project on the Harbor instance at `harbor.xiehang.com`, one OCI artifact per consumer, fetched by an `oras pull` init container:

| Artifact | Contents | Consumers |
| --- | --- | --- |
| `jars/jmx-prometheus-javaagent:1.6.0` | `jmx_prometheus_javaagent.jar` | Trino coordinator + worker, HDFS namenode, Hive metastore |
| `jars/hive-metastore-auxlib:4.2.1` | PostgreSQL JDBC 42.7.13, hadoop-aws 3.4.1, AWS SDK v2 bundle 2.24.6 | Hive metastore |
| `jars/spark-history-s3a:3.3.4` | hadoop-aws 3.3.4, aws-java-sdk-bundle 1.12.262 | Spark history server |

Harbor's proxy-cache projects only mirror OCI registries, and Harbor has no Maven or raw/generic proxy repository, so the original URLs could not simply be repointed at it. Storing the jars as OCI artifacts is the same trick `llm-models` already uses for model weights.

The seeding model is the opposite one, though. `llm-models` self-seeds: its init containers try Harbor, fall back to HuggingFace, and push what they fetched, so the project refills itself and there is no seed script. Because the project is public, Harbor answers a wrong robot secret with an anonymous pull-only token rather than a 401, so `model-pull.sh` first asks Harbor's token service for push and fails with "permission denied" before touching the PVC or HuggingFace. That works because those pods already hold an HF token, and because the model set is dynamic — it comes from Helm values, so no static list could cover it. Jars are a small fixed set named by manifests in this repo, and self-seeding them would mean Harbor **push** credentials in the Trino, HDFS, Hive, and Spark pods plus keeping the Maven Central URLs around as the fallback path — which is most of the public-internet dependency this exists to remove.

So these init containers are pull-only, with no upstream fallback. The cost is that the cache is not self-healing: an empty or swept `jars` project keeps all four workloads from starting until `scripts/seed-jars.sh` runs again, where `llm-models` would quietly refill itself. That is why seeding is a bootstrap step and why the retention-policy warning below matters.

Operating notes:

- The project and its push robot are created on the media server, the same way `llm-models` and `robot$llm-models+ci` are. This repo consumes them; it does not create them.
- The project must be **public**. Consumers pull anonymously through the normal token flow, so no `ExternalSecret` and no `imagePullSecret` is involved, and nothing in-cluster holds a registry credential. Only `scripts/seed-jars.sh` needs one, from `harbor/jars` in Vault or a `HARBOR_USERNAME`/`HARBOR_PASSWORD` override.
- Do **not** attach a tag-retention policy to this project. Retention rules are what sweep stale image tags elsewhere in Harbor; here every tag is live, referenced by a manifest in this repo, and a swept tag is an outage on the next pod restart. Harbor's garbage collection only reclaims untagged blobs and is safe.
- Filenames inside each artifact are the contract. `oras pull` restores them verbatim, and `METASTORE_AUX_JARS_PATH` plus the `-javaagent` paths in the manifests are written against them.
- Bumping a jar version means a new tag: add it to `scripts/seed-jars.sh`, run the script, then update the manifest reference. Editing a tag in place is not supported — old pods would keep the cached digest.

Spark jobs are a separate case. `spec.deps.packages` and `spark.sql.hive.metastore.jars: maven` resolve Maven coordinates with Ivy inside the driver JVM, which this cache cannot intercept; those still reach Maven Central.

### External monitoring

Alloy monitors two hosts outside the cluster. Their alerts live in `gitops/platform/mimir/extras/rules/external.yaml`; cluster node thresholds do not apply to them.

| Host | Services | Metrics (`node_exporter :9100`, 60s) |
| --- | --- | --- |
| `pi.xiehang.com` | SSH | `job="external/node"` |
| `media.xiehang.com` | Vault, Harbor, llama.cpp, SSH | `job="external/node"` |

Blackbox probes (embedded in Alloy, scope `internal`, critical after 10 minutes):

| Probe | Endpoint | Passes when |
| --- | --- | --- |
| `vault` | `https://vault.xiehang.com/v1/sys/health` | 2xx |
| `harbor` | `https://harbor.xiehang.com/api/v2.0/health` | 2xx |
| `media-llama-health` / `-models` | `https://llama-cpp.xiehang.com/health`, `/v1/models` | `{"status": "ok"}` / nonempty model list |
| `pi-ssh`, `media-ssh` | port 22 | SSH banner |

- Alloy also probes Grafana and Argo CD through the gateway, the upstreams a rebuild pulls from, and two internet anchors.
- Probes only check availability. They don't send inference requests, so they don't prove generation works.
- Dashboards: **Infrastructure → blackbox** (probe status and latency), **node-exporter** (Linux hosts), **llama.cpp Inference** (model throughput and queues on media).

#### llama.cpp

Alloy monitors the llama.cpp router on media.

| Host | Endpoint | Models | Metrics enabled by |
| --- | --- | --- | --- |
| media | `https://llama-cpp.xiehang.com` (nginx proxy) | `deepseek-r1-1.5b-q8`, `qwen3.5-4b-q4` | `metrics = 1` in each preset |

- Alloy scrapes each listed model at `/metrics?model=<id>&autoload=false` under `job="external/llama-cpp"`. The bare `/metrics` returns HTTP 400 because it needs a model ID.
- An idle model answers HTTP 400 (`up=0`) instead of being loaded by the scrape, so `TargetDown` skips this job. A dead host still alerts through `external/node` and the probes.
- When presets change, update the target list in the `prometheus.scrape "media_llama"` block in Alloy's values.
- A metrics request on a loaded model may reset llama.cpp's idle timer; check sleep behavior before enabling sleep-based unloading.
- Queued requests (`ExternalInferenceRequestsDeferred`) warn after 15 minutes.

### TLS

`cert-manager-config` provisions Let's Encrypt `ClusterIssuer`s (`letsencrypt-prod` + `letsencrypt-staging`) using a Cloudflare DNS-01 solver, then issues `homelab-wildcard-tls` in `gateway-system` for `*.homelab.xiehang.com`. The Gateway terminates TLS on 443; upstream services speak plain HTTP. Every application `HTTPRoute` pins `sectionName: https`, so the port-80 listener serves nothing but the `http-to-https` route in `gateway-system`, which answers every host with a 301 to the same URL over HTTPS. The Cloudflare API token comes from Vault (`cloudflare/api-token`) via an `ExternalSecret`. Browsers trust LE out of the box — no operator-side CA import.

### PostgreSQL transport security

PostgreSQL and both PgBouncer listeners reject plaintext TCP connections. Application clients use `verify-full` with the CNPG server CA, checking both certificate trust and the Service DNS name. This encrypts traffic and authenticates the server; existing passwords authenticate application clients. It is not application mutual TLS. PgBouncer's backend connections also use `verify-full`; transaction pooling, prepared-statement support and Grafana's `binary_parameters=yes` remain unchanged. CNPG's operator and streaming replication retain their operator-managed certificate authentication and `verify-ca` behavior, which validates the dedicated cluster CA but does not check a DNS name. Local Unix sockets retain peer authentication. These are explicit native-security decisions for #298, not blanket mesh exclusions; metrics, instance-manager and backup-to-RGW traffic require separate decisions.

CNPG owns PostgreSQL's private CA, server keys, replication certificates and renewal. These database connections are internal; no public certificate authority or Let's Encrypt is involved. The server certificate includes the rw/ro pooler Service names as SANs. [trust-manager](https://cert-manager.io/docs/trust/trust-manager/) selects only `ca.crt` from the operator's `postgres-cluster-ca` Secret for distribution as `postgres-server-ca` ConfigMaps in the ten database-client namespaces, including `postgres-cluster` for administrative CLI pods. Applications mount that certificate to verify the database. The signing key stays in CNPG's Secret. Passwords continue to arrive from Vault through ExternalSecrets; the Vault policy and seeding process are unchanged.

The trust-manager chart is pinned to v0.26.0. Its source Secret reads are confined to `postgres-cluster`, and its ConfigMap permissions/caches are scoped to the listed client namespaces plus its own `cert-manager` namespace. Secret targets and the default internet CA package are disabled. The Bundle's namespace selector names only database clients. This distributes non-secret trust data and does not introduce another persistent credential source. On a fresh bootstrap, the existing Applications create their namespaces; trust-manager's cross-namespace Roles and the Bundle reconcile once those namespaces and CNPG's CA exist. Database bootstrap Jobs wait for the generated ConfigMap mount. Root Application waves stagger creation but do not gate child-app health, so Argo retries missing dependencies until they converge.

Grafana, Airflow, JupyterHub, Open WebUI, Superset and Hive wait for PgBouncer during deployment. Each database bootstrap Job runs the administrative SQL on the primary, then retries `SELECT 1` through the read-write pooler using the application's own credentials and verified TLS. Argo CD holds later sync waves, including Airflow migrations, until the query succeeds. Each Job has one hour to finish, including database setup. Unrelated applications can deploy independently.

| Client | Native TLS and trust |
|---|---|
| Grafana | lib/pq `ssl_mode=verify-full`, mounted CA; rw pooler |
| Airflow, including migration/check containers and KubernetesExecutor task pods | metadata connection URI with `sslmode=verify-full` and `sslrootcert`; rw pooler |
| JupyterHub | psycopg2 URI with verified TLS; rw pooler |
| Superset web, Celery and init Jobs | libpq `PGSSLMODE=verify-full`, `PGSSLROOTCERT`; rw pooler |
| Open WebUI | database URI with verified TLS; rw pooler |
| Hive, including schema initialization | JDBC URL with verified TLS and PEM CA; rw pooler |
| Trino's six Postgres catalogs | JDBC URLs with verified TLS and PEM CA on coordinator and workers; ro pooler |
| CloudBeaver shared Postgres connection | JDBC URL with verified TLS and PEM CA; direct rw Service for administration; credentials remain interactive |
| Zitadel runtime, init and setup | user/admin `SSL.Mode=verify-full` and CA path; direct rw Service with capped pools |
| All eight Postgres bootstrap Jobs | libpq verified TLS; direct rw Service for administrative DDL |
| `kubectl homelab psql` | libpq verified TLS; direct rw Service for administration; mounts the generated CA ConfigMap |

CA ConfigMap volumes mount a directory rather than a `subPath`, so Kubernetes can project updates. CNPG normally renews certificates during its expiry window and reloads its own listeners without a database restart ([certificate lifecycle](https://cloudnative-pg.io/docs/current/certificates/)). trust-manager watches the source and updates client ConfigMaps when the CA certificate changes. Application TLS libraries may cache trust, and Hive renders its JDBC configuration at startup: verify certificate fingerprints at the source and in every client ConfigMap, allow projected volumes to update, then roll database clients before the old CA expires. Jobs and CLI pods read the current CA on creation. Supported automatic operations are leaf renewal and CA certificate renewal retaining the same CA key. Automatic CA-key replacement is out of scope; a replacement requires a separately approved maintenance design covering supported CNPG operations, old/new trust overlap and rollback. A trust-manager outage can delay trust delivery even while existing database sessions continue working.

On installed CNPG 1.29.1, both SAN changes and expiry-triggered server certificate renewal with unchanged SANs left the poolers serving the previous certificate. Reconcile both Pooler resources after reissue, then verify new TLS handshakes against every pooler pod and both Services; do not infer a reload from the source Secret alone. This was tested without pod restarts. After confirming the source certificate contains the intended SANs, request reconciliation with:

```bash
kubectl -n postgres-cluster annotate pooler postgres-cluster-pooler-rw postgres-cluster-pooler-ro \
  homelab.xiehang.com/certificate-reload="$(date -u +%Y%m%dT%H%M%SZ)" --overwrite
```

`ssl_exporter` 2.4.3 performs PostgreSQL STARTTLS probes with the mounted CA and Service hostname verification. Alloy discovers every database/pooler pod and probes its IP using the appropriate Service name for verification, plus all four direct/pooler Services. The exporter has no API token, password or private-key mount. Public source-leaf and CA file probes expose certificate expiry. Mimir alerts on verification failures, missing probes and certificate expiry below five days (warning) or one day (critical), after CNPG's seven-day renewal window begins. `postgres_tls:served_source_mismatch` is informational: an older valid leaf is not itself an alert. `PostgresTLSCARenewed` reminds operators to verify cached-trust clients after a CA certificate changes.

The five-minute `postgres-trust-audit` CronJob checks the Bundle's current-generation readiness, compares SHA-256 certificate sets in every selected ConfigMap with CNPG's projected public CA and any explicitly configured inline overlap roots, and checks running TLS pod inventory against Cluster/Pooler specifications. Inventory includes Running pods with an IP and port 5432, including pods that are not Ready, matching Alloy discovery. This does not assert availability: independent TLS probes validate each listener, including unready pods. It reads only the named public ConfigMaps/Bundle, Cluster/Pooler specifications and PostgreSQL namespace pod inventory; no Secret API reads or writes. Failures appear in Job logs. `PostgresTrustAuditStale` alerts when success is over 15 minutes old or the audit is missing/has never succeeded (five-minute alert delay). Existing kube-state-metrics supplies these signals. Inspect with:

```bash
kubectl -n postgres-cluster get cronjob postgres-trust-audit
kubectl -n postgres-cluster get jobs --sort-by=.metadata.creationTimestamp
kubectl -n postgres-cluster logs job/<latest-postgres-trust-audit-job>
```

Before rollout, use operator credentials to retain a protected, versioned recovery backup under `operator/postgres-certificates/` in Vault: the CNPG-generated server/client CA, server and replication certificate Secrets, the Cluster's certificate configuration references and the Bundle definition. Read `status.certificates` to inventory actual Secret names; validate key/certificate matches, certificate expiry and the CA public-key fingerprint before recording the backup. Do not print private material or commit it. The cluster AppRole already denies `operator/*`; no new cluster Vault permission or ExternalSecret is added. Back up again after certificate renewal. The backup and recovery drill are deployment gates, not actions performed by a normal GitOps sync.

Emergency recovery preserves the trusted CA key. First stop reconciliation for root and the affected Applications/ApplicationSets during the approved maintenance window and inspect source certificates, the Bundle, audit logs and actual served certificates. If only distribution broke, restore the last-known-good Bundle configuration and verify its ConfigMaps. If a pooler retained a leaf, confirm CNPG's intended leaf is valid and reconcile both Poolers with the annotation above. For lost source material, restore a trusted matching Secret backup to the recorded names without changing certificate ownership or references; let CNPG reconcile and verify that renewal still works. Allow volume projection, recreate cached-trust clients, run fresh verified queries through every endpoint and resume reconciliation only after all gates pass. Drill loss/restoration in an isolated environment before deployment. A compromised/untrusted CA requires separately approved replacement or a controlled outage; disabling client verification is not a recovery step.

Before merging this change into an existing installation, verify that automated sync is disabled on root and every affected Application, no sync operation is queued or running, and ApplicationSet reconciliation cannot restore child sync policies. Disabling only `selfHeal` does not disable automated sync. Keep this as a hard pre-merge gate: the final manifests change clients and enforce TLS together, so an uncontrolled sync can disconnect clients before trust is ready. Keep reconciliation suspended throughout staged validation and record the live suspension check in the PR before merge.

For an existing installation, stage the approved rollout: install trust-manager and its Bundle, confirm the client CA ConfigMaps, add pooler SANs and confirm the new certificate has reached every listener, then install/verify monitoring and roll and validate every client before enforcing plaintext rejection. Completed bootstrap Jobs have immutable pod templates: use full Argo CD application syncs so their existing Sync/`BeforeHookCreation` hooks replace them; selective resource syncs do not run hooks. Verify administrative SQL remains safe to re-execute, and test concurrent trust/client/bootstrap reconciliation in a scoped disposable environment. Require tests using the actual application drivers against direct and pooled endpoints, as applicable: a successful query using `verify-full`; prove `sslmode=disable`, invalid passwords, an unrelated CA and a mismatched hostname fail. Verify a fresh pooler backend session uses TLS and hostname verification; repeat after a primary switchover, pooler replacement and certificate reissue. Inject a failed probe, missing target ConfigMap and stopped audit to verify monitoring before enforcement. Check application health and representative reads/writes, an Airflow task, Trino queries against all six catalogs and the bootstrap Jobs; `pg_stat_ssl` alone shows only PgBouncer's backend encryption. Use PgBouncer `SHOW CLIENTS` to inspect its frontend TLS. Complete these gates before treating #298's Postgres phase as validated or removing any mesh protection.

CloudBeaver connections saved separately in its workspace, notebook code, user-created Airflow connections and external clients are not rewritten by the shared defaults. Inventory and update them before enforcement; non-verifying clients may still negotiate TLS, so a successful connection alone does not prove their identity checks. Keep the previous manifests and per-app snapshots for rollback. If enforcement exposes a missed client, restore the prior listener configuration while retaining the CA and already-verified clients, then correct the missed client before retrying.

### Network policy

Cilium runs with `enable-policy: default`, so an endpoint is firewalled only once some policy selects it, and only in the directions that policy covers. The cluster is otherwise default-allow. Targeted, ingress-only `CiliumNetworkPolicy` objects protect the services that have no authentication of their own: `open-webui-redis` (no password), the Hive metastore (Thrift, unauthenticated), HDFS (Hadoop simple auth — no Kerberos), and Ray TTS and vLLM (their APIs are checked at the Gateway, so only the Gateway and known callers may reach them). Egress stays unrestricted everywhere.

Ansible owns the Cilium install; Argo CD owns the policy objects, which live beside the component they protect — a workload's `manifests/`/`extras/` or `gitops/platform/<component>/`. Two Cilium behaviours to respect when adding one:

- Allow rules must use pod or namespace selectors. Cilium's CIDR selectors do not match Cilium-managed pod endpoints, so an `ipBlock` allow silently fails closed for in-cluster traffic.
- Allow rules cannot be staged ahead of enforcement. The first ingress policy selecting a pod makes it default-deny for ingress immediately, so a partial allow set is an outage — build the complete set from Hubble first (`kubectl -n kube-system exec ds/cilium -c cilium-agent -- hubble observe --to-pod <ns>/<pod> --follow`), or stage with `enableDefaultDeny.ingress: false` and drop the field once every observed flow has a matching selector.

Gateway traffic arrives with the reserved `ingress` identity, not as a pod in `gateway-system`; kubelet probes need no rule, since the default `allow-localhost: auto` keeps host-sourced traffic forwarded. Ambient-enrolled pods differ on both counts; see [Istio Ambient](#istio-ambient).

### Istio Ambient

Istio 1.32.2 Ambient (`istio-base`, `istiod`, `istio-cni`, `ztunnel`) is installed with mesh-wide `PERMISSIVE` mTLS. A namespace joins with the label `istio.io/dataplane-mode: ambient` and leaves when it is removed. Qualification evidence is on #299, phased enrollment on #300.

Always restart a namespace's workloads after adding or removing the label, one workload at a time through its normal rolling update or recovery procedure, and check its connections afterwards. The label redirects running pods immediately, but connections they already hold either keep bypassing the mesh in plaintext or break, and neither tested workload recovered cleanly on its own: Ray's Serve replicas crashed within a second (restart the RayCluster), and open-webui lost its Redis pub/sub subscriptions without failing any health check (restart its Deployment).

`ztunnel` pins 2 worker threads and 100 streams per HBONE connection. The stream limit counts over a connection's lifetime: lowering it spreads bulk transfers over more connections but forces a TLS handshake every few new connections (5–10x fewer short-lived requests/s), and a limit of 1 can strand a stream that races a cold pool. Each HBONE connection carries about 0.6 GB/s; a single flow runs about 20% below native TLS and about 70% below plaintext. Keep bulk, many-connection paths on native security (#298).

Before switching a namespace to `STRICT`, list its plaintext callers. The Grafana dashboard **Platform → Istio Ambient STRICT readiness** shows them per namespace, service and caller, and after the switch shows what ztunnel rejected (`istio_tcp_connections_failed_total{response_flags="DENY"}`); the Ztunnel and Istio Control Plane dashboards beside it cover mesh health. A zero there means no plaintext caller was seen in the range, not that none exists: Jobs, backups, failover paths and rare admin clients may not have run, so treat it as one input to the decision. Under `PERMISSIVE` the destination reports plaintext callers with `connection_security_policy="unknown"`. This query counts attempts; once `STRICT` is on it keeps counting the rejected ones too (the dashboard subtracts `DENY`):

```promql
sum by (source_workload_namespace, source_workload) (
  rate(istio_tcp_connections_opened_total{reporter="destination", destination_workload_namespace="<ns>", connection_security_policy!="mutual_tls"}[1h]))
```

Rolling back is the reverse: delete the `STRICT` `PeerAuthentication`, then remove the namespace label and restart the workloads.

Non-mesh callers of an enrolled workload — the Gateway, its `ExternalAuth` call to Authorino, and kube-apiserver calling a webhook — are rejected under `STRICT`. Give each a workload-selector `PeerAuthentication` with `portLevelMtls` set to `PERMISSIVE` on that one port. An excepted port accepts any plaintext caller, so pair it with a `CiliumNetworkPolicy` that admits only the intended entity (`ingress` or `kube-apiserver`). Every policy selecting an enrolled pod also needs:

- TCP 15008 from the same callers its application-port rules admit (`cluster` only if those rules are already cluster-wide). Mesh traffic arrives as HBONE on 15008, not on the application port, so a policy listing only application ports breaks every mesh caller. HBONE also carries any inner port, and ztunnel delivers it from inside the pod where Cilium no longer checks it: a policy with per-port callers needs a DENY `AuthorizationPolicy` restoring that split for mesh callers, with `principals: ["*"]` in every rule so plaintext callers still fall through to Cilium (example: `gitops/workloads/raw/hive/manifests/31-authorization-policy.yaml`). Allowing 15008 from `cluster` let any enrolled pod reach Hive's unauthenticated Thrift port.
- `fromCIDR: 169.254.7.127/32` on probe ports and on Gateway-facing ports. Ambient SNATs same-node host-network traffic — kubelet probes, the Gateway's envoy when it runs on the pod's node, any `hostNetwork` pod — to that address. Cilium sees it as `world`, and it bypasses ztunnel and `STRICT` entirely. Limiting it to those ports is the only bound available; it cannot tell kubelet from other host processes.

The mesh does not protect:

- Pods in `kube-system`, `istio-system` and `rook-ceph` (excluded in `istio-cni`) and every `hostNetwork` pod (`kube-system`, `rook-ceph`, `cilium-spire`). Ceph keeps its own msgr2 secure mode.
- UDP, and DNS (capture is off): `kube-dns:53`, Airflow statsd `9125`, and Tempo's chart-default Jaeger agent ports `6831`/`6832` stay plaintext. Nothing here sends to the Jaeger ports; new trace senders should use Tempo's OTLP TCP ports.
- Anything outside the cluster — Vault and Harbor on the media server, HuggingFace, the llama.cpp hosts. Those connections need TLS at the application.

All measurements so far ran between VMs on one physical Proxmox host; they say nothing about physical cross-host traffic.

#### Node restarts

Cilium rewrites `05-cilium.conflist` at boot, so pods created before istio-cni re-patches it would skip ambient redirection and stay `Ready` while mesh callers get 502s ([istio/istio#60882](https://github.com/istio/istio/issues/60882)). `istio-cni` sets `istioOwnedCNIConfig`, which writes `02-istio-cni.conflist`; it sorts ahead of Cilium's file, so those pods fail sandbox creation until ztunnel is up and kubelet retries them into the mesh. Boot logs still show `can't find netns for pod` and `no ztunnel connection`; both are expected.

A second race, where startup reconciliation skips pods that have no IP yet, is still open upstream. The `mimir-metrics` blackbox target queries `count(up)` through the Mimir gateway, which catches broken query paths that `/ready` and Grafana `/api/health` miss. If it fails after a reboot, pause Argo CD sync on `root` and `istio-cni`, then run `kubectl -n istio-system rollout restart daemonset/istio-cni-node` to re-run reconciliation once the pods have IPs.

## First-time bootstrap

End-to-end provisioning of a fresh homelab cluster from this repo plus an external Vault.

### Prerequisites

- Operator workstation with `terraform`, `ansible`, `kubectl`, `helm`, `vault`,
  `jq`, `yq`, `oras`, and `openssl` on PATH.
- Reachable Proxmox cluster, SSH agent loaded with the key used for VM access.
- External HashiCorp Vault reachable at `vault.xiehang.com`.
- DNS `*.homelab.xiehang.com` pointed at the Gateway VIP (registered manually post-bootstrap).
- `xiehang.com` zone hosted on Cloudflare, with a scoped API token (`Zone:DNS:Edit` on `xiehang.com` only) ready for cert-manager's DNS-01 solver.
- Public HTTPS access to `https://github.com/hangxie/homelab.git`.
- Harbor at `harbor.xiehang.com` carrying the `llm-models` project and a **public** `jars` project,
  each with a push robot account. Both are part of media server setup, not this repo — see
  [Runtime jar cache](#runtime-jar-cache).

### Steps

Step 3 also creates the Istio private CA when absent and validates/preserves it on rebuilds. See the [CA rotation commands](#rotate-the-istio-ca) for explicit intermediate renewal and root replacement.

```bash
export VAULT_ADDR=https://vault.xiehang.com
export VAULT_TOKEN=...   # operator token with admin perms

# 1. Ensure the KV v2 mount exists so generate:false entries can be pre-loaded.
vault secrets list -format=json | jq -e '."homelab/"' >/dev/null \
  || vault secrets enable -path=homelab -version=2 kv

# 2. Pre-load externally minted credentials (see "Secrets" below).
#    Required because seed-vault.sh refuses to generate placeholders for these.
vault kv put homelab/harbor/llm-models \
  username='robot$llm-models+ci' \
  password='<secret from Harbor>'
vault kv put homelab/harbor/jars \
  username='robot$jars+ci' \
  password='<secret from Harbor>'
vault kv put homelab/huggingface/api-token \
  token='<read token from HuggingFace>'
vault kv put homelab/cloudflare/api-token \
  api-token='<scoped token from Cloudflare>'
vault kv put homelab/slack/mimir \
  webhook-url='<incoming webhook URL from Slack>'
vault kv put homelab/idp/github \
  client-id='<GitHub OAuth app client id>' \
  client-secret='<GitHub OAuth app client secret>'
vault kv put homelab/idp/google \
  client-id='<Google OAuth client id>' \
  client-secret='<Google OAuth client secret>'

# 3. Seed Vault (sets up AppRole/policy and generates random passwords for everything else).
scripts/seed-vault.sh

# 3b. Seed the Harbor jar cache. Init containers in trino/hdfs/hive/spark pull
#     from it at every pod start, so it must be populated before those apps sync.
#     Reads harbor/jars from Vault using the VAULT_TOKEN already exported above.
scripts/seed-jars.sh

# 4. Provision infrastructure.
cd terraform
terraform init
terraform apply
cd ..

# 5. Bootstrap the cluster. This runs the API VIP, kubeadm, Cilium bootstrap,
#    node joins, kubeconfig finalization, NVIDIA host stack, Argo CD,
#    Vault AppRole Secret, root/platform convergence, Cilium post-bootstrap,
#    then Zitadel seeding (waits for Zitadel to come up).
ansible-playbook \
  -i ansible/inventory.ini \
  ansible/bootstrap-k8s.yml

# 6. Point DNS at the Gateway VIP.
#    Add a wildcard A record: *.homelab.xiehang.com -> 172.27.83.219
```

### Secrets

`scripts/seed-vault.sh` auto-generates random passwords for everything except
externally minted credentials marked `generate: false` in
`scripts/vault-secrets.template.yaml`. Those must be written to Vault directly
with the same `VAULT_TOKEN` used for seeding. Current entries:

- `harbor/llm-models` — Harbor robot account used by Ray init
  containers, plus `kubectl homelab model vllm`,
  to manage the model cache.
- `harbor/jars` — Harbor robot account with push on the `jars` project, used by
  `scripts/seed-jars.sh`. Read by the operator only: the project is public and
  the workload init containers pull anonymously, so this never reaches the
  cluster.
- `huggingface/api-token` — HuggingFace read token used by Ray
  model-pull init containers. Anonymous HuggingFace downloads are not allowed.
- `cloudflare/api-token` — scoped Cloudflare API token used by cert-manager's
  DNS-01 solver to issue Let's Encrypt wildcard certs.
- `slack/mimir` — Slack incoming-webhook URL backing the `slack` receiver in
  Mimir's Alertmanager, the target of its root route. Field is `webhook-url`,
  and the value is the full `https://hooks.slack.com/services/T.../B.../...`
  URL. The URL *is* the credential and it also fixes the destination channel, so
  changing channels means minting a new webhook. Create one at
  <https://api.slack.com/messaging/webhooks> (add an app to the workspace →
  Incoming Webhooks → Add New Webhook to Workspace → pick the channel).

  Seed this before the first sync of the `mimir` app: the `mimir-slack`
  ExternalSecret projects it into the Alertmanager pods' environment, and the
  `render-fallback-config` init container substitutes it into the Alertmanager
  config before Mimir starts. A missing Vault path leaves the Alertmanager pods
  stuck in `CreateContainerConfigError`.
- `idp/github`, `idp/google` — OAuth clients for Zitadel's GitHub and Google login providers, fields `client-id` and `client-secret`. Both register the callback URL `https://zitadel.homelab.xiehang.com/idps/callback`. Read by the operator only, through `scripts/seed-zitadel.sh`; see "Single sign-on" below.
- `oidc/<app>` — Zitadel OIDC client for each app in `scripts/zitadel.template.yaml`, fields `client-id` and `client-secret`. Not in `vault-secrets.template.yaml`: Zitadel generates them, and `scripts/seed-zitadel.sh` writes them here.

`seed-vault.sh` generates a private root and signing intermediate. The cluster-readable `istio/ca` entry contains only `ca-cert.pem`, `ca-key.pem`, `root-cert.pem` and `cert-chain.pem`, matching `istio-system/cacerts`. Root material is stored separately at `operator/istio-roots/<SHA-256 root-certificate fingerprint>`; the shared cluster AppRole is explicitly denied data and metadata access under `operator/`. Ordinary seeding validates and preserves it, including with a bare `--regenerate`. Intermediate renewal requires explicitly selecting `istio/ca`; see the [CA rotation commands](#rotate-the-istio-ca).

Re-running `scripts/seed-vault.sh` is idempotent: existing Vault values are kept. `--regenerate` mints fresh values even where Vault already has one, and `--only <path>` narrows the write to named template paths. Template-pinned defaults (usernames) and the `generate: false` credentials above are never touched.

#### Rotate the Istio CA

`seed-vault.sh` creates a missing CA automatically and preserves existing root trust. Routine CA renewal is opt-in and must run alone:

```bash
scripts/rotate-cred.sh --dry-run istio/ca
scripts/rotate-cred.sh istio/ca                 # renew intermediate/key; preserve root
scripts/rotate-cred.sh --rotate-istio-root istio/ca  # replace root too; unenrolled cluster only
```

Renew the one-year intermediate at least 30 days before expiry. Rotation validates the bundle, atomically updates the four-field signing entry with a version guard, verifies all four fields in `cacerts`, then rolls istiod. Default credential rotations skip the CA. The ten-year root lives in an immutable operator-only record addressed by its public certificate fingerprint; use an operator token with access to that record, not the cluster AppRole or a token carrying its deny policy. New roots are stored before publishing their signing bundle, so a failed publication leaves only an unused protected root, not a broken reference. Back up both the signing entry and protected root records.

Previously seeded combined bundles containing `root-key.pem` are refused, not migrated automatically. Before adoption, an operator must preserve the existing root/trust while reseeding the split layout and remove every retained cluster-readable KV version containing the root key; dropping it from the latest version does not remove access to history. Destruction of old versions requires explicit approval and a verified protected backup. If cluster credentials may already have been compromised, treat the root as exposed and plan replacement. Updating Git alone does not change the live Vault policy; rerun seeding with an operator token to install the deny rules.

Root replacement requires typed confirmation, refuses `--yes` and enrolled meshes, and rolls ztunnel after istiod. Confirm no external consumer trusts the old root. An enrolled mesh needs a separately reviewed downtime/trust-distribution plan; do not bypass the gate with the Vault-only seeding option.

On failure, the script prints the previous Vault version. Inspect intervening versions and Secret delivery before retrying; if recovery requires restoring that version, restore the previous four-field signing bundle only while its CA remains valid and uncompromised and its fingerprint-addressed operator root record is retained, force-sync `istio-ca`, verify `cacerts` matches, then roll istiod. Root replacement recovery must restore trust consistently across all consumers. After any rotation, verify fresh workload issuance and representative mesh traffic; Secret delivery and rollout readiness alone do not prove every connection works. `seed-vault.sh --help` and `rotate-cred.sh --help` describe the options.

#### Rotate the auto-generated credentials

`scripts/seed-vault.sh --regenerate` only changes Vault. A new value does not reach a running cluster until the dependent `ExternalSecret` re-syncs, the operator that owns the credential adopts it, the Job that writes the password into its app or database runs again, and the pods holding the old value restart. `scripts/rotate-cred.sh` does all five:

```bash
scripts/rotate-cred.sh --dry-run          # print the plan, change nothing
scripts/rotate-cred.sh                    # every safely rotatable path
scripts/rotate-cred.sh redis/default      # only the named paths
```

It discovers the affected `ExternalSecret`s from the cluster by matching `remoteRef.key` against the rotated Vault paths, so a new workload is picked up with no change to the script. Externally minted credentials (`generate: false`) are refused outright — rotate those at the source with the per-credential steps below.

The operator wait matters for `postgres-cnpg/superuser`: CNPG copies that Secret into the database only when it reconciles, and a cluster reporting healthy will sit on a stale value indefinitely. Every `*-postgres-bootstrap` Job authenticates as that superuser, so without the wait they all fail with `password authentication failed for user "postgres"` while Vault and the Secret both look correct. The script nudges the `Cluster` and waits for `status.secretsResourceVersion.superuserSecretVersion` to match the live Secret before re-running any Job.

Six paths are held back from a bare run because nothing in the cluster re-applies them, or because re-applying them destroys data: `mysql/root`, `cassandra/admin`, `dbeaver/admin`, `openwebui/admin`, `airflow/fernet-key` and `superset/secret`. `scripts/rotate-cred.sh --help` prints the reason for each. Naming one on the command line rotates it anyway and prints the manual step that is now outstanding.

vLLM (`https://vllm.homelab.xiehang.com/v1`, LiteLLM in front of Ray Serve in `ray-vllm`) access:

- **API:** `/v1/*` needs `Authorization: Bearer <PAT>` from a machine user with the `vllm-user` or `admin` role (see API bearer tokens below).
- **Public:** `GET /v1/models` needs no auth: it lists model IDs only.
- **Not exposed:** everything outside `/v1`, including LiteLLM's admin UI and API (`/ui`, `/key`, `/model`, `/config`), has no route.
- **No LiteLLM key:** LiteLLM runs without a master key (`LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY`, since LiteLLM refuses to boot without one otherwise). The Gateway check and the `ray-vllm` network policy are the only protection, so keep both.
- **Open WebUI:** connects through the Gateway as the `openwebui` machine user (`machines:` in `scripts/zitadel.template.yaml`); its PAT is in Vault `api-keys/openwebui`.

TTS (`https://tts.homelab.xiehang.com/v1`, Qwen3-TTS on vLLM-Omni in `ray-tts`) access:

- **What runs:** one GPU pod per service. vLLM-Omni serves OpenAI's speech API itself; there is no Ray cluster and no CPU frontend, so the engine's routes are the whole API.
- **API:** `/v1/audio/speech`, `/v1/audio/voices` and `/v1/models` with an `Authorization: Bearer <PAT>` header need a machine user with the `tts-user` or `admin` role (see API bearer tokens below). `scripts/txt2mp3.py` and `scripts/txt2m4b.py` talk to `/v1/audio/speech`; voice chat's picker fills from `/v1/audio/voices`.
- **Public:** `/health`, `/version` and FastAPI's doc routes (`/openapi.json`, `/docs`, `/docs/oauth2-redirect`, `/redoc`) need no auth.
- **Console:** `/` redirects to voice chat's `/tts/`, a page with every parameter of `/v1/audio/speech` and the engine's vLLM version and model; voice chat relays it with its own token.
- **Login:** everything else needs a Zitadel login (through OAuth2 Proxy) with the homelab project's `admin` or `viewer` role; a session lasts 12h. Sign out at `https://tts.homelab.xiehang.com/oauth2/sign_out`, which ends the TTS and the Zitadel session.
- **Voices** — On each pod start, TTS pulls the WAV and transcript pairs from `harbor.xiehang.com/llm-models/tts-voices:latest`. The CPU encoder builds missing or outdated profiles under `.speech-profiles/` on the model PVC before the GPU engine starts. It reuses verified profiles when the encoder script, image reference, schema, reference files, model path and weight timestamps match. After a successful build or cache check, it removes obsolete generated profiles. After publishing a new voice set, run `kubectl -n ray-tts rollout restart deployment/ray-tts`. See [tts.yaml](gitops/workloads/speech/ray-tts/manifests/tts.yaml) for the publishing steps.
- **First deploy:** run `scripts/seed-vault.sh` (creates `ray/tts-oidc`), then `scripts/seed-zitadel.sh` (registers the `ray-tts` client and writes `oidc/ray-tts`).

STT (`https://stt.homelab.xiehang.com/v1`, Whisper large-v3-turbo on vLLM-Omni in `ray-stt`) access:

- **What runs:** one GPU pod serving `/v1/audio/transcriptions` straight from vLLM-Omni. Nothing here segments audio or labels speakers; meeting notes does that in its own CPU replica.
- **API:** clients can send a machine bearer token with the `stt-user` or `admin` role to `/v1/audio/transcriptions`. Voice chat and meeting notes call it that way through the Gateway.
- **Login:** the host's remaining paths fall through to OAuth2 Proxy, which needs a Zitadel login.
- **First deploy:** seed `ray/stt-oidc` with `scripts/seed-vault.sh`, then run `scripts/seed-zitadel.sh` to register the callback and populate `oidc/ray-stt`.
- **Public:** `/health`, `/version`, `/docs` and `/openapi.json` need no auth.
- **Console:** `/` redirects to voice chat's `/stt/`, a page with every parameter of `/v1/audio/transcriptions` and `/v1/audio/translations` and the engine's vLLM version and model; voice chat relays it with its own token.

Voice chat (`https://vchat.homelab.xiehang.com/`, `serve_chat` in `ray-vchat`) access:

- **Login:** the page, `/api`, and the TTS and STT consoles at `/tts/` and `/stt/` need a Zitadel login (through OAuth2 Proxy) with the `homelab` project's `admin` or `viewer` role, as for TTS. The consoles reach TTS and STT as `ray-vchat`, so that login is enough to use both APIs from the browser. Sign out at `/oauth2/sign_out`.
- **Public:** `/health` needs no auth.
- **Backends:** STT and TTS through the Gateway as the `ray-vchat` machine user (PAT in Vault `api-keys/ray-vchat`), the LLM on the AI host's llama.cpp, which needs its own plain bearer key (`Authorization: Bearer <key>`; Vault `api-keys/ray-vchat-llm`, written by hand since the host is out of Zitadel). It needs `ray-tts` and `ray-stt` enabled (`workloads-speech.yaml`). TTS streams 24 kHz PCM; the page plays it as PCM or as Opus the replica encodes, in the turn's NDJSON events. OAuth2 Proxy waits up to 120 s for an answer, for a long whole clip from the TTS console.
- **First deploy:** run `scripts/seed-vault.sh` (creates `ray/vchat-oidc` and `api-keys/ray-vchat-llm` once its token is in Vault), then `scripts/seed-zitadel.sh` (registers the `ray-vchat` client and machine user, writes `oidc/ray-vchat` and `api-keys/ray-vchat`).

HomeChat (`https://hchat.homelab.xiehang.com/`, [home-chat](https://github.com/hangxie/home-chat) in namespace `chat`, app `wl-hchat`) access:

- **What runs:** two replicas of the Go server, which also serves the web page. The page streams audio over the `/api/ws` WebSocket; the conversation lives in the client, so a reconnect to the other replica carries on. It is meant to replace voice chat.
- **Login:** HomeChat's own Zitadel login (OIDC client `hchat`), gated by the `homelab` project's role check, so any `admin` or `viewer` gets in. Its session cookie lasts 7 days (fixed in HomeChat), not 12h. Sign out at `/auth/logout`, which also ends the Zitadel session.
- **Public:** `/health` and `/api/config`. The Gateway hides `/metrics`; Alloy scrapes each pod (job `hchat`, dashboard "HomeChat" in the Workloads folder).
- **Backends:** STT and TTS through the Gateway as the `hchat` machine user (PAT in Vault `api-keys/hchat`), the LLM on the AI host's llama.cpp with its own key (Vault `api-keys/hchat-llm`, minted on the host and written by hand). It is in the speech group with `ray-stt`, `ray-tts` and `ray-meeting` (`workloads-speech.yaml`).
- **Mobile:** not set up. HomeChat's mobile login needs a Zitadel native (PKCE) client and the API audience (`VCHAT_OIDC_MOBILE_CLIENT_ID`, `VCHAT_OIDC_AUDIENCE`), which `seed-zitadel.sh` cannot create yet.
- **First deploy:** `vault kv put homelab/api-keys/hchat-llm token=<key>`, then `scripts/seed-vault.sh` (creates `hchat/session`) and `scripts/seed-zitadel.sh` (registers the `hchat` client and machine user, writes `oidc/hchat` and `api-keys/hchat`).

Meeting notes (`https://meeting.homelab.xiehang.com/`, `serve_meeting` in `ray-meeting`) access:

- **Login:** the page and its `/api/stream` WebSocket require the homelab project’s `admin` or `viewer` role. Sign out at `/oauth2/sign_out`. Only `/health` is public.
- **Backend:** the CPU-only replica cuts utterances with Silero VAD, labels speakers from two ONNX models it pulls from Harbor into an emptyDir, and POSTs each finished piece to STT at `/v1/audio/transcriptions` as the `ray-meeting` machine user’s `stt-user` role.
- **First deploy:** run `scripts/seed-vault.sh --only ray/meeting-oidc`, then `scripts/seed-zitadel.sh` to provision the OIDC client and machine user.

API bearer tokens (#254):

- **How it works:** an HTTPRoute rule with an `ExternalAuth` filter asks Authorino (`gitops/platform/authorino`) about each request. Authorino introspects the opaque token at Zitadel, using the `authorino` API client from `apiClients:` in `scripts/zitadel.template.yaml`, and checks the project roles against that API's `AuthConfig`. Results are cached for 60s, so a deleted token or role stops working within a minute.
- **Responses:** an invalid or expired bearer token gets 401 with `WWW-Authenticate: Bearer`, and a valid token without an allowed role gets 403. A request with no `Authorization: Bearer` header never reaches Authorino: it falls through to the page's OAuth2 Proxy, which redirects to the Zitadel login (302). Headless clients that see a 302 forgot the token.
- **Issuing a token:** list each client under `machines:` in `scripts/zitadel.template.yaml` with its `homelab` roles (e.g. `tts-user`) and a Vault path. `seed-zitadel.sh` creates the service account, grants exactly those roles, and issues a PAT into Vault `api-keys/<name>` (field `token`) only when the account is new or that path is empty; the PAT never expires. To adopt a console-made account, put its PAT in Vault first (`vault kv put homelab/api-keys/<name> token=-`), or the script issues a second one. A Reset or Nuke (see Rebuild modes) empties Zitadel's database, so the script recreates the listed accounts and replaces their Vault PATs; console-made accounts that are not listed are gone. Ordinary updates keep every account and PAT. If an account shows as inactive, reactivate it, or its tokens get 401.
- **Machine PAT delivery** — Seeding marks existing consumers before issuing a new PAT. It refreshes stale ExternalSecrets and verifies each delivered token against Vault before restarting Open WebUI or replacing the affected KubeRay head pod. Voice chat and meeting notes each run on one head, so a restart briefly interrupts that service. Off-cluster clients must read the updated token from Vault.
- **Manual PAT rotation** — The seed script never rotates an existing PAT, even with `--regenerate`. If a PAT stops working, create a replacement in the Zitadel console under Users → Service Accounts → `<name>`. Run `python3 scripts/refresh_zitadel.py --machines --mark-pending api-keys/<name>` before writing the token with `vault kv put homelab/api-keys/<name> token=-`, then rerun `scripts/seed-zitadel.sh`. Remove the previous PAT in Zitadel after verifying its consumers.
- **Roles:** grant `*-user` roles to machine users only. Any role passes the project's login check, and Argo CD gives every logged-in user read-only access.
- **Network policy:** a protected backend also needs a `CiliumNetworkPolicy` that only admits the Gateway (`fromEntities: [ingress]`) and its known in-cluster callers, else a pod could call it directly and skip the check (`ray-tts/manifests/networkpolicy.yaml`, `ray-vllm/manifests/networkpolicy.yaml`).
- **Adding an API:** add an `AuthConfig` in `gitops/platform/authorino/`, a `from` entry for its namespace in `03-referencegrant.yaml`, the `ExternalAuth` filter on its route, the network policy, and a `*-user` role in the template.
- **Authorino client rotation** — After verifying the new credentials in `zitadel-introspection`, `seed-zitadel.sh` annotates the AuthConfigs to make Authorino reload them.

DBeaver/CloudBeaver is intentionally not Vault-seeded. It is an internal
admin-only tool, and the first browser login creates the CloudBeaver admin in
the workspace PVC. `kubectl homelab list dashboards` reports that setup step
instead of a Vault-backed credential.

Headlamp sits behind the shared OAuth2 Proxy (Zitadel `admin` role) and keeps its own operator-issued ServiceAccount token login so Kubernetes control-plane auth stays separate from Zitadel. It is intentionally not Vault-seeded: the chart provisions the `headlamp` ServiceAccount and binds it to `cluster-admin`. To log in after passing Zitadel SSO, mint a short-lived token against that SA and paste it at the login screen:

```bash
kubectl -n headlamp create token headlamp --duration=8h
```

`kubectl homelab list dashboards` reports that step instead of a Vault-backed
credential.

OpenWebUI's admin user is seeded by a PostSync `openwebui-admin-bootstrap`
Job that verifies the fixed `admin@homelab.xiehang.com` account with the
Vault-backed password, or calls the signup API on first bootstrap. The first
signup is auto-promoted to admin by OpenWebUI; subsequent signups land in
`pending` (see `DEFAULT_USER_ROLE`) and may be blocked by OpenWebUI's
persisted signup setting. Like Airflow, rotating the Vault password does not
propagate to OpenWebUI on its own — change it in the UI, or wipe the
`open-webui` PVC and let the Job re-seed on the next sync.

#### Rotate Harbor credentials

1. Rotate the robot account in Harbor for the `llm-models` project.
2. Overwrite the Vault entry (a single `kv put` replaces the whole secret):

   ```bash
   vault kv put homelab/harbor/llm-models \
     username='robot$llm-models+ci' \
     password='<new secret from Harbor>'
   ```

3. Force the `harbor-credentials` Secret in the enabled Ray namespaces (`ray-vllm`, `ray-tts`, `ray-stt`) to refresh from Vault immediately (otherwise wait for the 1h ExternalSecret refresh):

   ```bash
   kubectl -n ray-tts annotate externalsecret harbor-credentials \
     force-sync=$(date +%s) --overwrite
   ```

The `jars` push robot rotates the same way minus step 3 — no workload holds it,
so overwriting `homelab/harbor/jars` is the whole job:

```bash
vault kv put homelab/harbor/jars \
  username='robot$jars+ci' \
  password='<new secret from Harbor>'
```

#### Rotate the Cloudflare API token

1. Mint a new scoped token in the Cloudflare dashboard
   (`Zone:DNS:Edit` on `xiehang.com` only).
2. Overwrite the Vault entry:

   ```bash
   vault kv put homelab/cloudflare/api-token \
     api-token='<new token from Cloudflare>'
   ```

3. Force the `cloudflare-api-token` Secret to refresh:

   ```bash
   kubectl -n cert-manager annotate externalsecret cloudflare-api-token \
     force-sync=$(date +%s) --overwrite
   ```

4. Revoke the old token in the Cloudflare dashboard once cert-manager has
   successfully renewed (`kubectl -n gateway-system describe certificate
   homelab-wildcard`).

#### Rotate the HuggingFace API token

1. Mint a new read token at `https://huggingface.co/settings/tokens`.
2. Overwrite the Vault entry:

   ```bash
   vault kv put homelab/huggingface/api-token \
     token='<new HuggingFace read token>'
   ```

3. Force the `hf-token` Secret in the enabled Ray namespaces (`ray-vllm`, `ray-tts`, `ray-stt`) to refresh:

   ```bash
   kubectl -n ray-tts annotate externalsecret hf-token \
     force-sync=$(date +%s) --overwrite
   ```

#### Rotate the Slack webhook

1. Mint a new incoming webhook at <https://api.slack.com/messaging/webhooks>.
   Do the same to move alerts to a different channel — the channel is baked
   into the webhook and cannot be overridden from the Alertmanager's side.
2. Overwrite the Vault entry:

   ```bash
   vault kv put homelab/slack/mimir \
     webhook-url='<new incoming webhook URL from Slack>'
   ```

3. Force the `mimir-slack` Secret to refresh, then restart the Alertmanager —
   the URL is baked into the rendered config by an init container at pod start,
   so a Secret refresh alone does not re-point the receiver:

   ```bash
   kubectl -n mimir annotate externalsecret mimir-slack \
     force-sync=$(date +%s) --overwrite
   kubectl -n mimir rollout restart statefulset/mimir-alertmanager
   ```

4. Revoke the old webhook in the Slack app's Incoming Webhooks page.

### Single sign-on

Zitadel (`https://zitadel.homelab.xiehang.com`) is the identity provider.

- **Deployment:** Argo CD manages `zitadel-config` (wave 640: ExternalSecrets and DB bootstrap Job) and `zitadel` (wave 650: chart). It connects directly to `postgres-cluster-rw`, not the pooler.
- **Configuration as code:** Zitadel has no config files for providers, users, or clients. `scripts/zitadel.template.yaml` declares them and `scripts/seed-zitadel.sh` applies them via the API using the `iam-admin-pat` Secret (written by the setup Job in `zitadel`).
- **Running the script:** Idempotent; runs at the end of `bootstrap-k8s.yml`, and by hand after template edits:

```bash
scripts/seed-zitadel.sh   # needs VAULT_ADDR + VAULT_TOKEN and kubectl access
```

- **Rebuild:** Zitadel state lives in Postgres and is lost on Reset or Nuke. The setup Job and `seed-zitadel.sh` recreate everything from Git and Vault, and provider logins re-link by email.
- **Encryption key:** `zitadel/masterkey` encrypts Zitadel's data at rest. Never rotate it on a live database; only change it with a fresh database.

#### Users, roles, and clients

- **Sign-up:** Anyone can sign up through GitHub or Google. First login links by verified email to a template user, or creates an account with no role grant.
- **Access gate:** The `homelab` project enforces `projectRoleCheck`. Accounts without a role can only view their Zitadel profile until an admin grants `viewer` or `admin` in the console.
- **Console-managed users:** `seed-zitadel.sh` leaves unlisted users alone. Removing a template entry does not delete the user (delete them in the console), and console-made users and grants do not survive a rebuild.
- **Group claims:** The `groupsClaim` Action (managed by `seed-zitadel.sh`) copies `homelab` project roles (`admin`, `viewer`) into a flat `groups` list claim because most apps cannot parse Zitadel's native role map. Grants on other projects are ignored.
- **Client secrets** — `scripts/seed-zitadel.sh` writes each generated client ID and secret to Vault at `oidc/<app>`. Run `scripts/seed-zitadel.sh --regenerate` only when rotating every client. Both bootstrap and manual runs use Python 3 to check existing ExternalSecrets against Vault, force a refresh for new or stale credentials, and verify both fields before requesting consumer restarts. Applications deployed later pick up the current values through External Secrets. Before creating or rotating credentials, the script marks existing ExternalSecrets for reload so a rerun can resume interrupted work even after the Secrets have synced. JupyterHub and its proxy restart only after the proxy token in `Secret/hub` matches Vault. This can briefly interrupt notebook connections. If delivery fails, correct the error and rerun the script without `--regenerate`.

| Mode | Apps | Allowed roles | Notes |
|---|---|---|---|
| Native OIDC (local break-glass) | Grafana, Open WebUI, Argo CD, Trino | `admin`, `viewer` | Trino web UI is SSO-only; CLI/JDBC keeps password auth |
| Native OIDC (Zitadel-only) | kafka-ui, JupyterHub, Superset, Airflow, HomeChat | `admin`, `viewer` | No concurrent local login; see [Break-glass access](#break-glass-access) |
| Shared OAuth2 Proxy | Hubble UI, Alloy, HDFS, Spark history, Ray dashboards, ClickHouse, CloudBeaver, Headlamp | `admin` | ClickHouse keeps its password; Headlamp keeps SA tokens (control-plane auth stays separate); CloudBeaver uses header SSO |
| Dedicated OAuth2 Proxy | Ceph dashboard, Ray voice apps (`ray-tts`, `ray-stt`, `ray-vchat`, `ray-meeting`) | Ceph: `admin`; Ray voice: `admin`, `viewer` | Ceph passes a JWT header; Ray voice apps allow `viewer` |

#### Shared OAuth2 Proxy

- **How it works:** Routes call `gitops/platform/oauth2-proxy` (`--upstream=static://200`) through a Cilium Gateway HTTP `ExternalAuth` filter. Valid session cookies get `200` (allowed); all other requests, including `/oauth2/callback`, return OAuth2 Proxy's redirect and `Set-Cookie` to the browser.
- **Required request headers:** Set `allowedHeaders: [cookie, x-forwarded-proto, x-forwarded-host]`. Envoy only forwards `Host`, `Method`, `Path`, `Content-Length`, and `Authorization` by default; omitting these breaks callbacks with "Unable to find a valid CSRF token".
- **Required response headers:** Set `allowedResponseHeaders: [x-auth-request-email]`. Leaving it unset copies every `200` header onto the upstream request, and `Content-Type: text/plain` breaks JSON POSTs (Ceph `415`, CloudBeaver content-type error).
- **Cookie refresh:** Keep `--cookie-refresh=0` because Cilium drops auth-service headers on allowed requests.
- **Expired sessions:** Background API calls receive login redirects and the UI may show errors; reload the page to sign in again.
- **Network policy gap:** Alloy and ClickHouse share pods with in-cluster callers, so they do not have Gateway-only policies yet (#215).
- **Adding an app:**
  1. Add the `ExternalAuth` filter to the app's `HTTPRoute`.
  2. Add the app's namespace to `gitops/platform/oauth2-proxy/03-referencegrant.yaml`.
  3. Add `https://<host>/oauth2/callback` to `oauth2-proxy`'s `redirectUris` in `scripts/zitadel.template.yaml` and run `scripts/seed-zitadel.sh`.
  4. Add a Gateway-only `CiliumNetworkPolicy` (`fromEntities: [ingress]`) so in-cluster pods cannot skip the proxy.

#### App-specific SSO notes

- **CloudBeaver (`dbeaver`):**
  - Uses its `reverseProxy` provider on `X-Auth-Request-Email` with `X-Team: admin` set by the route (single login; user created on first visit).
  - An init container in `dbeaver.yaml` enables `reverseProxy` in the PVC runtime config on every start (creating the file on a fresh workspace).
  - A Gateway-only `CiliumNetworkPolicy` stops pods from spoofing those headers.
- **Ceph dashboard (`rook-ceph`):**
  - Tentacle reads the user (`sub`, Zitadel user ID) and roles (`groups`; `admin` maps to `administrator`) from a JWT in `X-Access-Token` without verifying its signature.
  - Uses a dedicated proxy (`20-ceph-oauth2-proxy.yaml`, alpha config, same Zitadel client) that returns the session access token in `X-Access-Token`, overwriting any client-supplied value.
  - The route strips `Cookie` because the dashboard prefers a `token` cookie, and a stale local-login cookie causes `500`.
  - `ceph-dashboard-gateway-only` restricts port `7000` on mgr pods to the Gateway.
  - PostSync Job `ceph-dashboard-setup` enables SSO on every `rook-ceph-cluster` sync and writes the settings to the mgr store directly (Tentacle's `sso enable oauth2` omits `roles_path`, causing `403` after a mgr restart).
  - Users are created on first login by Zitadel user ID; local `admin` is disabled while SSO is on.

#### Sessions and revoking access

- **12h session cap:** Zitadel cannot end app sessions and logout does not revoke refresh tokens. Instead, `oidcSettings`, `loginPolicy`, and each app cap logins at 12h.
- **Exception:** `kafka-ui` only has a 30m idle timeout. Idle sessions bounce to Zitadel (12h cap), but continuous use can outlast 12h.
- **Immediate block:** Remove a user's `roles:` in the template (and re-run `seed-zitadel.sh`) or deactivate them in Zitadel to stop new logins and silent re-logins immediately.
- **Ending active sessions early:** Apps map roles at login and keep open sessions until expiry. Cut off a session sooner per app:

| App | How to end an active session |
|---|---|
| Grafana | Administration → Users → select user → Force logout |
| Open WebUI | Admin Panel → Users → change role or delete |
| Superset, Airflow | List Users → remove role or deactivate user |
| JupyterHub | Admin → stop server and delete user |
| kafka-ui | Restart the pod (sessions live in memory) |
| Argo CD, Trino | Tokens validate locally until 12h expiry (Argo CD local `admin` still works) |

#### Break-glass access

Open sessions keep working until their cap (12h; `kafka-ui` until 30m idle). For new logins:

- **GitHub or Google down, Zitadel up:** Sign in on Zitadel's login page as local `admin` (password in Vault `homelab/zitadel/admin`). It holds the `admin` role on `homelab`, so every app accepts it with no redeploy.
- **Zitadel down (apps with local login or port-forward):** `kubectl homelab list dashboards` prints stored local credentials:

| App | Access while Zitadel is down |
|---|---|
| Grafana, Open WebUI | Local form on the login page |
| Argo CD | Local `admin` (UI or CLI) |
| Trino | Password over CLI/JDBC (web UI is SSO-only) |
| Hubble UI | `kubectl -n kube-system port-forward svc/hubble-ui 12000:80` |
| Ceph dashboard | Pause `rook-ceph-cluster` auto-sync, run `kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph dashboard sso disable`, then `kubectl -n rook-ceph port-forward svc/rook-ceph-mgr-dashboard 7000` and sign in as local `admin` |
| Other OAuth2 Proxy apps | `kubectl port-forward` to the app Service (ClickHouse asks for its password, CloudBeaver for its local admin, Headlamp for an SA token) |

- **Zitadel down (SSO-only apps: kafka-ui, JupyterHub, Superset, Airflow):** Switch on a temporary local login by hand:

1. Pause Argo CD sync: remove `syncPolicy.automated` from `root` and the app. For `wl-*` apps, first add the app to `ignoreApplicationDifferences` on the `workloads-helm` ApplicationSet.
2. Generate a temporary password (`PW="$(openssl rand -base64 30)"`) and switch the app:
   - **kafka-ui:** Drop the SSO config and enable form login:
     ```bash
     kubectl -n kafka create secret generic kafka-ui-breakglass \
       --from-literal=SPRING_SECURITY_USER_PASSWORD="${PW}"
     kubectl -n kafka set env deploy/kafka-ui SPRING_CONFIG_ADDITIONALLOCATION- \
       AUTH_TYPE=LOGIN_FORM SPRING_SECURITY_USER_NAME=admin
     kubectl -n kafka set env deploy/kafka-ui --from=secret/kafka-ui-breakglass
     ```
   - **Superset:** Switch FAB to database login and reset `admin`:
     ```bash
     kubectl -n superset get secret wl-superset-config -o json \
       | jq '.data["superset_config.py"] |= (@base64d | sub("AUTH_TYPE = AUTH_OAUTH"; "AUTH_TYPE = AUTH_DB") | @base64)' \
       | kubectl replace -f -
     kubectl -n superset rollout restart deploy/wl-superset
     kubectl -n superset exec deploy/wl-superset -c superset -- \
       superset fab reset-password --username admin --password "${PW}"
     ```
   - **Airflow:** Switch `webserver_config.py` to database login and reset `admin`:
     ```bash
     kubectl -n airflow get cm wl-airflow-api-server-config -o json \
       | jq '.data["webserver_config.py"] |= sub("AUTH_TYPE = AUTH_OAUTH"; "AUTH_TYPE = AUTH_DB")' \
       | kubectl replace -f -
     kubectl -n airflow rollout restart deploy/wl-airflow-api-server
     kubectl -n airflow exec deploy/wl-airflow-api-server -c api-server -- \
       airflow users reset-password --username admin --password "${PW}"
     ```
   - **JupyterHub:** Switch the `hub` Secret to `DummyAuthenticator`, then sign in as `admin` with `${PW}`:
     ```bash
     VALUES="$(kubectl -n jupyter get secret hub -o json | jq -r '.data["values.yaml"] | @base64d' \
       | PW="${PW}" yq -y '.hub.config.JupyterHub.authenticator_class = "dummy"
           | .hub.config.DummyAuthenticator.password = env.PW
           | .hub.config.Authenticator.admin_users = ["admin"]')"
     kubectl -n jupyter get secret hub -o json \
       | jq --arg v "${VALUES}" '.data["values.yaml"] = ($v | @base64)' \
       | kubectl replace -f -
     kubectl -n jupyter rollout restart deploy/hub
     ```
3. When Zitadel is back, re-enable sync on the app and `root` (and drop the ApplicationSet entry). Argo CD restores SSO from Git; delete `kafka-ui-breakglass` by hand.

### Verification

```bash
kubectl get applications -n argocd
kubectl get applicationsets -n argocd
kubectl get cephcluster -n rook-ceph
kubectl get certificate -A
kubectl get clustersecretstore vault-homelab
kubectl get nodes -L feature.node.kubernetes.io/pci-0300_10de.present
kubectl -n kube-system exec ds/cilium -- cilium-dbg status --brief
kubectl get cluster -n postgres-cluster postgres-cluster -o jsonpath='{.status.phase}'
```

Browse `https://grafana.homelab.xiehang.com` and `https://argocd.homelab.xiehang.com`.

## Shutting the lab down

Stop the VMs from Proxmox. Nothing needs to be quiesced first.

Every stateful workload here is crash-safe by design — etcd and Ceph journal, Postgres and MySQL replay their logs — so an abrupt power-off costs boot time, not data. MySQL is the one that needs help coming back: roughly every second power-off leaves all three members healthy with Group Replication down, and the operator will not restart it. Both halves of the fix live in `gitops/workloads/raw/mysql/manifests/` — `10-innodbcluster.yaml` keeps the routers from bootstrapping against a group that has not rebooted yet, and `20-outage-reboot.yaml` performs the reboot. Recovery is unattended, within ~6 minutes.

Halting the guests first (`shutdown --halt now`, ~5 min) is fine but buys nothing over a Proxmox stop (<1 min). The VM disks carry no `cache` setting, so they use the PVE default, which honors guest fsync — a stop is no worse than pulling the plug on bare metal.

Don't stop the nodes one at a time over more than five minutes. Taint-based eviction fires at 300s, so a staggered shutdown has the control plane deleting pods on nodes that are already gone, which strands the pod objects as `Unknown` for the kubelet to trip over on the way back up. Killing the whole cluster inside a minute never starts that timer.

## Rebuild modes

Routine changes live in the values files and don't require either of these.

### Reset (cluster broken, VMs fine)

```bash
ansible-playbook -i ansible/inventory.ini ansible/reset.yml
ansible-playbook -i ansible/inventory.ini ansible/bootstrap-k8s.yml
```

Survives: VM identities, IPs, host packages, Vault data, this repo.
Destroys: every byte inside the cluster (Postgres, Ceph, Mimir metrics, Loki logs, Tempo traces, models, etc.).
Time: ~15–20 min Ansible + ~10–15 min Argo CD first-sync.

### Nuke (re-cut from infrastructure up)

```bash
cd terraform && terraform destroy
# edit terraform.tfvars / variables.tf as needed
terraform apply
cd ..
ansible-playbook -i ansible/inventory.ini ansible/bootstrap-k8s.yml
```

Survives: only Vault and Git.
Destroys: VMs, disks, all cluster state.

### What is *not* covered

- Live migration / blue-green cutover.
- In-cluster backup/restore — DR is deferred.
- Partial node replacement while a cluster is healthy — drain, remove the Rook-Ceph OSD, and deregister the node by hand.
- Vault unavailable. The cluster cannot fully converge without Vault; restore Vault from its own backups.

## kubectl plugins

`kubectl-plugins/` contains operator utilities packaged as kubectl plugins.
Symlink them into any directory on your `PATH`:

```bash
mkdir -p ~/.local/bin
for f in kubectl-plugins/kubectl-*; do
  ln -sf "$(pwd)/$f" ~/.local/bin/
done

# Add to PATH if not already present (add to ~/.bashrc or ~/.zshrc to persist)
export PATH="$HOME/.local/bin:$PATH"
```

Verify discovery:

```bash
kubectl plugin list
```

`kubectl homelab -h` lists whatever is installed with a one-line summary of each, and the group commands (`df`, `list`, `model`) list their subcommands the same way. The CLI wrappers (`argocd`, `ceph`, `clickhouse`, `cqlsh`, `hdfs`, `mysql`, `psql`, `redis`, `trino`) pass every argument, `-h` included, straight to the wrapped tool, so `-h` means whatever it means to that tool (`--host` for psql, mysql, redis-cli and clickhouse-client). Each wrapper's namespace/image/host env overrides are listed in its script header. They all run through `kubectl-plugins/lib/oneshot.sh`: piped stdin reaches the tool (`kubectl homelab psql < dump.sql`), output streams for as long as the tool runs, and the plugin exits with the tool's own exit code. Connection defaults come from env vars or a config file written in the pod rather than prepended flags, so a caller's `--user`/`--host` overrides them. The plugins find `lib/` by following their `PATH` symlink back to the repo, so the symlinks must point into a checkout.

| Plugin | Invocation | Purpose |
|---|---|---|
| `kubectl-homelab` | `kubectl homelab [group] -h` | List the installed homelab plugins, or one group's subcommands |
| `kubectl-homelab-argocd` | `kubectl homelab argocd [argocd-args...]` | Run the `argocd` CLI from a one-shot pod, logged in with the live admin secret |
| `kubectl-homelab-ceph` | `kubectl homelab ceph [ceph-args...]` | Run the `ceph` CLI from a one-shot pod, credentials read live from Rook's own Secret/ConfigMap |
| `kubectl-homelab-ceph_s3` | `kubectl homelab ceph-s3 ls [<bucket>[/<prefix>]]` | List Ceph RGW buckets and their contents from a one-shot pod, namespace and credential Secret picked from the bucket name |
| `kubectl-homelab-clickhouse` | `kubectl homelab clickhouse [clickhouse-client-args...]` | Run `clickhouse-client` from a one-shot pod, credentials read live from clickhouse-credentials |
| `kubectl-homelab-cqlsh` | `kubectl homelab cqlsh [cqlsh-args...]` | Run `cqlsh` against the ScyllaDB client service from a one-shot pod (Scylla runs without auth) |
| `kubectl-homelab-df-bucket` | `kubectl homelab df bucket [storage-class]` | RGW bucket usage for ObjectBucketClaims in a bucket storage class |
| `kubectl-homelab-df-pvc` | `kubectl homelab df pvc <storage-class>` | Disk usage for all PVCs in a storage class |
| `kubectl-homelab-hdfs` | `kubectl homelab hdfs [hdfs-args...]` | Run the `hdfs` CLI from a one-shot pod, using the cluster's own core-site/hdfs-site config |
| `kubectl-homelab-list-dashboards` | `kubectl homelab list dashboards` | All HTTPRoute URLs with credentials |
| `kubectl-homelab-model-vllm` | `kubectl homelab model vllm verify\|list\|delete` | Manage vLLM models on PVC and Harbor |
| `kubectl-homelab-mysql` | `kubectl homelab mysql [mysql-args...]` | Run the `mysql` CLI as root from a one-shot pod, credentials read live from mysql-root |
| `kubectl-homelab-psql` | `kubectl homelab psql [psql-args...]` | Run `psql` against the postgres-cluster rw service from a one-shot pod, superuser password read live from postgres-cluster-superuser |
| `kubectl-homelab-redis` | `kubectl homelab redis [redis-cli-args...]` | Run `redis-cli` against the write master from a one-shot pod, credentials read live from redis-default |
| `kubectl-homelab-trino` | `kubectl homelab trino [trino-args...]` | Run the `trino` CLI from a one-shot pod, credentials read live from trino-credentials |

## Repo layout

- `terraform/` — Proxmox VMs, disks, cloud-init, and generated `ansible/inventory.ini`; passes `kube_api_vip` to Ansible.
- `ansible/` — kubeadm, API VIP, Cilium, NVIDIA host stack, minimal Argo CD + AppProjects, Vault bootstrap Secret, root Application, and Cilium post-bootstrap.
- `gitops/cluster/` — root Application and per-component Application/ApplicationSet manifests.
- `gitops/platform/` — Helm values and supporting CRs for platform components.
- `gitops/workloads/helm/<name>/` — `config.json` (`chart_repo`, `chart_name`, `chart_version` only; validated by `gitops/workloads/.schema.json`), `values.yaml`, `extras/` (ExternalSecrets, init Jobs, HTTPRoutes).
- `gitops/workloads/raw/<name>/` — `manifests/` of raw YAML.
- `scripts/` — operator utilities (Vault seed/nuke, certificate seeding, Harbor jar seeding, redeploy).
- `kubectl-plugins/` — kubectl plugins for cluster inspection and model cache management (see [kubectl plugins](#kubectl-plugins)).
