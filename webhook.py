"""
Company announcement relay -- instant Telegram-to-Telegram translation.
Powered by Sarvam AI (purpose-built for Indian languages).
------------------------------------------------------------------------
The boss posts in English in one "source" channel. This webhook fires
the moment that happens, translates the message into Hindi, Urdu,
Nepali, Bengali, and Tamil, and posts each version to its own dedicated
channel -- instantly, no polling.

Uses Sarvam's sarvam-translate:v1 model, which covers all 22 scheduled
Indian languages (mayura:v1 does NOT support Nepali or Urdu).

Required environment variables:
  TELEGRAM_BOT_TOKEN     - token for THIS dedicated bot (from @BotFather)
  SOURCE_CHANNEL_ID      - the boss's channel ("@name" or numeric -100... ID)
  SARVAM_API_KEY         - your Sarvam API subscription key
  TELEGRAM_CHAT_ID_HI    - Hindi channel
  TELEGRAM_CHAT_ID_UR    - Urdu channel
  TELEGRAM_CHAT_ID_NE    - Nepali channel
  TELEGRAM_CHAT_ID_BN    - Bengali channel
  TELEGRAM_CHAT_ID_TA    - Tamil channel
"""

import json
import os
import sys
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

SARVAM_URL = "https://api.sarvam.ai/translate"
SARVAM_MODEL = "sarvam-translate:v1"  # covers all 22 languages incl. Nepali + Urdu
SOURCE_LANG = "en-IN"
MAX_CHARS = 1900  # Sarvam caps at 2000 per request; leave a little headroom

# Sarvam's documented language codes -- no guessing needed.
TARGET_LANGS = {
    "hi": "hi-IN",  # Hindi
    "ur": "ur-IN",  # Urdu
    "ne": "ne-IN",  # Nepali
    "bn": "bn-IN",  # Bengali
    "ta": "ta-IN",  # Tamil
}

# How many recent update_ids to remember for duplicate detection.
SEEN_LIMIT = 500


def target_channels() -> dict:
    return {
        "hi": os.environ["TELEGRAM_CHAT_ID_HI"],
        "ur": os.environ["TELEGRAM_CHAT_ID_UR"],
        "ne": os.environ["TELEGRAM_CHAT_ID_NE"],
        "bn": os.environ["TELEGRAM_CHAT_ID_BN"],
        "ta": os.environ["TELEGRAM_CHAT_ID_TA"],
    }


def _chunk(text: str, size: int = MAX_CHARS) -> list[str]:
    """Split long text on paragraph boundaries where possible, so each
    piece fits under Sarvam's per-request character limit."""
    if len(text) <= size:
        return [text]
    chunks, current = [], ""
    for para in text.split("\n"):
        if len(current) + len(para) + 1 <= size:
            current = f"{current}\n{para}" if current else para
        else:
            if current:
                chunks.append(current)
            while len(para) > size:  # a single giant paragraph -- hard split
                chunks.append(para[:size])
                para = para[size:]
            current = para
    if current:
        chunks.append(current)
    return chunks


def translate(text: str, lang_key: str) -> str:
    """Translate English text into the given language via Sarvam."""
    target = TARGET_LANGS[lang_key]
    pieces = []
    for chunk in _chunk(text):
        resp = requests.post(
            SARVAM_URL,
            headers={
                "api-subscription-key": os.environ["SARVAM_API_KEY"],
                "Content-Type": "application/json",
            },
            json={
                "input": chunk,
                "source_language_code": SOURCE_LANG,
                "target_language_code": target,
                "model": SARVAM_MODEL,
                "mode": "formal",
            },
            timeout=30,
        )
        resp.raise_for_status()
        pieces.append(resp.json()["translated_text"])
    return "\n".join(pieces)


def tg_call(method: str, payload: dict) -> dict:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=15
    )
    resp.raise_for_status()
    return resp.json()


def extract_media(post: dict) -> list[dict]:
    """Telegram file_ids work across chats for the same bot -- no need
    to fetch a public URL, just reuse the file_id directly."""
    media = []
    if "photo" in post:
        largest = post["photo"][-1]  # last entry = highest resolution
        media.append({"type": "photo", "file_id": largest["file_id"]})
    if "video" in post:
        media.append({"type": "video", "file_id": post["video"]["file_id"]})
    return media


