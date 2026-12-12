FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PARTSBIN_DATA_DIR=/data

# Label font with Ω/µ/± glyphs (see app/supvan.py).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd --uid 1000 --create-home partsbin && mkdir -p /data && chown partsbin /data
USER partsbin
VOLUME /data
EXPOSE 8000

# Git revision shown in the app (set by deploy/deploy.sh); last so it does not invalidate earlier layers.
ARG REVISION=dev
ENV PARTSBIN_REVISION=$REVISION

HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/meta')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
