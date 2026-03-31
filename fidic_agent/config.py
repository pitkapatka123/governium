import os
from datetime import datetime
from dotenv import load_dotenv

# Load .env from project root
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

RUNTIME = os.environ.get("RUNTIME", "local")
MAIN_MODEL = os.environ.get("MAIN_MODEL", "claude-opus-4-6")
CLASSIFIER_MODEL = os.environ.get("CLASSIFIER_MODEL", "claude-sonnet-4-20250514")
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

def today_iso():
    return datetime.now().date().isoformat()

def today_bg():
    return datetime.now().date().strftime("%d.%m.%Y")
