FROM python:3.12-slim
WORKDIR /app
COPY --chmod=0644 niu.py /app/niu.py
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 NIU_ROOT=/state
USER 1000:1000
# Compile without importing or writing bytecode; verifies the final non-root user can read it.
RUN python -c "with open('/app/niu.py', 'rb') as f: compile(f.read(), '/app/niu.py', 'exec')"
CMD ["python", "/app/niu.py", "run"]
