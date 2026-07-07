FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    supervisor \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY brain/ .
COPY supervisord.conf /etc/supervisor/conf.d/claude-bridge.conf

EXPOSE 8000 8092

CMD ["supervisord", "-n", "-c", "/etc/supervisor/supervisord.conf"]
