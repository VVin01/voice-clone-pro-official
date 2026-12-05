FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends espeak-ng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY frontend /app/frontend
COPY app.py /app/app.py

ENV NARA_MODEL_DIR=/opt/nara-mini-v1 \
    NARA_SESSION_CACHE_SLOTS=4 \
    NARA_MAX_WORKERS=1 \
    NARA_INTRA_OP_THREADS=2 \
    NARA_INTER_OP_THREADS=1 \
    PYTHONUNBUFFERED=1

EXPOSE 18090

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "18090", "--workers", "1"]
