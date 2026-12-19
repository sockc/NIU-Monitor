FROM python:3.12-slim
WORKDIR /app
COPY niu.py /app/niu.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 NIU_ROOT=/state
USER 1000:1000
CMD ["python", "/app/niu.py", "run"]
