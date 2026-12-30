# The QARE stack's image (compose.qa.yaml builds it). Never deployed: unlike the release
# Dockerfile, which installs a prebuilt wheel, it installs scrutare from this tree with the dev
# extra and keeps the tests, so a QARE suite can run pytest inside the booted service. The
# pinned nare (nare.pin) comes from its own release image, for the tests that drive it.
# qa.Dockerfile.dockerignore, not .dockerignore, decides what the build context holds.
FROM python:3.14-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
# The VM receives images before the build. Use the release wheel on Python 3.14
# with the hashes exported from nare's lockfile. Only the index needs to be reachable.
COPY --from=ghcr.io/vividynamics/nare:2026.12.23@sha256:77127b80c7639135e84f6ea06d03c505b959ed02cccbb36e7ae3e12f371446f0 /opt/nare-dist /tmp/nare-dist
COPY nare.pin /tmp/nare.pin
RUN . /tmp/nare.pin \
    && uv venv --python /usr/local/bin/python /opt/nare \
    && uv pip install --python /opt/nare/bin/python --require-hashes -r /tmp/nare-dist/requirements.txt \
    && uv pip install --python /opt/nare/bin/python --no-deps "/tmp/nare-dist/nare-$NARE_RELEASE-py3-none-any.whl" \
    && uv pip check --python /opt/nare/bin/python \
    && test "$(/opt/nare/bin/nare --version)" = "$NARE_RELEASE"
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src/scrutare/__init__.py src/scrutare/__init__.py
RUN uv sync --python /usr/local/bin/python --locked --extra dev --no-install-project
COPY . ./
RUN uv sync --python /usr/local/bin/python --locked --extra dev
RUN useradd --system --create-home --uid 10001 scrutare \
    && mkdir -p /data /run/scrutare \
    && chown -R scrutare:scrutare /app /data /run/scrutare
USER 10001:10001
ENV PATH="/app/.venv/bin:$PATH" \
    SCRUTARE_TEST_NARE_EXECUTABLE=/opt/nare/bin/nare
CMD ["scrutare-app"]
