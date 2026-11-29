#!/bin/bash
# Restore models from Harbor. On a miss, fetch and cache the upstream files.
set -eu
export PATH="/shared:$PATH"
mkdir -p /mnt/models

if [ -n "${MODEL_IDS:-}" ]; then
  MODELS=$(echo "${MODEL_IDS}" | tr ',' '\n')
else
  MODELS=$(kubectl get rayservice "${RAYSERVICE_NAME}" \
             -o jsonpath='{.spec.serveConfigV2}' \
           | yq '.applications[] | select(.name == strenv(RAYSERVE_APP)) | .runtime_env.env_vars[strenv(MODELS_VAR)]' - \
           | tr ',' '\n')
fi

if [ -z "${MODELS}" ] || [ "${MODELS}" = "null" ]; then
  echo "No models configured; nothing to pull."
  exit 0
fi

# Mistral repos also ship a consolidated.safetensors copy of the weights in
# Mistral format, which vLLM never reads here.
read -ra EXTRA_EXCLUDES <<< "${HF_EXCLUDE:-}"
EXCLUDES=('consolidated*' "${EXTRA_EXCLUDES[@]}")

slug() {
  echo "$1" | tr '[:upper:]/.+_' '[:lower:]----' \
            | tr -cd 'a-z0-9-' | tr -s '-'
}

# Harbor answers a wrong robot secret with an anonymous token instead of a
# 401, so on a public project pulls keep working and only the push at the
# very end fails. Ask the token service for push up front and stop here.
python - <<'PY' || exit 1
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

registry = os.environ["HARBOR_REGISTRY"]
project = os.environ["HARBOR_PROJECT"]
username = os.environ["HARBOR_USERNAME"]
password = os.environ["HARBOR_PASSWORD"]

try:
    urllib.request.urlopen(f"https://{registry}/v2/", timeout=20)
    sys.exit(f"ERROR: https://{registry}/v2/ did not ask for auth")
except urllib.error.HTTPError as exc:
    challenge = dict(re.findall(r'(\w+)="([^"]*)"', exc.headers.get("WWW-Authenticate", "")))
except Exception as exc:
    sys.exit(f"ERROR: Harbor unreachable at {registry}: {exc}")

