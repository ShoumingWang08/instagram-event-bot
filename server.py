import os
import json
import re
import sqlite3
from collections import OrderedDict
from datetime import date, datetime
from typing import Optional
from dotenv import load_dotenv
import httpx
from fastapi import FastAPI, Request, Response, BackgroundTasks
import google.generativeai as genai

load_dotenv()

app = FastAPI()

# -------------------------------------------------------------------
# Configuration & Credentials (Loaded from .env)
# -------------------------------------------------------------------
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "my_flyer_bot_token")
PAGE_ACCESS_TOKEN = os.getenv("PAGE_ACCESS_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
BOT_ACCOUNT_ID = os.getenv("BOT_ACCOUNT_ID", "17841470369222547")
DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calendar.db")

PROCESSED_MIDS: "OrderedDict[str, None]" = OrderedDict()
MAX_PROCESSED_MIDS = 1000
# -------------------------------------------------------------------

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-flash-lite-latest")


def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                event_name TEXT,
                event_date TEXT,
                event_time TEXT,
                location TEXT,
                summary TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """
        )
        conn.commit()


init_db()


def event_date_sort_key(event_date: Optional[str], event_id: int) -> tuple[int, date, int]:
    date_text = (event_date or "").strip()
    date_text = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", date_text, flags=re.IGNORECASE)
    date_text = re.sub(
        r"^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s*",
        "",
        date_text,
        flags=re.IGNORECASE,
    )

    date_formats = (
        "%B %d, %Y",
        "%b %d, %Y",
        "%B %d %Y",
        "%b %d %Y",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%Y-%m-%d",
    )
    for date_format in date_formats:
        try:
            return (0, datetime.strptime(date_text, date_format).date(), event_id)
        except ValueError:
            continue

    today = date.today()
    for year in range(today.year, today.year + 9):
        for date_format in ("%B %d %Y", "%b %d %Y"):
            try:
                parsed_date = datetime.strptime(f"{date_text} {year}", date_format).date()
                if parsed_date >= today:
                    return (0, parsed_date, event_id)
            except ValueError:
                continue

    return (1, date.max, event_id)


def save_event(user_id: str, event_data: dict):
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO events (user_id, event_name, event_date, event_time, location, summary)
            VALUES (?, ?, ?, ?, ?, ?)
        """,
            (
                user_id,
                event_data.get("event_name", "Untitled Event"),
                event_data.get("event_date", "Not specified"),
                event_data.get("event_time", "Not specified"),
                event_data.get("location", "Not specified"),
                event_data.get("summary", ""),
            ),
        )
        conn.commit()


def get_user_schedule(user_id: str) -> str:
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, event_name, event_date, event_time, location
            FROM events
            WHERE user_id = ?
            ORDER BY id ASC
        """,
            (user_id,),
        )
        rows = cursor.fetchall()

    if not rows:
        return "Your schedule is empty! Send me an event flyer or shared post to add one."

    rows.sort(key=lambda row: event_date_sort_key(row[2], row[0]))
    schedule_lines = ["YOUR SAVED EVENTS SCHEDULE:"]
    for idx, (event_id, name, event_date, event_time, loc) in enumerate(rows, start=1):
        display_name = (name or "Untitled Event").strip()
        schedule_lines.append(
            f"\n{idx}.\n\n"
            f"{display_name}\n"
            f"{event_date}\n"
            f"{event_time}\n"
            f"{loc}"
        )

    schedule_lines.append(
        "\n\n--------------------\n\n"
        "Tips:\n"
        "- Type 'delete <#>' to remove an item (e.g. 'delete 1')\n"
        "- Type 'clear' to reset all"
    )
    return "\n".join(schedule_lines)


def delete_user_event_by_index(user_id: str, index: int) -> str:
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, event_name, event_date
            FROM events
            WHERE user_id = ?
            ORDER BY id ASC
        """,
            (user_id,),
        )
        rows = cursor.fetchall()
        rows.sort(key=lambda row: event_date_sort_key(row[2], row[0]))

        if index < 1 or index > len(rows):
            return f"❌ Invalid event number. You have {len(rows)} event(s) saved. Type 'schedule' to check."

        target_id, target_name, _ = rows[index - 1]
        cursor.execute("DELETE FROM events WHERE id = ? AND user_id = ?", (target_id, user_id))
        conn.commit()

    return f"🗑️ Removed #{index} ({target_name}) from your schedule!"


def clear_user_schedule(user_id: str) -> str:
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM events WHERE user_id = ?", (user_id,))
        conn.commit()
    return "🗑️ Your calendar schedule has been cleared!"