def send_to_channel(chat_id: str, text: str, media: list[dict]) -> None:
    if media and len(text) <= 1024:
        first, rest = media[0], media[1:]
        method = "sendVideo" if first["type"] == "video" else "sendPhoto"
        field = "video" if first["type"] == "video" else "photo"
        try:
            tg_call(method, {"chat_id": chat_id, field: first["file_id"], "caption": text})
        except Exception as e:
            print(f"Primary media send failed, falling back to text: {e}", file=sys.stderr)
            tg_call("sendMessage", {"chat_id": chat_id, "text": text[:4096]})
        for item in rest:
            m = "sendVideo" if item["type"] == "video" else "sendPhoto"
            f = "video" if item["type"] == "video" else "photo"
            try:
                tg_call(m, {"chat_id": chat_id, f: item["file_id"]})
            except Exception as e:
                print(f"Extra media failed, skipping: {e}", file=sys.stderr)
    else:
        tg_call("sendMessage", {"chat_id": chat_id, "text": text[:4096]})
        for item in media:
            m = "sendVideo" if item["type"] == "video" else "sendPhoto"
            f = "video" if item["type"] == "video" else "photo"
            try:
                tg_call(m, {"chat_id": chat_id, f: item["file_id"]})
            except Exception as e:
                print(f"Extra media failed, skipping: {e}", file=sys.stderr)


# ---------------------------------------------------------------------
# Duplicate suppression
#
# Telegram resends an update when it doesn't receive a prompt 200 OK.
# Before this guard existed, a slow reply made Telegram retry and every
# channel received the same announcement twice. Remembering the recent
# update_ids means a retry is recognised and dropped.
# ---------------------------------------------------------------------

_seen_updates: "OrderedDict[int, bool]" = OrderedDict()
_seen_lock = threading.Lock()


def already_handled(update_id) -> bool:
    """Return True if this update_id has been processed already."""
    if update_id is None:
        return False
    with _seen_lock:
        if update_id in _seen_updates:
            return True
        _seen_updates[update_id] = True
        while len(_seen_updates) > SEEN_LIMIT:
            _seen_updates.popitem(last=False)  # drop the oldest
    return False


def process_update(update: dict) -> None:
    post = update.get("channel_post")
    if not post:
        return  # not a channel post (e.g. a private DM to the bot) -- ignore

    posted_in = str(post["chat"]["id"])
    source = os.environ["SOURCE_CHANNEL_ID"].lstrip("@")
    if posted_in != source and posted_in != f"@{source}":
        return  # a post from some other channel this bot admins -- ignore

    text = post.get("text") or post.get("caption") or ""
    if not text.strip():
        return  # nothing to translate (e.g. a sticker with no caption)

    media = extract_media(post)
    channels = target_channels()
    print(f"relaying announcement ({len(text)} chars) to {len(channels)} channels")

    for lang_key, chat_id in channels.items():
        try:
            translated = translate(text, lang_key)
        except Exception as e:
            print(f"Sarvam translation to {lang_key} failed: {e}", file=sys.stderr)
            translated = text  # fall back to the original rather than dropping it
        try:
            send_to_channel(chat_id, translated, media)
            print(f"posted to {lang_key} channel")
        except Exception as e:
            print(f"Send to {lang_key} channel failed: {e}", file=sys.stderr)

    print("relay complete")


def run_update(update: dict) -> None:
    """Wrapper so a crash in a worker thread is logged, not swallowed."""
    try:
        process_update(update)
    except Exception as e:
        print(f"webhook error: {e}", file=sys.stderr)


class Handler(BaseHTTPRequestHandler):
    def _ack(self) -> None:
        """Reply 200 straight away so Telegram never retries.

        Translating five languages takes far longer than Telegram is
        willing to wait. Answering first and working afterwards is what
        stops duplicate announcements.
        """
        body = b'{"ok":true}'
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client hung up early; the work still goes ahead

    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        body = self.rfile.read(length)

        self._ack()

        try:
            update = json.loads(body)
        except Exception as e:
            print(f"bad webhook payload: {e}", file=sys.stderr)
            return

        update_id = update.get("update_id")
        if already_handled(update_id):
            print(f"duplicate update {update_id} ignored")
            return

        threading.Thread(target=run_update, args=(update,), daemon=True).start()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Company relay webhook is running.")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"Company relay listening on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
