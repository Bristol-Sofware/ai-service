"""
Shared httpx.AsyncClient for all OpenAI API calls.

A single persistent client with connection pooling avoids the TCP/TLS
handshake overhead (~30-50 ms) on every STT, LLM, and TTS request.
Call startup() in the FastAPI lifespan and shutdown() on exit.
"""
import httpx
import structlog

logger = structlog.get_logger()

_client: httpx.AsyncClient | None = None


def get_client() -> httpx.AsyncClient:
    if _client is None:
        raise RuntimeError("OpenAI HTTP client not initialised — call startup() first")
    return _client


async def startup(api_key: str, max_connections: int = 200, keepalive: int = 50) -> None:
    global _client
    _client = httpx.AsyncClient(
        base_url="https://api.openai.com",
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "IVR-Agent/2.0",
        },
        timeout=httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0),
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=keepalive,
            keepalive_expiry=30.0,
        ),
    )
    logger.info("openai_client.started", max_connections=max_connections)


async def shutdown() -> None:
    global _client
    if _client:
        await _client.aclose()
        _client = None
    logger.info("openai_client.closed")
