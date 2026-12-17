# Talky.ai Backend - Production Dockerfile
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Refresh inherited libraries and account tools from the Debian security archive.
RUN apt-get update && apt-get install -y \
    gcc \
    g++ \
    curl \
    libpcre2-8-0 \
    libssl3t64 \
    libzstd1 \
    login.defs \
    openssl \
    openssl-provider-legacy \
    passwd \
    zlib1g \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt requirements.lock ./

# Install Python dependencies.  The base image's setuptools vendor bundle is
# part of the final runtime filesystem, so pin the patched bundle explicitly:
# setuptools 83 vendors jaraco.context 6.1.0 and wheel 0.46.3.
RUN python -m pip install --no-cache-dir --upgrade "setuptools==83.0.0" \
    && python -m pip install --no-cache-dir -r requirements.txt -c requirements.lock \
    && python -m pip check

# Copy application code
COPY . .

# Create non-root user
RUN useradd -m -u 1000 talky && \
    chown -R talky:talky /app

# Switch to non-root user
USER talky

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run the application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws", "websockets", "--ws-ping-interval", "30", "--ws-ping-timeout", "5"]
