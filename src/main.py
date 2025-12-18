from fastapi import FastAPI
from sqlalchemy import text
import time

from src.api.v1 import endpoints
from src.db.database import Base, engine
from src.db.Models import product_models as _product_models

app = FastAPI(title=" API", version="0.1.0")
app.include_router(endpoints.router, prefix="/api/v1")

@app.on_event("startup")
def on_startup():
    # ждём БД (на случай, если depends_on не сработал/не используется)
    for i in range(30):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            break
        except Exception:
            time.sleep(2)
    Base.metadata.create_all(bind=engine)
