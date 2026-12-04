FROM node:20-slim AS island-builder
WORKDIR /build
COPY web-react/package*.json ./
RUN npm ci --no-audit --no-fund
COPY web-react/ ./
RUN npm run build:island

FROM python:3.12-slim
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    openssh-client \
    curl \
    ca-certificates \
    docker.io \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py scheduler.py lifecycle.py jobqueue.py federation.py tunnel.py containers.py ./
COPY drivers/ ./drivers/
COPY agent/ ./agent/
COPY gateway/ ./gateway/
COPY worker/ ./worker/
COPY web/ ./web/
COPY website/ ./website/
COPY --from=island-builder /build/dist-island/react-island.js ./web/react-island.js

RUN mkdir -p /data /opt/sshgw
ENV CLOUDAPI_DB=/data/nubecita.db \
    CONTAINER_BACKEND=docker \
    PYTHONUNBUFFERED=1

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
