# Abhee Vaani V2 - Gateway API
# Buildable stub - Phase 0

FROM python:3.11-slim

WORKDIR /app

# Install uv for dependency management
RUN pip install uv

# Copy project files
COPY apps/gateway-api/pyproject.toml apps/gateway-api/
COPY core/ core/

# Install dependencies
WORKDIR /app/apps/gateway-api
RUN uv pip install --system -e .

# Create minimal stub entrypoint
RUN echo 'from fastapi import FastAPI\n\
app = FastAPI(title="Abhee Gateway API", version="0.1.0")\n\
\n\
@app.get("/health")\n\
async def health():\n\
    return {"status": "ok", "service": "gateway-api"}\n\
' > main.py

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
