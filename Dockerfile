FROM python:3.12-slim
WORKDIR /app
COPY region_latency_probe.py /app/region_latency_probe.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-u", "region_latency_probe.py"]
