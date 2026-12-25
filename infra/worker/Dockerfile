# Helix worker image (Linux amd64, CPU only).
#
# Build from a tracked-files-only context (what .github/workflows/worker-image.yml does):
#   git archive --format=tar HEAD | docker build -f infra/worker/Dockerfile -t helix-worker -
#
# * Dependencies: one hash-locked set (worker/requirements/linux-cpu.txt), wheels only.
# * Models: only the reviewed, pinned Hub revisions in infra/worker/models.lock.json, verified
#   against the Hub tree and the lock (infra/worker/worker_models.py). Executable model code
#   (Nomic's modeling files) is baked from that pin; nothing is fetched at runtime.
# * /opt/helix (code, venv, models, module cache, policy marker) is root-owned and closed to
#   group/other writers; the worker runs as uid 10001 and can write only /home/helix and /models.
# * /opt/helix/policy/strict selects the strict model policy (worker/helix/tools/model_policy.py).

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

FROM ${PYTHON_IMAGE} AS deps
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
COPY worker/requirements/linux-cpu.txt /tmp/linux-cpu.txt
# The PyTorch CPU index only serves the +cpu torch wheel; every file is checked by hash.
RUN python -m venv /opt/helix/venv \
 && /opt/helix/venv/bin/pip install --no-deps --require-hashes --only-binary=:all: \
      --index-url https://pypi.org/simple --extra-index-url https://download.pytorch.org/whl/cpu \
      -r /tmp/linux-cpu.txt

FROM ${PYTHON_IMAGE} AS models
COPY infra/worker/worker_models.py infra/worker/models.lock.json /tmp/
RUN python /tmp/worker_models.py fetch --lock /tmp/models.lock.json --out /opt/helix/models

FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/helix/venv/bin:${PATH} \
    PYTHONPATH=/opt/helix/app \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    HF_DATASETS_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    DO_NOT_TRACK=1 \
    HF_MODULES_CACHE=/opt/helix/hf-modules \
    HF_HOME=/home/helix/.cache/huggingface \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    HELIX_MODELS_DIR=/models
COPY --from=deps /opt/helix/venv /opt/helix/venv
COPY --from=models /opt/helix/models /opt/helix/models
COPY worker/helix /opt/helix/app/helix
# Warm the remote-code module cache from the baked, reviewed code with no network, so the worker
# never writes or imports module files from a directory it can modify.
RUN --network=none python -c "from sentence_transformers import SentenceTransformer as S; \
S('/opt/helix/models/nomic-embed-text-v1.5', trust_remote_code=True, local_files_only=True)" \
 && python -m compileall -q /opt/helix/app /opt/helix/hf-modules \
 && rm -rf /root/.cache \
 && mkdir -p /opt/helix/policy \
 && printf 'image-strict-v1\n' > /opt/helix/policy/strict \
 && chown -R root:root /opt/helix \
 && chmod -R go-w /opt/helix \
 && chmod 0644 /opt/helix/policy/strict \
 && groupadd --gid 10001 helix \
 && useradd --uid 10001 --gid 10001 --home-dir /home/helix --create-home \
      --shell /usr/sbin/nologin helix \
 && install -d -o 10001 -g 10001 -m 0700 /models
USER 10001:10001
WORKDIR /home/helix
ENTRYPOINT ["python", "-m", "helix.worker"]
