# syntax=docker/dockerfile:1
FROM python:3.12.16-slim-trixie AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.16 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    HF_HUB_DISABLE_TELEMETRY=1

WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --extra ml

FROM python:3.12.16-slim-trixie AS runtime

# Pinned official llama.cpp Ubuntu x64 CPU release binary (matching playlist.cubus.sh on Debian Trixie).
# Upstream prebuilt CUDA tarballs drop Pascal (sm_61 / GTX 1060) support; running Qwen2.5-1.5B
# Q4_K_M on CPU via llama-cli is fast, uses 0 VRAM, and the scheduler still unloads any resident
# PyTorch model before launching llama-cli on CUDA (and supports -ngl 99 if a CUDA-capable
# llama-cli build is supplied and LLAMA_GPU_LAYERS=99 is set).
ARG LLAMA_CPP_TAG=b13710
ARG LLAMA_CPP_SHA256=6ba5cdcfdaba4168a839c376a87619314eaa0fa2722d8e2653572556d8387c1c

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    curl -fsSL "https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_CPP_TAG}/llama-${LLAMA_CPP_TAG}-bin-ubuntu-x64.tar.gz" -o /tmp/llama.tar.gz; \
    echo "${LLAMA_CPP_SHA256}  /tmp/llama.tar.gz" | sha256sum --check -; \
    mkdir -p /opt/llama; \
    tar -xzf /tmp/llama.tar.gz --strip-components=1 -C /opt/llama; \
    rm -f /tmp/llama.tar.gz; \
    find /opt/llama -mindepth 1 -maxdepth 1 ! -name 'llama-cli' ! -name '*.so*' -exec rm -rf {} +; \
    chmod -R a+rX /opt/llama; \
    LD_LIBRARY_PATH=/opt/llama /opt/llama/llama-cli --version

ENV PATH=/opt/venv/bin:$PATH \
    HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TMPDIR=/tmp \
    HF_HOME=/data/models/huggingface \
    TORCH_HOME=/data/models/torch \
    XDG_CACHE_HOME=/data/models/cache \
    CUDA_CACHE_PATH=/data/models/cache/nv \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TOKENIZERS_PARALLELISM=false \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    MODELS_DIR=/data/models \
    LLAMA_DIR=/opt/llama \
    LD_LIBRARY_PATH=/opt/llama \
    LLAMA_GPU_LAYERS=0 \
    DEVICE=cuda \
    OMP_NUM_THREADS=2

RUN useradd --create-home --uid 10001 gpuworker \
    && mkdir -p /data/models/huggingface /data/models/torch /data/models/cache/nv /data/models/gguf \
    && chown -R gpuworker:gpuworker /data

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY app/ ./app/
RUN chmod -R a+rX /app

USER gpuworker
EXPOSE 8080
EXPOSE 9090
CMD ["python", "-m", "app"]
