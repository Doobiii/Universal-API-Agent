from fastapi import APIRouter, BackgroundTasks, Request

from ..models import Message

router = APIRouter(prefix="/manage", tags=["admin"])
reports = APIRouter(prefix="/reports", tags=["reports"])


@reports.get("/daily")
def daily_report() -> dict[str, int]:
    return {}


@router.get("/stats", response_model=None)
def stats(request: Request):
    return {}


@router.post("/broadcast", responses={202: {"description": "Accepted"}})
def broadcast(msg: Message, background_tasks: BackgroundTasks) -> Message:
    return msg


router.include_router(reports)
