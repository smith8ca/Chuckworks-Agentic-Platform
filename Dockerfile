# One image for every CAP service.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 CAP_BIND=0.0.0.0
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY caplib ./caplib
COPY services ./services
COPY data ./data
EXPOSE 8100-8106
