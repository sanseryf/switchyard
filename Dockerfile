# AWS Public ECR mirrors the official Docker Hub Python image; using it avoids
# Docker Hub anonymous-token failures during CI pulls.
FROM public.ecr.aws/docker/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install from the committed lockfile, not by resolving fresh versions at build time.
RUN pip install --no-cache-dir uv==0.12.5
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev
ENV PATH="/app/.venv/bin:$PATH"

# Serve by default; mount a config directory containing the route file and its schema.
#   docker run --rm -p 127.0.0.1:8080:8080 -v "$PWD/examples:/config" \
#     -e GITHUB_WEBHOOK_SECRET=... switchyard serve --config /config/routes.yaml \
#     --host 0.0.0.0 --port 8080
EXPOSE 8080
ENTRYPOINT ["switchyard"]
CMD ["--help"]
