FROM python:3.11-slim
WORKDIR /app
# Run as a non-root user (defense in depth; gunicorn binds 8080 > 1024)
RUN adduser --disabled-password --gecos "" --uid 10001 appuser
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static/ static/
# app.py serves data/ as static paths (/data/...). The v59 deploy broke because a
# runtime dependency was added to app.py but never COPYed into the image; the data
# dir is now that dependency, so copy it explicitly. tests/docker_import_check.sh
# guards this by importing app inside the built image.
COPY data/ data/
USER appuser
EXPOSE 8080
# Production WSGI server. The app is now stateless (static file serving only), so
# there is no in-process cache to keep coherent; threads give I/O concurrency.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "2", "--threads", "8", "--timeout", "120", "app:app"]
