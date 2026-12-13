# Energy Collector for the SECON testbed: same code as energy-collector/, dependencies pinned
# to the versions used for the reference tests (P1).
# Build context: repository root (see lab/central.compose.yaml).
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.168.0 uvicorn==0.56.0 pydantic==2.14.4 pymongo==4.20.3
COPY energy-collector/ .
CMD ["sh", "-c", "pip freeze > /tmp/pip-freeze.txt; exec uvicorn app:app --host 0.0.0.0 --port ${ENERGY_COLLECTOR_PORT:-8088}"]
