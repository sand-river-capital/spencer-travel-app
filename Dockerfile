FROM python:3.11-slim
WORKDIR /app
# Run as a non-root user (defense in depth; gunicorn binds 8080 > 1024)
RUN adduser --disabled-password --gecos "" --uid 10001 appuser
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY links.py .
COPY static/ static/
# links.py reads data/official_links.json at import/serve time. The v59 deploy
# broke because a new runtime dependency (links.py) was added to app.py but never
# copied into the image; this is the same class of failure, so copy the data dir.
COPY data/ data/
USER appuser
EXPOSE 8080
# Production WSGI server. Single worker keeps the in-process score cache and
# rate-limiter state coherent; threads give I/O concurrency for blob calls.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "--timeout", "120", "app:app"]
