# The QARE stack's image (compose.qa.yaml builds it). Never deployed: unlike the release
# Dockerfile, which installs a prebuilt wheel, it installs scrutare from this tree with the dev
# extra and keeps the tests, so a QARE suite can run pytest inside the booted service. The
# pinned nare (nare.pin) is installed the way CI installs it, for the tests that drive it.
# qa.Dockerfile.dockerignore, not .dockerignore, decides what the build context holds.
FROM python:3.14-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
COPY nare.pin /tmp/nare.pin
RUN . /tmp/nare.pin \
    && test -n "$NARE_RELEASE" && test -n "$NARE_COMMIT" \
    && git clone --depth 1 --branch "$NARE_RELEASE" https://github.com/ViviDynamics/nare.git /opt/nare-src \
    && test "$(git -C /opt/nare-src rev-parse HEAD)" = "$NARE_COMMIT" \
    && uv sync --project /opt/nare-src --python /usr/local/bin/python --locked --no-dev \
    && test -x /opt/nare-src/.venv/bin/nare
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
    SCRUTARE_TEST_NARE_EXECUTABLE=/opt/nare-src/.venv/bin/nare
CMD ["scrutare-app"]
