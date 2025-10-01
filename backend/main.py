import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from database import engine

app = FastAPI(title="McKinsey Small Cap Screener")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"], allow_credentials=True)

from screener import router
app.include_router(router)

@app.on_event("startup")
def init_db():
    os.makedirs("data", exist_ok=True)
    with open("schema.sql") as f:
        statements = f.read().split(";")
    with engine.begin() as conn:
        for stmt in statements:
            stmt = stmt.strip()
            if stmt:
                conn.execute(text(stmt))

@app.get("/health")
def health():
    return {"status": "ok"}
