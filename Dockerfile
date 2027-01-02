# Image carrying the agent-guards tree at the absolute paths every client
# installs it at; clients take it with COPY --from (see docs/clients.md). The
# tree is the same on every platform, so it renders once on the build platform.
FROM --platform=$BUILDPLATFORM python:3.15.3-slim AS render
WORKDIR /src
COPY render/requirements.txt render/
RUN pip install --no-cache-dir -r render/requirements.txt
COPY policy.json ./
COPY guards/ guards/
COPY tools/agent-ci tools/pr_wait.py tools/agent_wait.py tools/gh_kinds.py tools/watch_core.py tools/
COPY fleet/known_hosts.py fleet/builder.py fleet/
COPY adapters/opencode/guards.js adapters/opencode/
COPY directives/ directives/
COPY render/render.py render/
RUN python3 render/render.py /out

FROM scratch
LABEL org.opencontainers.image.source="https://github.com/anarkiwi/agent-guards" \
      org.opencontainers.image.description="Shared agent hooks, directives and tools" \
      org.opencontainers.image.licenses="Apache-2.0"
COPY --from=render /out/ /
