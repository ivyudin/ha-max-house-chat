ARG BUILD_FROM
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir --only-binary=:all: maxapi-python==2.5.0 paho-mqtt==2.2.0 tzdata

COPY bridge.py rules.json /app/

CMD ["python3", "-I", "/app/bridge.py"]
