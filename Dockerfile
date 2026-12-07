FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

RUN pip install --no-cache-dir openpyxl==3.1.5 \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data && chown app /data

WORKDIR /app
COPY sync_users.py list_users.py zaptec_billing.py webapp.py debiteringsmall.xlsx ./
COPY web/ web/

USER 10001
EXPOSE 8000
VOLUME ["/data"]
CMD ["python", "webapp.py", "--host", "0.0.0.0", "--port", "8000"]
