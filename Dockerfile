FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    DATABASE_URL=sqlite:////data/landlord_ops.db UPLOAD_DIR=/data/uploads PORT=8000

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY start.sh ./start.sh
RUN useradd --create-home appuser && mkdir -p /data && chown appuser /data && chmod +x start.sh

# start.sh runs as root only long enough to hand the mounted disk (/data) to appuser, then drops to appuser.
EXPOSE 8000
HEALTHCHECK CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health')"
CMD ["./start.sh"]
