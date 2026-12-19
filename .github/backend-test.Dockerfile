FROM node:24-bookworm-slim AS node
FROM python:3.13-bookworm

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=node /usr/local/bin/npm /usr/local/bin/npm
COPY --from=node /usr/local/bin/npx /usr/local/bin/npx

WORKDIR /workspace
COPY backend/requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt 'pytest-timeout>=2.3,<3'
COPY backend/ /workspace/backend/
RUN cd backend && npm install --ignore-scripts --no-audit --no-fund
# server.py resolves its default root at import time; tests replace it with tmp_path.
RUN mkdir -p /workspace/app /reports

ENV OMEGA_TELEMETRY=0 DO_NOT_TRACK=1 OTEL_SDK_DISABLED=true \
    OMEGA_NO_UPDATE_CHECK=1 OMEGA_TRACE_EXPORT_MODE=off \
    PYTHONDONTWRITEBYTECODE=1

CMD ["python", "-m", "pytest", "backend", "-vv", "--timeout=300", "--timeout-method=thread", "--junitxml=/reports/junit.xml", "--cov=backend", "--cov-report=term-missing", "--cov-report=xml:/reports/coverage.xml"]
