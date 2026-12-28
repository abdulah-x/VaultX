#!/usr/bin/env python3
"""
LLM Portfolio Q&A Advisor endpoint.

Stateless, single-turn: each request fetches a fresh snapshot of the user's
own holdings/trades/P&L (see services/ai/context.py) and asks Gemini
(via LangChain) to answer the question grounded in that context.
"""
import logging
import os

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from core.dependencies import enforce_rate_limit, get_db, require_not_guest
from core.errors import ExternalAPIError, RateLimitError, ValidationError
from core.redis_client import redis_client
from database import User
from services.ai.client import gemini_client, DISCLAIMER
from services.ai.context import build_portfolio_context

router = APIRouter()
logger = logging.getLogger(__name__)

# Every answer is a paid Gemini call, so each user gets a fixed hourly budget.
ADVISOR_MAX_PER_HOUR = 20
# Every answer costs the operator money. This is the most a day can cost,
# however many accounts ask.
ADVISOR_MAX_PER_DAY_ALL_USERS = max(1, int(os.getenv("ADVISOR_MAX_PER_DAY_ALL_USERS") or 1000))
ADVISOR_WINDOW_SECONDS = 3600


class ChatRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)


class ChatResponse(BaseModel):
    answer: str
    referenced_symbols: list[str]
    disclaimer: str


def _load_context(db, user_id: int):
    """Build the portfolio context, then give the connection back.

    Runs in a worker thread (price-history aggregation and pandas work). The
    session is closed before returning so that no database connection sits
    idle in a transaction for the seconds the Gemini call takes.
    """
    try:
        return build_portfolio_context(db, user_id)
    finally:
        db.close()


@router.post("/advisor/chat", response_model=ChatResponse)
async def chat(
    payload: ChatRequest,
    # The advisor is a paid feature and spends real Gemini quota per call, so
    # demo-mode sessions are refused here as well as in the guest middleware.
    current_user: User = Depends(require_not_guest),
    db=Depends(get_db),
):
    question = payload.question.strip()
    if not question:
        raise ValidationError("Question must not be empty")

    if not gemini_client.available:
        raise ExternalAPIError(
            "The portfolio advisor is not configured (missing GEMINI_API_KEY)."
        )

    # Read before the session is closed below; the handler needs nothing else
    # from the user row.
    user_id = current_user.id

    # The Redis client is synchronous: keep its round trip off the event loop.
    used = await run_in_threadpool(
        redis_client.incr_rate_counter, f"advisor:{user_id}", ADVISOR_WINDOW_SECONDS
    )
    if used > ADVISOR_MAX_PER_HOUR:
        raise RateLimitError(
            f"You have reached the advisor limit of {ADVISOR_MAX_PER_HOUR} questions per hour. "
            "Please try again later.",
            # Fixed window: the budget is back at most one window from now.
            retry_after=ADVISOR_WINDOW_SECONDS,
        )
    await run_in_threadpool(
        enforce_rate_limit, "advisor_all", "all", ADVISOR_MAX_PER_DAY_ALL_USERS, 86_400,
        "The advisor has answered as many questions as it can today. Please try again tomorrow.",
    )

    context, referenced_symbols = await run_in_threadpool(_load_context, db, user_id)

    try:
        answer = await gemini_client.generate(context=context, question=question)
    except Exception as e:
        # Log the real exception server-side only - returning it in `details`
        # would leak internal error text (SDK internals, stack traces) to API
        # consumers, who only need to know the advisor is unavailable.
        logger.error("Advisor generate() failed for user %s: %s", user_id, e)
        raise ExternalAPIError("The portfolio advisor is temporarily unavailable.")

    return ChatResponse(
        answer=answer,
        referenced_symbols=referenced_symbols,
        disclaimer=DISCLAIMER,
    )
