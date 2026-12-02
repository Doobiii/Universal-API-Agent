from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import PlainTextResponse

from app.deps import verify_api_key
from app.models import Item

router = APIRouter(dependencies=[Depends(verify_api_key)])


@router.get("/")
def list_items(tag: list[str] = None) -> list[Item]:
    return []


@router.post("/", status_code=201, response_model=Item)
def create_item(item: Item):
    return item


@router.api_route("/{item_id}", methods=["GET", "HEAD"], operation_id="fetch_item")
def get_item(item_id: str) -> Item:
    raise NotImplementedError


@router.post("/upload")
async def upload(file: UploadFile, description: Annotated[str, Form()] = "", thumbs: list[bytes] = File(default=[])):
    return {"name": file.filename}


@router.get("/files/{file_path:path}", response_class=PlainTextResponse)
def read_file(file_path: str):
    return file_path


@router.get("/internal", include_in_schema=False)
def internal():
    return {}
