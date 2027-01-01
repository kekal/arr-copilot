FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS builder
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY requirements.lock /build/
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --require-hashes --only-binary :all: -r /build/requirements.lock

# sonarr-py: the pinned commit plus every fix in order. A fix that does not apply stops the build.
ARG SONARR_PY_COMMIT=001b87a040042151542d0a3f2724c2c03014dac2
COPY patches/ /build/patches/
RUN set -eu; \
    git init -q /build/sonarr-py; cd /build/sonarr-py; \
    git fetch -q --depth 1 https://github.com/devopsarr/sonarr-py.git "$SONARR_PY_COMMIT"; \
    git checkout -q FETCH_HEAD; \
    git -c user.name=build -c user.email=build@localhost am /build/patches/sonarr-py/*.patch; \
    pip install --no-cache-dir setuptools==80.9.0 wheel==0.45.1; \
    pip wheel --no-cache-dir --no-deps --no-build-isolation -w /build/wheels .; \
    /opt/venv/bin/pip install --no-cache-dir --no-deps /build/wheels/*.whl; \
    /opt/venv/bin/pip check

FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS runtime
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1
COPY --from=builder /opt/venv /opt/venv
COPY src/ /app/
# They go into the extension for the Claude app, see build_extension.
COPY bridge.ps1 bridge.sh /app/media_agent/extension/
# A new volume takes the rights of this folder. The user may be another one, see FILES_USER, and nobody else sees the volume.
RUN install -d -m 777 -o 10001 -g 10001 /state
USER 10001:10001
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4)"]
CMD ["python", "-m", "media_agent.main"]

# Used only by stand/compose.yaml.
FROM runtime AS test
USER root
RUN pip install --no-cache-dir pytest==9.0.2 pytest-asyncio==1.3.0
# For the test of bridge.sh.
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
WORKDIR /work

# The last stage is the default one.
FROM runtime
