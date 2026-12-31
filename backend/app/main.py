from contextlib import asynccontextmanager
import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.discovery import router as discovery_router
from app.api.jobs import router as jobs_router
from app.config import get_settings
from app.payments.setup import configure_payments
from app.services.worker_pool import shutdown_worker_pool, start_worker_pool

logging.basicConfig(level=logging.INFO)

settings = get_settings()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    start_worker_pool(settings=get_settings())
    try:
        yield
    finally:
        shutdown_worker_pool(wait=True)


app = FastAPI(title=settings.app_name, version="0.2.0", lifespan=_lifespan)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled error on %s %s: %s", request.method, request.url.path, exc)
    logger.debug(traceback.format_exc())
    return JSONResponse(
        status_code=500,
        content={"detail": str(exc), "path": request.url.path},
    )


# Register payment middleware BEFORE CORSMiddleware. FastAPI/Starlette runs
# middleware in LIFO order, so CORSMiddleware must be outermost to attach
# Access-Control-Allow-Origin and expose PAYMENT-REQUIRED / PAYMENT-RESPONSE
# and complexity pricing headers on HTTP 402 responses too.
configure_payments(app)

origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "PAYMENT-REQUIRED",
        "PAYMENT-RESPONSE",
        "X-PAYMENT-RESPONSE",
        "WWW-Authenticate",
        "Payment-Receipt",
        "X-SvgBot-Complexity-Tier",
        "X-SvgBot-Complexity-Score",
        "X-SvgBot-Price-USD",
        "X-SvgBot-WebUI-Free-Remaining",
    ],
)

app.include_router(discovery_router)
app.include_router(jobs_router)
