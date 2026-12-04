import os
import socket
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "postgresql://postgres@localhost:5432/promo")
    replica_id: str = os.getenv("REPLICA_ID", socket.gethostname())
    # How often each replica looks for newly published rule sets.
    poll_interval_ms: int = int(os.getenv("POLL_INTERVAL_MS", "250"))
    # A published version becomes active this long after publish, so every
    # replica has already loaded and compiled it -> all switch at the same instant.
    activation_delay_ms: int = int(os.getenv("ACTIVATION_DELAY_MS", "1500"))
    # How long a pending order holds a once-per-N-days offer before it lapses.
    order_hold_minutes: int = int(os.getenv("ORDER_HOLD_MINUTES", "15"))
    # Deterministic safety limit for the best-price search.
    node_budget: int = int(os.getenv("NODE_BUDGET", "3000"))
    pool_size: int = int(os.getenv("DB_POOL_SIZE", "10"))
    # Required for publish, drafts and simulation (header X-Admin-Key).
    # Unset -> those endpoints are disabled (503), never open.
    admin_api_key: str = os.getenv("ADMIN_API_KEY", "")
    # Quotes older than this many whole months are dropped (orders keep their own copy).
    quote_retention_months: int = int(os.getenv("QUOTE_RETENTION_MONTHS", "13"))


settings = Settings()
