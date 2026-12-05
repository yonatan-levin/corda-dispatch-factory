# Dispatch stage 2: Python 3.12 standard library only, nothing to install.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    DATA_DIR=/data
WORKDIR /srv
COPY app/ /srv/app/
RUN mkdir -p /data
EXPOSE 8080
CMD ["python", "-m", "app.server"]
