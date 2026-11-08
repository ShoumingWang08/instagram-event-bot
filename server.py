import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response

load_dotenv()

app = FastAPI()

# -------------------------------------------------------------------
# Configuration & Credentials (Loaded from .env)
# -------------------------------------------------------------------
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "my_flyer_bot_token")
# -------------------------------------------------------------------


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
    print(f"[WEBHOOK] {data}")
    return Response(content="EVENT_RECEIVED", status_code=200)
