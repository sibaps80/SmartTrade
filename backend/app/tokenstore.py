"""Keeps the Dhan login across container restarts, so recording resumes by itself when the backend starts.
The token is stored in the data volume (never in git), readable by the app's user only, and checked with Dhan before use.
Logging out removes it."""
import json
import os

from .config import DATA_DIR

PATH = os.path.join(DATA_DIR, "dhan_token.json")


def save(client_id: str, token: str):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"client_id": client_id, "token": token}, f)
    os.replace(tmp, PATH)


def load() -> dict | None:
    try:
        with open(PATH) as f:
            d = json.load(f)
        return d if d.get("client_id") and d.get("token") else None
    except (FileNotFoundError, ValueError):
        return None


def clear():
    try:
        os.remove(PATH)
    except FileNotFoundError:
        pass
