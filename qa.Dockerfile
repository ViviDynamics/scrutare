# The QARE stack's image (compose.qa.yaml builds it). Never deployed: unlike the release
# Dockerfile, which installs a prebuilt wheel, it installs scrutare from this tree with the dev
# extra and keeps the tests, so a QARE suite can run pytest inside the booted service. The
# pinned nare (nare.pin) comes from a published Scrutare image, for the tests that drive it.
# qa.Dockerfile.dockerignore, not .dockerignore, decides what the build context holds.
FROM python:3.14-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
# The published Action uses this Python base and carries a non-editable nare
# environment. The VM receives the image from the runner before the build.
COPY --from=ghcr.io/vividynamics/scrutare:2026.12.31@sha256:b09b94d28113a133348d4403f6adfe74b659b153b7958ba3379c0cb8a08475ba /opt/nare /opt/nare
COPY nare.pin /tmp/nare.pin
RUN . /tmp/nare.pin && test "$(/opt/nare/bin/nare --version)" = "$NARE_RELEASE"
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
