import os
from dataclasses import dataclass, field


@dataclass
class Config:
    database_url: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL", "postgresql://cam:changeme@localhost:5432/cluster_access"
    ))
    host: str = field(default_factory=lambda: os.getenv("CAM_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.getenv("CAM_PORT", "8090")))
    admin_key: str = field(default_factory=lambda: os.getenv("ADMIN_KEY", "admin-changeme"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    cleanup_interval: int = 60
