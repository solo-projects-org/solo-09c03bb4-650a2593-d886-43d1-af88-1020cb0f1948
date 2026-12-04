FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8000

WORKDIR /app

# System fonts are only needed to regenerate the bundled sample; the runtime
# app itself rasterizes user-supplied PNGs and needs no fonts.
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY sample ./sample

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# A single gunicorn worker is intentional: documents and jobs live in process
# memory, so multiple workers would each hold different state. Threads handle
# concurrent requests and background exports inside this one process.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "8", "--timeout", "300", "app.wsgi:app"]
