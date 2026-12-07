FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    COLAB_ACCOUNTS_DIR=/data/colab_accounts

# 合片与测时长在 VPS CPU 上完成：ffmpeg + 文泉驿黑体（避免中文字幕变成方块）。
# git / openssh-client 供 google-colab-cli 多账号调度与 SSH 通道使用。
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        fontconfig \
        fonts-wqy-zenhei \
        git \
        openssh-client \
        ca-certificates \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py assembler.py runtime.py studio.py colab_manager.py ./
COPY static ./static

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser \
    && mkdir -p /data/colab_accounts \
    && chown -R appuser:appuser /app /data/colab_accounts
USER appuser

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
