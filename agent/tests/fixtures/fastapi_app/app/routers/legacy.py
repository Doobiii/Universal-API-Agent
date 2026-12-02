from fastapi import APIRouter

router = APIRouter(prefix="/legacy")


@router.get("/ping")
def ping():
    return "pong"
