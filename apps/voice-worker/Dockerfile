# Abhee Vaani V2 - Voice Worker
# Buildable stub - Phase 0

FROM python:3.11-slim

WORKDIR /app

# Install uv for dependency management
RUN pip install uv

# Copy project files
COPY apps/voice-worker/pyproject.toml apps/voice-worker/
COPY core/ core/

# Install dependencies
WORKDIR /app/apps/voice-worker
RUN uv pip install --system -e .

# Create minimal stub entrypoint
RUN echo 'import asyncio\n\
import signal\n\
\n\
async def main():\n\
    print("Voice worker stub - Phase 0")\n\
    print("Waiting for shutdown signal...")\n\
    stop_event = asyncio.Event()\n\
    loop = asyncio.get_event_loop()\n\
    loop.add_signal_handler(signal.SIGTERM, stop_event.set)\n\
    loop.add_signal_handler(signal.SIGINT, stop_event.set)\n\
    await stop_event.wait()\n\
    print("Shutting down...")\n\
\n\
if __name__ == "__main__":\n\
    asyncio.run(main())\n\
' > main.py

CMD ["python", "main.py"]
