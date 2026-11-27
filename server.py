import hashlib
import os
import json
import re
import secrets
import sqlite3
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
import httpx
from fastapi import FastAPI, Request, Response, BackgroundTasks
from fastapi.responses import HTMLResponse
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
CALENDAR_EXPORT_TOKEN_TTL = timedelta(days=7)
EVENT_TIMEZONE = ZoneInfo(os.getenv("EVENT_TIMEZONE", "America/New_York"))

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
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS calendar_exports (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at TEXT NOT NULL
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
        "- Type 'calendar' to download all events for Google Calendar\n"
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


def escape_ical_text(value: Optional[str]) -> str:
    escaped = (value or "").replace("\\", "\\\\")
    escaped = escaped.replace("\r\n", "\n").replace("\r", "\n")
    escaped = escaped.replace("\n", "\\n")
    return escaped.replace(",", "\\,").replace(";", "\\;")


def fold_ical_line(line: str) -> str:
    folded_lines = []
    current_line = ""
    current_bytes = 0

    for character in line:
        character_bytes = len(character.encode("utf-8"))
        if current_bytes + character_bytes > 75:
            folded_lines.append(current_line)
            current_line = f" {character}"
            current_bytes = 1 + character_bytes
        else:
            current_line += character
            current_bytes += character_bytes

    folded_lines.append(current_line)
    return "\r\n".join(folded_lines)


def create_calendar_ics(user_id: str) -> tuple[str, int, int]:
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, event_name, event_date, event_time, location, summary
            FROM events
            WHERE user_id = ?
            ORDER BY id ASC
            """,
            (user_id,),
        )
        rows = cursor.fetchall()

    rows.sort(key=lambda row: event_date_sort_key(row[2], row[0]))
    generated_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    user_hash = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16]
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Instagram Flyer Bot//Saved Events//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Saved Events",
    ]
    included_count = 0

    for event_id, name, event_date, event_time, location, summary in rows:
        sort_key = event_date_sort_key(event_date, event_id)
        if sort_key[0] != 0:
            continue

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{event_id}-{user_hash}@instagram-flyer-bot",
                f"DTSTAMP:{generated_at}",
                f"SUMMARY:{escape_ical_text(name or 'Untitled Event')}",
                f"LOCATION:{escape_ical_text(location)}",
                f"DESCRIPTION:{escape_ical_text(summary)}",
            ]
        )
        start_time = None
        for time_format in ("%I:%M %p", "%I:%M%p", "%I %p", "%H:%M", "%H:%M:%S"):
            try:
                start_time = datetime.strptime(
                    (event_time or "").strip().upper(), time_format
                ).time()
                break
            except ValueError:
                continue

        if start_time:
            start = datetime.combine(sort_key[1], start_time).replace(
                tzinfo=EVENT_TIMEZONE
            )
            start = start.astimezone(timezone.utc)
            end = start + timedelta(hours=1)
            lines.extend(
                [
                    f"DTSTART:{start.strftime('%Y%m%dT%H%M%SZ')}",
                    f"DTEND:{end.strftime('%Y%m%dT%H%M%SZ')}",
                ]
            )
        else:
            lines.extend(
                [
                    f"DTSTART;VALUE=DATE:{sort_key[1].strftime('%Y%m%d')}",
                    f"DTEND;VALUE=DATE:{(sort_key[1] + timedelta(days=1)).strftime('%Y%m%d')}",
                ]
            )

        lines.append("END:VEVENT")
        included_count += 1

    lines.append("END:VCALENDAR")
    content = "\r\n".join(fold_ical_line(line) for line in lines) + "\r\n"
    return content, included_count, len(rows) - included_count


def create_calendar_export_link(user_id: str, base_url: str) -> str:
    _, included_count, skipped_count = create_calendar_ics(user_id)
    if included_count == 0:
        return "There are no saved events with usable dates to export."

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    expires_at = now + CALENDAR_EXPORT_TOKEN_TTL
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            "DELETE FROM calendar_exports WHERE expires_at <= ?",
            (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO calendar_exports (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (token_hash, user_id, expires_at.isoformat()),
        )
        conn.commit()

    link = f"{base_url.rstrip('/')}/calendar/{token}"
    message = (
        f"Open this page to download {included_count} saved event(s) "
        f"for Google Calendar:\n{link}\n\n"
        "Then import the downloaded file in Google Calendar under "
        "Settings > Import & export > Import. "
        "This download link expires in 7 days."
    )
    if skipped_count:
        message += (
            f"\n{skipped_count} event(s) were skipped because their dates "
            "could not be read."
        )
    return message


def get_calendar_export_user(token: str) -> Optional[str]:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT user_id, expires_at FROM calendar_exports WHERE token_hash = ?",
            (token_hash,),
        )
        row = cursor.fetchone()
    if row is None:
        return None

    try:
        expires_at = datetime.fromisoformat(row[1])
    except ValueError as error:
        print(f"[ERROR] Invalid calendar export expiration for token hash {token_hash}: {error}")
        return None

    if expires_at.tzinfo is None:
        print(f"[ERROR] Calendar export expiration has no timezone for token hash {token_hash}.")
        return None
    if expires_at <= datetime.now(timezone.utc):
        return None
    return row[0]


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


@app.get("/calendar/{token}")
async def calendar_export_page(token: str):
    if token.endswith(".ics"):
        return await download_calendar(token[:-4])

    user_id = get_calendar_export_user(token)
    if user_id is None:
        return HTMLResponse(
            content=(
                "<!doctype html><html><meta name='viewport' "
                "content='width=device-width, initial-scale=1'>"
                "<title>Calendar link expired</title>"
                "<body><h1>Calendar link expired</h1>"
                "<p>Return to Instagram and send 'calendar' to get a new link.</p>"
                "</body></html>"
            ),
            status_code=404,
        )

    _, included_count, _ = create_calendar_ics(user_id)
    if included_count == 0:
        return HTMLResponse(
            content=(
                "<!doctype html><html><meta name='viewport' "
                "content='width=device-width, initial-scale=1'>"
                "<title>No events to export</title>"
                "<body><h1>No events to export</h1>"
                "<p>There are no saved events with usable dates.</p>"
                "</body></html>"
            ),
            status_code=404,
        )

    return HTMLResponse(
        content=(
            "<!doctype html><html lang='en'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<meta charset='utf-8'>"
            "<title>Import saved events</title>"
            "<body style='font-family:system-ui,sans-serif;max-width:36rem;"
            "margin:3rem auto;padding:0 1rem;line-height:1.5'>"
            "<h1>Your saved events</h1>"
            f"<p>{included_count} event(s) are ready to import into Google Calendar.</p>"
            f"<p><a href='/calendar/{token}.ics' download='saved-events.ics' "
            "style='display:inline-block;padding:.8rem 1rem;background:#1967d2;"
            "color:white;border-radius:.4rem;text-decoration:none'>"
            "Download calendar file</a></p>"
            "<p>After downloading, open Google Calendar and choose "
            "<strong>Settings &gt; Import &amp; export &gt; Import</strong>, "
            "then select the downloaded .ics file.</p>"
            "<p>This link expires in 7 days.</p>"
            "</body></html>"
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@app.get("/calendar/{token}.ics")
async def download_calendar(token: str):
    user_id = get_calendar_export_user(token)
    if user_id is None:
        return Response(content="Calendar link is invalid or expired.", status_code=404)

    calendar_content, included_count, skipped_count = create_calendar_ics(user_id)
    if included_count == 0:
        return Response(
            content="No events with a usable date are available to export.",
            status_code=404,
        )
    if skipped_count:
        print(
            f"[INFO] Calendar export for user {user_id} skipped "
            f"{skipped_count} event(s) with unrecognized dates."
        )

    return Response(
        content=calendar_content,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="saved-events.ics"',
            "Cache-Control": "private, no-store",
        },
    )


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

            elif text_body == "calendar":
                calendar_message = create_calendar_export_link(
                    sender_id, str(request.base_url)
                )
                background_tasks.add_task(
                    send_instagram_message, sender_id, calendar_message
                )

            elif text_body in ["schedule", "shcuedle", "sched", "events", "list"]:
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
