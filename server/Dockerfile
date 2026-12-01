FROM python:3.11-slim

WORKDIR /app

# Install system dependencies for lxml and mysqlclient
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    gcc \
    default-libmysqlclient-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Rootless container (mirrors pagepocket/services/*/Dockerfile). A FIXED
# uid/gid (10001) so the host-side bind mounts can be chowned to match:
#   ./storage                    → must be writable by 10001:10001
#   ../pagepocket/certs (ro)     → key/cert files must be readable by 10001
RUN groupadd --system --gid 10001 app && \
    useradd --system --uid 10001 --gid app --create-home app

# Copy application code (root-file-free image)
COPY --chown=app:app . .

# Storage directory owned by the runtime user (the bind mount in
# docker-compose.yml replaces it; the host dir needs the same ownership).
RUN mkdir -p /app/storage && chown app:app /app/storage

USER app

# Expose port
EXPOSE 8000

# Run the application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
