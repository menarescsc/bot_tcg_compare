"""Test bootstrap: make the repo importable and give bot.py safe env values."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# bot.py builds an OpenAI client at import time; give it harmless values so the
# module can be imported without touching the real credentials.
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("OPENROUTER_BASE_URL", "https://openrouter.invalid/api/v1")
os.environ.setdefault("TELEGRAM_TOKEN", "test-token")
# Every test must be hermetic: TCGmatch is driven through fakes, never the
# network. The empty value also blocks load_dotenv() from pulling a real key
# out of a developer's .env (python-dotenv never overrides existing vars).
os.environ["TCGMATCH_API_KEY"] = ""
os.environ.pop("TCGMATCH_ADMIN_USER_IDS", None)
