import os
from dotenv import load_dotenv
import httpx
from fastapi import FastAPI, Request, Response

load_dotenv()

app = FastAPI()

# -------------------------------------------------------------------
# Configuration & Credentials (Loaded from .env)
# -------------------------------------------------------------------
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "my_flyer_bot_token")
PAGE_ACCESS_TOKEN = os.getenv("PAGE_ACCESS_TOKEN", "").strip()
BOT_ACCOUNT_ID = os.getenv("BOT_ACCOUNT_ID", "17841470369222547")
# -------------------------------------------------------------------


async def send_instagram_message(recipient_id: str, text: str):
    url = "https://graph.instagram.com/v21.0/me/messages"
    params = {"access_token": PAGE_ACCESS_TOKEN}
    payload = {"recipient": {"id": recipient_id}, "message": {"text": text}}

    async with httpx.AsyncClient(timeout=15) as http_client:
        try:
            response = await http_client.post(url, params=params, json=payload)
        except httpx.HTTPError as e:
            print(f"[ERROR] Send failed: {e}")
            return
        if response.status_code != 200:
            print(f"[ERROR] Send failed: {response.status_code} - {response.text}")
        else:
            print(f"---> [BOT] Reply successfully sent to {recipient_id}!\n")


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
async def handle_webhook(request: Request):
    data = await request.json()

    if data.get("object") != "instagram":
        return Response(content="Not an Instagram event", status_code=404)

    for entry in data.get("entry", []):
        for messaging in entry.get("messaging", []):
            if "message" not in messaging:
                continue

            message = messaging.get("message", {})
            if message.get("is_echo"):
                continue

            sender_id = messaging.get("sender", {}).get("id")
            if not sender_id or sender_id == BOT_ACCOUNT_ID:
                continue

            text_body = (message.get("text") or "").strip().lower()
            if text_body:
                await send_instagram_message(
                    sender_id, "Hi! Send me an event flyer and I'll read it for you."
                )

    return Response(content="EVENT_RECEIVED", status_code=200)
