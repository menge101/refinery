# syntax=docker/dockerfile:1
# linux/arm64 AgentCore HTTP worker: Python 3.15, Node 22, git.
FROM public.ecr.aws/docker/library/node:22-bookworm-slim AS node

FROM public.ecr.aws/docker/library/python:3.15-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
RUN pip install --no-cache-dir "boto3>=1.43.41"
WORKDIR /app
ENV PYTHONPATH=/app
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
COPY --from=src /__init__.py /app/lib/__init__.py
COPY --from=src /aws/__init__.py /app/lib/aws/__init__.py
COPY --from=src /aws/apply_prompt /app/lib/aws/apply_prompt
COPY --from=src /aws/apply_prompt_runtime /app/lib/aws/apply_prompt_runtime
COPY --from=src /aws/bitbucket /app/lib/aws/bitbucket
COPY --from=src /aws/apply_prompt_runtime/agent.py /app/agent.py
EXPOSE 8080
CMD ["python", "agent.py"]
