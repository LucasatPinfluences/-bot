# ==================== Discord 舆情监控 Bot Dockerfile ====================
# 基础镜像：Python 3.12 精简版
FROM python:3.12-slim

# 设置工作目录
WORKDIR /app

# 安装系统依赖（gcc 用于编译部分 Python 包）
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc && \
    rm -rf /var/lib/apt/lists/*

# 先复制依赖文件并安装（利用 Docker 层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制 Bot 代码
COPY public_sentiment_bot.py .

# 创建数据持久化目录
RUN mkdir -p /app/data

# 环境变量默认值
ENV DB_PATH=/app/data/sentiment_bot.db
ENV PYTHONUNBUFFERED=1
ENV PORT=10000

# 暴露健康检查端口
EXPOSE 10000

# 启动 Bot
CMD ["python", "public_sentiment_bot.py"]
