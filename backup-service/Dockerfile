FROM python:3.12-slim

WORKDIR /app
COPY app.py .

# Runs as jish's uid so backup files are owned by jish on the host.
USER 1000:1000

CMD ["python", "-u", "app.py"]
