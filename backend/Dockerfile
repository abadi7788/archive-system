FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client fonts-dejavu-core && rm -rf /var/lib/apt/lists/*
# Production uses a complete Python 3.12/Linux lock, not floating version ranges.
COPY requirements.lock build_dependencies.py ./
RUN python build_dependencies.py requirements.lock
COPY app ./app
RUN mkdir -p /data/archive && chmod 777 /data/archive
ARG SOURCE_REVISION=development
ENV APP_REVISION=$SOURCE_REVISION
LABEL org.opencontainers.image.revision=$SOURCE_REVISION
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-access-log"]
