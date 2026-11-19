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

# primo.tennislevico.it serves only its leaf certificate (missing intermediate).
# Add the ZeroSSL ECC intermediate + its Sectigo E46 root so strict clients
# (OpenSSL in the container) can build a trusted chain. Other clubs are unaffected.
COPY certs/*.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates
# requests uses certifi by default; make it use the system store with the extra CAs.
ENV REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

# Copy application
COPY app.py .

# Non-root user
RUN adduser -D -u 1000 appuser && mkdir -p /app/data && chown -R appuser:appuser /app
USER appuser

EXPOSE 8080

# Run with gunicorn for production (or python directly for simplicity)
# Using python directly since it's a simple single-threaded server
CMD ["python", "app.py", "8080"]