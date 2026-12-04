FROM python:3.13-slim-trixie AS dependencies
WORKDIR /app
COPY requirements.txt ./
RUN python -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check \
      --only-binary=:all: --require-hashes -r requirements.txt

FROM python:3.13-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RAGHUB_DATABASE=/data/hub.sqlite3
WORKDIR /app
RUN groupadd --gid 10001 raghub && \
    useradd --uid 10001 --gid raghub --no-create-home raghub && \
    install -d -o raghub -g raghub /data

COPY --from=dependencies /opt/venv /opt/venv
COPY raghub ./raghub
COPY documents/test-import/*.docx documents/test-import/*.pdf ./documents/test-import/
USER raghub
EXPOSE 8000
CMD ["/opt/venv/bin/python", "-m", "uvicorn", "raghub.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
