FROM python:3.12-slim
WORKDIR /app
COPY main.py /app/main.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MARKETS_DB_PATH=/data/markets.sqlite3
RUN pip install --no-cache-dir 'requests==2.32.5' && mkdir -p /data
CMD ["python", "-u", "main.py"]
