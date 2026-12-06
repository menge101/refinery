# syntax=docker/dockerfile:1
# Generic skilled-worker runtime: Python 3.15, git, and the lib/ tree.
FROM public.ecr.aws/docker/library/python:3.15-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "boto3>=1.43.41"
WORKDIR /app
ENV PYTHONPATH=/app
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
COPY --from=src / /app/lib/
EXPOSE 8080
CMD ["python", "-m", "lib.worker_runtime.agent"]
