FROM python:3.11-slim
WORKDIR /app
# Run as a non-root user (defense in depth; gunicorn binds 8080 > 1024)
RUN adduser --disabled-password --gecos "" --uid 10001 appuser
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY links.py .
COPY static/ static/
USER appuser
EXPOSE 8080
# Production WSGI server. Single worker keeps the in-process score cache and
# rate-limiter state coherent; threads give I/O concurrency for blob calls.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "--timeout", "120", "app:app"]
