# 掘金 gm SDK sidecar（macOS/Linux 用 Docker 跑；需可访问 Windows 掘金终端的 7001 端口）
# 构建（repo 根目录）：docker build --platform linux/amd64 -f docker/jimeng-sidecar/Dockerfile -t dq-gm-sidecar:gm-3.0.194 .
FROM --platform=linux/amd64 python:3.10-slim
RUN pip install --no-cache-dir --disable-pip-version-check gm==3.0.194
WORKDIR /app
COPY dragon_quant/sim_trade/jimeng_sidecar.py /app/jimeng_sidecar.py
COPY dragon_quant/sim_trade/gm_strategy_stub.py /app/gm_strategy_stub.py
ENTRYPOINT ["python", "/app/jimeng_sidecar.py"]
