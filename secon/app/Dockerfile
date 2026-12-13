# SECON test application: detector replica, camera emitter and edge N6 agent.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 iptables conntrack ethtool \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir opencv-python-headless==4.10.0.84 numpy==2.1.3
WORKDIR /app
COPY *.py /app/
ENV PYTHONUNBUFFERED=1
