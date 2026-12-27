# syntax=docker/dockerfile:1
# One image for the API, the browser workers and the remediation worker; the command differs.
FROM node:22-bookworm-slim AS node

FROM mcr.microsoft.com/playwright/python:v1.63.0-noble

# Node is needed by the remediation worker to install and build the project under repair.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
# Optional extra CA (for builds behind a TLS-inspecting proxy): docker build --secret id=extra_ca,src=ca.crt
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -f /run/secrets/extra_ca ]; then export PIP_CERT=/run/secrets/extra_ca; fi; \
    pip install --no-cache-dir -r requirements.txt
# Babel, to trace elements to source lines in projects that do not install it themselves.
COPY app/buildtools/package.json app/buildtools/package-lock.json app/buildtools/
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -f /run/secrets/extra_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/extra_ca; fi; \
    npm ci --prefix app/buildtools --ignore-scripts --no-audit --no-fund --cache /tmp/npm && rm -rf /tmp/npm
COPY app ./app

# Workspaces for repositories under repair; owned by the unprivileged user.
RUN mkdir -p /work && chown pwuser:pwuser /work
# Sockets between the fix worker and the build sandbox (app/builder.py), and the sandbox's own files.
RUN mkdir -p /sandbox /build && chown root:pwuser /sandbox && chmod 770 /sandbox
USER pwuser
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
