from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI
from app.api.ws import router as ws_router

app = FastAPI(title="Image Hub (WebSocket Only)")

app.include_router(ws_router)