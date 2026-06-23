# Use an official Python runtime as a parent image
FROM python:3.11-slim

# Set the working directory in the container
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user for Hugging Face safety
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH
WORKDIR $HOME/app

# Copy requirement files and install
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir --user -r requirements.txt

# Copy the rest of the application
COPY --chown=user . .

# Ensure data and logs directories exist with correct permissions
RUN mkdir -p data logs && chmod -R 777 data logs

# Force the port to 7860 (Hugging Face default)
ENV DASHBOARD_PORT=7860
ENV PYTHONUNBUFFERED=1

# Run main.py
CMD ["python", "main.py"]


