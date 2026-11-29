"""Site chatbots (design 2026-11-29): a chat box for any website, answering from its crawled pages on the owner's pass."""
from __future__ import annotations

MAX_BOTS = 3
CAP_PCT_DEFAULT = 30
DAILY_CAP_DEFAULT = 300
CONTENT_CAP_TOKENS = 50_000
RETENTION_DAYS = 30


class ChatbotError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status
