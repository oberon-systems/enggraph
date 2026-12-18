# Built from the repository root: docker build -f packages/mcp/Dockerfile .
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Every dependency, the build backend included, comes from this hashed lock.
COPY packages/mcp/requirements.txt requirements.txt
COPY packages/core packages/core
COPY packages/mcp packages/mcp
# Wheels kept in a build cache, outside the image, so a source edit does
# not download every dependency again.
# Nothing installs after this, so the installer does not stay in the image.
# hadolint ignore=DL3042
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --require-hashes -r requirements.txt \
    && pip install --no-deps --no-build-isolation \
        ./packages/core ./packages/mcp \
    && pip check \
    && rm -rf packages requirements.txt \
    && pip uninstall --yes pip setuptools wheel

# The server reads the database and asks the worker API; it holds no tree and
# writes no file, so it needs no root.
RUN useradd --create-home --uid 10001 enggraph
USER 10001

EXPOSE 3000

CMD ["python", "-m", "enggraph.mcp"]
