"""Entrega de imágenes guardadas, solo con URL firmada y vigente."""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from app.core.file_access import URL_TTL_SECONDS, is_valid_signature

router = APIRouter(tags=["Archivos"])


@router.get("/files/{folder}/{name}")
async def get_file(folder: str, name: str, exp: int = Query(...), sig: str = Query(...)):
    if not is_valid_signature(folder, name, exp, sig):
        raise HTTPException(status_code=403, detail="Enlace inválido o caducado")

    path = Path("uploads") / folder / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")

    return FileResponse(path, headers={"Cache-Control": f"private, max-age={URL_TTL_SECONDS}"})
