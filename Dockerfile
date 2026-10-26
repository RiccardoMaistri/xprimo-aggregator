# Minimal Dockerfile for xPrimo Aggregator
FROM python:3.12-alpine

# Install runtime deps only (no build tools needed for pure-Python wheels)
RUN apk add --no-cache \
    tzdata \
    ca-certificates

# Set timezone to Rome (matches app logic)
ENV TZ=Europe/Rome

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application
COPY app.py .

# Non-root user
RUN adduser -D -u 1000 appuser && mkdir -p /app/data && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

# Run with gunicorn for production (or python directly for simplicity)
# Using python directly since it's a simple single-threaded server
CMD ["python", "app.py", "8080"]