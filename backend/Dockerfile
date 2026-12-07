# Stage 1: Build dependencies
FROM python:3.12-slim AS builder

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# METEOR needs NLTK's WordNet; /usr/local/share/nltk_data is on NLTK's default search path
RUN python -c "import nltk; nltk.download('wordnet', download_dir='/usr/local/share/nltk_data', quiet=True, raise_on_error=True)"

# Stage 2: Runtime
FROM python:3.12-slim

WORKDIR /app

# Only runtime dependencies
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    postgresql-client \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /usr/local /usr/local

# Custom evaluators run on the server in this fixed environment, never with the backend's packages
COPY evaluator-requirements.txt scripts/build-evaluator-env.sh /tmp/evaluator/
RUN sh /tmp/evaluator/build-evaluator-env.sh /opt/evaluator /tmp/evaluator/evaluator-requirements.txt \
    && rm -rf /tmp/evaluator

COPY --chown=nobody:nogroup . .

# The git commit this image was built from; heartbeats and the status page compare it
ARG LAVBENCH_BUILD=""
ENV LAVBENCH_BUILD=$LAVBENCH_BUILD

# Pre-own the runtime dirs so reduced-capability containers (cap_drop: ALL)
# that cannot chown at boot still have nobody-writable storage.
RUN mkdir -p /app/uploads /app/hf_cache /app/backups /backups /app/logs /app/run /app/.gunicorn \
    && chown -R 65534:65534 /app /app/uploads /app/hf_cache /app/backups /backups /app/logs /app/run /app/.gunicorn

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Run as the pre-existing nobody user (65534): the code and runtime dirs are
# chowned to it above, so gunicorn/celery need no root privileges.
USER 65534:65534

ENV HOME=/app

EXPOSE 5001

ENTRYPOINT ["/entrypoint.sh"]
CMD ["gunicorn", "-k", "gevent", "--worker-connections", "1000", "--keep-alive", "75", "--timeout", "300", "--graceful-timeout", "30", "--pid", "/app/run/gunicorn.pid", "-b", "0.0.0.0:5001", "utils.wsgi:app"]