async def parse_flyer(image_url: str, caption_text: Optional[str] = None) -> Optional[dict]:
    if not image_url or not image_url.startswith("http"):
        print(f"[ERROR] Invalid image URL: {image_url}")
        return None

    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as http_client:
            image_resp = await http_client.get(image_url)
    except httpx.HTTPError as e:
        print(f"[ERROR] Could not download image: {e}")
        return None
    if image_resp.status_code != 200:
        print(f"[ERROR] Could not download image: {image_resp.status_code}")
        return None
    image_bytes = image_resp.content
    mime_type = image_resp.headers.get("content-type", "").split(";")[0].strip()
    if not mime_type.startswith("image/"):
        mime_type = "image/jpeg"

    prompt = (
        "Extract event details from this flyer. Return ONLY valid raw JSON with no Markdown fences: "
        "{"
        '"event_name": "...", '
        '"event_date": "e.g. Wednesday, Oct 14th", '
        '"event_time": "e.g. 9:00 PM", '
        '"location": "e.g. Livingston MPR", '
        '"summary": "Short 1 sentence summary"'
        "}. "
        "If any detail is missing, write 'Not specified'."
    )
    if caption_text:
        prompt += f"\nPost caption text:\n{caption_text}"

    try:
        response = await model.generate_content_async(
            [{"mime_type": mime_type, "data": image_bytes}, prompt]
        )
        raw_text = response.text.strip()
        if raw_text.startswith("```"):
            raw_text = raw_text.split("\n", 1)[-1].rsplit("\n", 1)[0].strip()
        event_data = json.loads(raw_text)
        if not isinstance(event_data, dict):
            print(f"[ERROR] Gemini returned non-object JSON: {raw_text[:200]}")
            return None
        return {key: str(value) for key, value in event_data.items() if value is not None}
    except Exception as e:
        print(f"[ERROR] Gemini extraction failed: {e}")
        return None


async def send_instagram_message(recipient_id: str, text: str):
    url = "https://graph.instagram.com/v21.0/me/messages"
    params = {"access_token": PAGE_ACCESS_TOKEN}
    chunk_size = 900
    chunks = [text[i:i + chunk_size] for i in range(0, len(text), chunk_size)]

    async with httpx.AsyncClient(timeout=15) as http_client:
        for chunk in chunks:
            payload = {"recipient": {"id": recipient_id}, "message": {"text": chunk}}
            try:
                response = await http_client.post(url, params=params, json=payload)
            except httpx.HTTPError as e:
                print(f"[ERROR] Send failed: {e}")
                return
            if response.status_code != 200:
                print(f"[ERROR] Send failed: {response.status_code} - {response.text}")
            else:
                print(f"---> [BOT] Reply successfully sent to {recipient_id}!\n")


async def process_flyer_task(sender_id: str, image_url: str, caption_text: Optional[str]):
    print(f"\n---> [BOT] Processing flyer in background for {sender_id}...")
    event_data = await parse_flyer(image_url, caption_text)

    if event_data:
        save_event(sender_id, event_data)
        event_name = event_data.get("event_name", "Untitled Event")
        event_loc = event_data.get("location", "Not specified")

        confirmation = (
            f"✅ {event_name} ({event_data.get('event_date')}, "
            f"{event_data.get('event_time')}, {event_loc}) added to database.\n\n"
            f"Type 'schedule' anytime to view your full list."
        )
        await send_instagram_message(sender_id, confirmation)
    else:
        await send_instagram_message(
            sender_id,
            "Could not parse event details from this flyer. Please try another image.",
        )


@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    if (
        params.get("hub.mode") == "subscribe"
        and params.get("hub.verify_token") == VERIFY_TOKEN
    ):
        print("\n Webhook handshake verified by Meta!")
        return Response(content=params.get("hub.challenge"), media_type="text/plain")
    return Response(content="Verification failed", status_code=403)


@app.post("/webhook")
async def handle_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()

    if data.get("object") != "instagram":
        return Response(content="Not an Instagram event", status_code=404)

    for entry in data.get("entry", []):
        for messaging in entry.get("messaging", []):
            if "message" not in messaging:
                continue

            message = messaging.get("message", {})
            mid = message.get("mid")

            if mid and mid in PROCESSED_MIDS:
                continue
            if mid:
                PROCESSED_MIDS[mid] = None
                if len(PROCESSED_MIDS) > MAX_PROCESSED_MIDS:
                    PROCESSED_MIDS.popitem(last=False)  # drop the oldest

            if message.get("is_echo"):
                continue

            sender_id = messaging.get("sender", {}).get("id")
            if not sender_id or sender_id == BOT_ACCOUNT_ID:
                continue

            raw_text = (message.get("text") or "").strip()
            text_body = raw_text.lower()
            attachments = message.get("attachments", [])
            image_url = None
            caption_text = None

            for attachment in attachments:
                att_type = attachment.get("type")
                payload = attachment.get("payload", {})

                if att_type == "image":
                    image_url = payload.get("url")
                    break
                elif att_type == "ig_story":
                    image_url = payload.get("story_media_url")
                    break
                elif att_type == "ig_post":
                    image_url = payload.get("url")
                    caption_text = payload.get("title")
                    break

            if image_url:
                background_tasks.add_task(process_flyer_task, sender_id, image_url, caption_text)

            elif text_body in ["schedule", "sched", "events", "list"]:
                schedule_text = get_user_schedule(sender_id)
                background_tasks.add_task(send_instagram_message, sender_id, schedule_text)

            elif text_body.startswith("delete ") or text_body.startswith("del "):
                parts = text_body.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    del_idx = int(parts[1])
                    result_msg = delete_user_event_by_index(sender_id, del_idx)
                    background_tasks.add_task(send_instagram_message, sender_id, result_msg)
                else:
                    background_tasks.add_task(
                        send_instagram_message, sender_id, "Usage: type 'delete 1' to remove event #1."
                    )

            elif text_body in ["clear", "reset"]:
                cleared_text = clear_user_schedule(sender_id)
                background_tasks.add_task(send_instagram_message, sender_id, cleared_text)

    return Response(content="EVENT_RECEIVED", status_code=200)
