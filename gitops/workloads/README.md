# Workloads

Three ApplicationSets generate Applications from this tree.

- `helm/<name>/` — `config.json` (`chart_repo`, `chart_name`, `chart_version` only; validated by `.schema.json`), `values.yaml`, `extras/` (ExternalSecrets, init Jobs, HTTPRoutes).
- `raw/<name>/` — `manifests/` of raw YAML.
- `speech/<name>/` — `manifests/` of raw YAML for the speech group (`ray-stt`, `ray-tts`, `hchat`, `ray-meeting`), deployed together by `workloads-speech.yaml`; each element names its namespace.

Enabled workloads are the explicit `elements` lists in `../../cluster/applications/workloads-helm.yaml`, `../../cluster/applications/workloads-raw.yaml` and `../../cluster/applications/workloads-speech.yaml`; commenting out a line disables and prunes that workload.
