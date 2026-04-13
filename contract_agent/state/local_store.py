import json
import os
from datetime import datetime

STORE_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "local_data")


class LocalStore:
    """JSON file-based storage for local development."""

    def __init__(self):
        os.makedirs(STORE_DIR, exist_ok=True)

    def _serialize_content(self, content):
        """Convert SDK content blocks or strings to JSON-serializable format."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            converted = []
            for block in content:
                if hasattr(block, "to_dict"):
                    converted.append(block.to_dict())
                elif isinstance(block, dict):
                    converted.append(block)
                else:
                    converted.append({"type": "text", "text": str(block)})
            return converted
        return str(content)

    def save_session(self, session_id: str, messages: list):
        path = os.path.join(STORE_DIR, f"session_{session_id}.json")
        # Strip empty messages before persisting to prevent corrupt sessions
        # that cause Anthropic API 400 errors on replay.
        messages = [m for m in messages if m.get("content") not in ("", None, [])]
        clean = []
        for msg in messages:
            clean.append({
                "role": msg["role"],
                "content": self._serialize_content(msg.get("content", ""))
            })
        with open(path, "w", encoding="utf-8") as f:
            json.dump({
                "session_id": session_id,
                "messages": clean,
                "updated": datetime.now().isoformat()
            }, f, ensure_ascii=False, indent=2)

    def load_session(self, session_id: str) -> list:
        path = os.path.join(STORE_DIR, f"session_{session_id}.json")
        if not os.path.exists(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("messages", [])
        except (json.JSONDecodeError, KeyError):
            return []

    def append_audit(self, session_id: str, record: dict):
        """Append an Art.50 audit record to the session's audit log."""
        path = os.path.join(STORE_DIR, f"audit_{session_id}.json")
        entries = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    entries = json.load(f)
            except (json.JSONDecodeError, TypeError):
                entries = []
        entries.append(record)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=2)
