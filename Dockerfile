FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN sed '/^# tests/,$d' requirements.txt > run.txt && pip install --no-cache-dir -r run.txt
COPY setter ./setter
RUN useradd -m app && mkdir data && chown app data
USER app
EXPOSE 8010
HEALTHCHECK CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8010/healthz', timeout=4)"
CMD ["uvicorn", "setter.service:create_app", "--factory", "--host", "0.0.0.0", "--port", "8010"]
