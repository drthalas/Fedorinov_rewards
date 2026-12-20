FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ripgrep chromium fonts-liberation2 fonts-dejavu-core nodejs \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements.txt pytest==9.2.0 playwright==1.56.0
ENV HOME=/tmp/home PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UPDATE_CHECK_ENABLED=false \
    APP_INSTALL_DIR=/tmp/install APP_RUNTIME_DIR=/tmp/runtime REWARDS_DATA_DIR=/tmp/profile \
    REWARDS_DB_PATH=/tmp/profile/database/MyDatabase.sqlite REWARDS_AUDIT_LOG=/tmp/audit.log
WORKDIR /work
USER 10001:10001
