FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.168.0 pydantic==2.14.4 hypercorn==0.17.3 "httpx[http2]==0.28.1"
COPY nef.py .
# h2c (prior knowledge) and HTTP/1.1 on the same port
CMD ["hypercorn", "nef:app", "--bind", "0.0.0.0:7777"]
