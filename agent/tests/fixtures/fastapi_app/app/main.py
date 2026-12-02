from fastapi import Depends, FastAPI, WebSocket

from app.core.config import settings
from app.routers import admin_router, items, users

from . import deps

app = FastAPI(title=settings.PROJECT_NAME)

app.include_router(users.router, prefix=settings.API_V1_STR)
app.include_router(items.router, prefix=f"{settings.API_V1_STR}/items", tags=["items"])
app.include_router(items.router, prefix="/v0/items", tags=["legacy"])
app.include_router(admin_router, prefix="/admin", dependencies=[Depends(deps.get_current_admin)])


@app.get("/health", tags=["meta"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    await websocket.accept()


if settings.DEBUG:

    @app.get("/debug/config")
    def debug_config():
        return {"debug": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8001)
