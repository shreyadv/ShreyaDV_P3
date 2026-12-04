FROM python:3.13-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt requirements-dev.txt ./
# dev deps are small and let the same image run the tests and the harness
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY pytest.ini ./
COPY app ./app
COPY tests ./tests
COPY harness ./harness
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --retries=20 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health').status==200 else 1)"
# Prometheus multiprocess mode: every worker writes here, /metrics/prometheus aggregates.
ENV PROMETHEUS_MULTIPROC_DIR=/tmp/prom
CMD ["sh", "-c", "rm -rf \"${PROMETHEUS_MULTIPROC_DIR:?}\" && mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\" && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${WORKERS:-2} --log-level warning"]
