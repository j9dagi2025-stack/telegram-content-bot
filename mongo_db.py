from datetime import datetime, timezone
from pymongo import MongoClient
from config import MONGO_DB_NAME, MONGO_URI

_client = MongoClient(MONGO_URI)
db = _client[MONGO_DB_NAME]

users_col = db["users"]
content_items_col = db["content_items"]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
