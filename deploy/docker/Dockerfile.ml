# LearnGuard — Hardened Multi-Stage Production Dockerfile for Data & ML Batch Pipeline (Data-ML-MLOPS)
# Build context = Data-ML-MLOPS repository root.
# Build command:
#   docker build -f learnguard-platform/deploy/docker/Dockerfile.ml -t ghcr.io/<org>/learnguard-ml:<tag> ./Data-ML-MLOPS

# ---------------------------------------------------------------------------
# Stage 1: Build virtual environment with pinned ML dependencies
# ---------------------------------------------------------------------------
FROM python:3.12.16-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY requirements.txt pyproject.toml ./
COPY src ./src

# The aarch64 XGBoost wheel (production VM) depends on nvidia-nccl-cu12, a large CUDA library used only
# for multi-GPU training; XGBoost runs on CPU without it, so it is removed. x86_64 uses xgboost-cpu, which
# does not depend on it (the uninstall is then a no-op).
RUN pip install --no-cache-dir --upgrade "pip>=25.0" "setuptools>=78.1.1" "wheel>=0.46.2" && \
    pip install --no-cache-dir -r requirements.txt "mlflow-skinny==3.10.1" && \
    pip install --no-cache-dir --no-deps . && \
    pip uninstall -y nvidia-nccl-cu12 && \
    python -c "import xgboost"

# ---------------------------------------------------------------------------
# Stage 2: Minimal non-root runtime image
# ---------------------------------------------------------------------------
FROM python:3.12.16-slim AS runtime

LABEL org.opencontainers.image.title="learnguard-ml" \
      org.opencontainers.image.description="LearnGuard M1-M5 Batch Scoring, Drift Triage & Continual Retraining Worker" \
      org.opencontainers.image.source="https://github.com/ntk223/Data-ML-MLOPS"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    MPLCONFIGDIR=/tmp/learnguard-matplotlib \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1

WORKDIR /app

# Apply latest Debian security patches (e.g. zlib1g), remove system setuptools/ensurepip outside /opt/venv, and create unprivileged user (UID/GID 10001).
# CI passes OS_PATCH_DATE (changes daily) so the layer cache cannot keep serving an old `apt-get upgrade`.
ARG OS_PATCH_DATE=unset
RUN echo "os patch date: ${OS_PATCH_DATE}" && \
    apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 10001 learnguard && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin learnguard && \
    mkdir -p /tmp/learnguard-matplotlib /mnt/data/oulad /mnt/data/artifacts && \
    chown -R learnguard:learnguard /tmp/learnguard-matplotlib /mnt/data

COPY --from=builder /opt/venv /opt/venv
# Keep build tools and the bundled ensurepip wheels out of the runtime environment.
RUN rm -rf /usr/local/lib/python*/ensurepip \
        /usr/lib/python*/ensurepip /usr/lib/python*/dist-packages/pip* \
        /usr/lib/python*/dist-packages/setuptools* /usr/lib/python*/dist-packages/_distutils_hack \
        /usr/lib/python*/dist-packages/distutils-precedence.pth /usr/bin/pip* \
        /usr/local/lib/python*/site-packages/pip* /usr/local/lib/python*/site-packages/setuptools* \
        /usr/local/lib/python*/site-packages/wheel* /usr/local/lib/python*/site-packages/_distutils_hack \
        /usr/local/lib/python*/site-packages/distutils-precedence.pth \
        /opt/venv/lib/python*/site-packages/pip* /opt/venv/lib/python*/site-packages/setuptools* \
        /opt/venv/lib/python*/site-packages/wheel* /opt/venv/lib/python*/site-packages/_distutils_hack \
        /opt/venv/lib/python*/site-packages/distutils-precedence.pth \
        /usr/local/bin/pip* /usr/local/bin/wheel /opt/venv/bin/pip* /opt/venv/bin/wheel
COPY src ./src
COPY db ./db

RUN chown -R learnguard:learnguard /app

USER learnguard:learnguard

ENTRYPOINT ["learnguard"]
CMD ["--help"]
