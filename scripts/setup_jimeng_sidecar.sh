#!/usr/bin/env bash
# 构建掘金 gm sidecar 镜像（默认 dq-gm-sidecar:gm-3.0.194）。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${1:-dq-gm-sidecar:gm-3.0.194}"
docker build --platform linux/amd64 -f "$ROOT/docker/jimeng-sidecar/Dockerfile" -t "$IMAGE" "$ROOT"
echo "已构建镜像: $IMAGE"
echo "运行示例:"
echo "  python -m dragon_quant sim-trade run --sidecar-cmd \"docker run --rm -i --pull=never $IMAGE\""
