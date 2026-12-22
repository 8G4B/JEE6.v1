import os
from pathlib import Path


class BaseConfig:
    BASE_DIR = Path(__file__).parent.parent.parent

    DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

    DB_HOST = os.getenv("DB_HOST", "localhost")
    DB_PORT = int(os.getenv("DB_PORT", "3306"))
    DB_USER = os.getenv("DB_USER", "root")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "")
    DB_NAME = os.getenv("DB_NAME", "jee6_bot")

    DATABASE_URL = (
        f"mysql+mysqlconnector://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
        "?charset=utf8mb4&collation=utf8mb4_general_ci"
    )

    RIOT_API_KEY = os.getenv("RIOT_API_KEY")
    VLLM_BASE_URL = os.getenv("VLLM_BASE_URL", "http://127.0.0.1:10000/v1")
    VLLM_MODEL = os.getenv("VLLM_MODEL", "Qwen/Qwen2.5-7B-Instruct-AWQ")

    SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
    SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
    SPOTIFY_PLAYLIST_ID = [
        pid.strip()
        for pid in os.getenv("SPOTIFY_PLAYLIST_ID", "").split(",")
        if pid.strip()
    ]
    SPOTIFY_REFRESH_TOKEN = os.getenv("SPOTIFY_REFRESH_TOKEN")

    EXTERNAL_API_BASE_URL = os.getenv("FLOODING_API_BASE_URL", "")
    EXTERNAL_API_TIMEOUT = float(os.getenv("FLOODING_API_TIMEOUT", "10.0"))
    EXTERNAL_API_MAX_RETRIES = int(os.getenv("FLOODING_API_MAX_RETRIES", "3"))

    EXTERNAL_AUTH_TYPE = os.getenv("FLOODING_AUTH_TYPE", "bearer")

    API_GATEWAY_URL = os.getenv("API_GATEWAY_URL", "http://127.0.0.1:6974")
    FILTER_API_URL = os.getenv("FILTER_API_URL", "http://127.0.0.1:6975")

    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
    METRICS_HOST = os.getenv("METRICS_HOST", "127.0.0.1")
    METRICS_PORT = int(os.getenv("METRICS_PORT", "6976"))

    ENABLE_MANAGEMENT_COMMANDS = os.getenv("M", "True").lower() in ("true", "1", "yes")
    ENABLE_GAMBLING_COMMANDS = os.getenv("G", "True").lower() in ("true", "1", "yes")
    ENABLE_LANG_COMMANDS = os.getenv("L", "True").lower() in ("true", "1", "yes")

    PREFIX = "!"
