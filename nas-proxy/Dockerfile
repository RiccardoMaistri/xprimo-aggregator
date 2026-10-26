# Egress proxy for sites that block the server's IP (see README.md)
FROM alpine:3.20

RUN apk add --no-cache tinyproxy

CMD ["tinyproxy", "-d", "-c", "/etc/tinyproxy/tinyproxy.conf"]