query = urllib.parse.urlencode({
    "service": challenge.get("service", ""),
    "scope": f"repository:{project}/credential-check:pull,push",
})
request = urllib.request.Request(
    f"{challenge['realm']}?{query}",
    headers={"Authorization": "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()},
)
try:
    with urllib.request.urlopen(request, timeout=20) as response:
        token = json.load(response)["token"]
except Exception as exc:
    sys.exit(f"ERROR: Harbor token request failed for {username}: {exc}")

payload = token.split(".")[1]
claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
actions = {a for entry in claims.get("access", []) for a in entry.get("actions", [])}
if claims.get("sub") != username or "push" not in actions:
    sys.exit(
        f"ERROR: permission denied: Harbor rejected {username} or did not grant push "
        f"on {project} (sub={claims.get('sub')!r}, actions={sorted(actions)}); "
        f"check homelab/harbor/{project} in Vault"
    )
print(f"Harbor credentials ok: {username} can push to {project}")
PY

HARBOR_TAG=latest
if [ -n "${MODEL_CHECKSUMS:-}" ]; then
  HARBOR_TAG=$(printf '%s' "${MODEL_CHECKSUMS}" | sha256sum | cut -d' ' -f1)
fi
export HARBOR_TAG

for MODEL_ID in ${MODELS}; do
  MODEL_ID="$(echo "${MODEL_ID}" | xargs)"
  [ -z "${MODEL_ID}" ] && continue
  DEST="/mnt/models/${MODEL_ID}"
  LOCK="/mnt/models/.pull.lock.$(slug "${MODEL_ID}")"
  HARBOR_REPO="$(slug "${MODEL_ID}")"
  HARBOR_REF="${HARBOR_REGISTRY}/${HARBOR_PROJECT}/${HARBOR_REPO}:${HARBOR_TAG}"

  (
    exec 9>"${LOCK}"
    flock -w 3600 -x 9 || { echo "ERROR: lock not acquired for ${MODEL_ID}" >&2; exit 1; }

    harbor_has_model() {
      HARBOR_REPO="${HARBOR_REPO}" python - <<'PY'
import base64
import os
import sys
import urllib.error
import urllib.request

registry = os.environ["HARBOR_REGISTRY"]
project = os.environ["HARBOR_PROJECT"]
repo = os.environ["HARBOR_REPO"]
username = os.environ["HARBOR_USERNAME"]
password = os.environ["HARBOR_PASSWORD"]
tag = os.environ["HARBOR_TAG"]
url = f"https://{registry}/v2/{project}/{repo}/manifests/{tag}"
request = urllib.request.Request(
    url,
    headers={
        "Accept": "application/vnd.oci.image.manifest.v1+json",
        "Authorization": "Basic "
        + base64.b64encode(f"{username}:{password}".encode()).decode(),
    },
)
try:
    with urllib.request.urlopen(request, timeout=20) as response:
        sys.exit(0 if response.status == 200 else 1)
except urllib.error.HTTPError as exc:
    sys.exit(1 if exc.code == 404 else 2)
except Exception:
    sys.exit(2)
PY
    }
    push_to_harbor() {
      echo "Pushing to Harbor: ${HARBOR_REF}"
      (
        cd "${DEST}"
        # ORAS stores each top-level directory as a tarball.
        if [ -n "${MODEL_CHECKSUMS:-}" ]; then
          ENTRIES=$(awk '{print $2}' <<< "${MODEL_CHECKSUMS}")
        else
          ENTRIES=$(find . -mindepth 1 -maxdepth 1 ! -name .cache | sed 's|^\./||' | tr '\n' ' ')
        fi
        if [ -z "${ENTRIES}" ]; then
          echo "ERROR: nothing found under ${DEST}" >&2
          exit 1
        fi
        echo "${HARBOR_PASSWORD}" | oras push -u "${HARBOR_USERNAME}" --password-stdin \
             "${HARBOR_REF}" ${ENTRIES}
      )
    }

    # Interrupted Hugging Face downloads can leave config.json behind.
    pvc_complete() {
      if [ -n "${MODEL_CHECKSUMS:-}" ]; then
        [ -d "${DEST}" ] || return 1
        (cd "${DEST}" && sha256sum --check --status <<< "${MODEL_CHECKSUMS}")
        return
      fi
      [ -f "${DEST}/config.json" ] \
        && [ -z "$(find "${DEST}/.cache" -name '*.incomplete' 2>/dev/null | head -1)" ]
    }

    if pvc_complete; then
      HAS_MODEL=0
      harbor_has_model || HAS_MODEL=$?
      if [ "${HAS_MODEL}" -eq 0 ]; then
        echo "PVC and Harbor ok: ${MODEL_ID}"
        exit 0
      fi
      # Anything but a 404 is an auth or Harbor error, not a missing model.
      if [ "${HAS_MODEL}" -ne 1 ]; then
        echo "ERROR: Harbor lookup failed for ${HARBOR_REF}" >&2
        exit 1
      fi
      echo "PVC ok but Harbor cache missing: ${MODEL_ID}"
      push_to_harbor || { echo "ERROR: Harbor push failed for ${HARBOR_REF}" >&2; exit 1; }
      echo "Pushed to Harbor: ${HARBOR_REF}"
      exit 0
    fi

    mkdir -p "${DEST}"
    chmod -R 777 "/mnt/models/$(dirname "${MODEL_ID}")"

    echo "Attempting Harbor pull: ${HARBOR_REF}"
    if echo "${HARBOR_PASSWORD}" | oras pull -u "${HARBOR_USERNAME}" --password-stdin \
         "${HARBOR_REF}" --output "${DEST}" \
       && pvc_complete; then
      echo "Pulled from Harbor: ${MODEL_ID}"
      exit 0
    fi

    if [ -n "${MODEL_FETCH_SCRIPT:-}" ]; then
      echo "Downloading ${MODEL_ID} with ${MODEL_FETCH_SCRIPT}"
      timeout 5m python "${MODEL_FETCH_SCRIPT}" "${DEST}" || {
        echo "ERROR: upstream download failed for ${MODEL_ID} (${MODEL_FETCH_SCRIPT}, exit $?)" >&2
        exit 1
      }
    else
      if [ -z "${HF_TOKEN:-}" ]; then
        echo "ERROR: HF_TOKEN empty; homelab policy requires a token." >&2
        exit 1
      fi

      echo "Downloading from HuggingFace: ${MODEL_ID}"
      # Open WebUI’s hf CLI can report failure after a successful download.
      # Check the Python exit code because this subshell suppresses errexit.
      python - "${MODEL_ID}" "${DEST}" "${EXCLUDES[@]}" <<'PY' \
        || { echo "ERROR: HF download failed for ${MODEL_ID}" >&2; exit 1; }
import sys
from huggingface_hub import snapshot_download

snapshot_download(repo_id=sys.argv[1], local_dir=sys.argv[2], ignore_patterns=sys.argv[3:])
PY
    fi
    pvc_complete || { echo "ERROR: incomplete or invalid model: ${MODEL_ID}" >&2; exit 1; }

    push_to_harbor || { echo "ERROR: Harbor push failed for ${HARBOR_REF}" >&2; exit 1; }
    echo "Pushed to Harbor: ${HARBOR_REF}"
  ) || exit 1
done

echo "All configured models present on PVC."
