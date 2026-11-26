FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=5100

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
RUN useradd --system --uid 10001 appuser
USER appuser

EXPOSE 5100
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health')" || exit 1

# One worker so the in-memory dedupe cache sees every delivery; threads handle concurrency.
CMD ["sh", "-c", "gunicorn app.main:app --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 60 --access-logfile -"]
