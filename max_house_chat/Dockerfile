FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir maxapi-python==2.5.0 paho-mqtt==2.2.0 tzdata

COPY bridge.py rules.json /app/

CMD ["python", "-I", "/app/bridge.py"]
