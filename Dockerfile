# Minimal Dockerfile for xPrimo Aggregator
FROM python:3.15-alpine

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

# Some clubs serve only their leaf certificate (missing intermediate / new roots):
# - primo.tennislevico.it -> ZeroSSL ECC DV CA 2 + Sectigo E46 root
# - ctpergine.prenotatennis.it -> Let's Encrypt YE1 + Root YE + ISRG Root X2
# Add them so strict clients (OpenSSL in the container) can build a trusted chain.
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