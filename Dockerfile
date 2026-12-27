ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY examples ./examples
COPY evals ./evals

EXPOSE 8000
CMD ["uvicorn", "gametrace.api:app", "--host", "0.0.0.0", "--port", "8000"]
