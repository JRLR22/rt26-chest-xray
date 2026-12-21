"""URLs firmadas y con caducidad para las imágenes de uploads/.

Un <img src> no puede enviar la cabecera Authorization, así que los archivos no se
sirven por token sino con una firma HMAC de la ruta y la fecha de caducidad. Solo
emiten estas URLs los endpoints que ya comprobaron que el usuario puede ver el
estudio, de modo que una URL firmada equivale a un permiso de lectura temporal.
"""

import hashlib
import hmac
import re
import time

from config import settings

# uploads/dicom no está: los DICOM originales llevan datos del paciente y no se sirven
SERVED_FOLDERS  = {"xrays", "gradcam", "yolo", "segmentation"}
URL_TTL_SECONDS = 3600

# sin "/" ni nombres que empiecen por "." (evita "..")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")

# los registros antiguos guardaban la url completa de StaticFiles
_STORED_PREFIXES = (
    "uploads/",
    "http://localhost:8000/uploads/",
    "http://127.0.0.1:8000/uploads/",
)


def split_stored_path(stored: str | None) -> tuple[str, str] | None:
    """De la ruta guardada en la BD devuelve (carpeta, archivo), o None si no es servible."""
    if not stored:
        return None
    for prefix in _STORED_PREFIXES:
        if stored.startswith(prefix):
            stored = stored[len(prefix):]
            break
    else:
        return None
    folder, _, name = stored.partition("/")
    if folder not in SERVED_FOLDERS or not _SAFE_NAME.match(name):
        return None
    return folder, name


def _signature(folder: str, name: str, exp: int) -> str:
    message = f"files:{folder}/{name}:{exp}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def signed_url(stored: str | None) -> str | None:
    """URL relativa a la API (/files/...) con firma; el frontend le antepone API_URL."""
    parts = split_stored_path(stored)
    if parts is None:
        return None
    folder, name = parts
    # caduca al cerrar la hora siguiente (entre 1 y 2 h): la url no cambia en cada
    # petición y el navegador puede cachear la imagen
    exp = (int(time.time()) // URL_TTL_SECONDS + 2) * URL_TTL_SECONDS
    return f"/files/{folder}/{name}?exp={exp}&sig={_signature(folder, name, exp)}"


def is_valid_signature(folder: str, name: str, exp: int, sig: str) -> bool:
    if folder not in SERVED_FOLDERS or not _SAFE_NAME.match(name):
        return False
    if exp < time.time():
        return False
    return hmac.compare_digest(_signature(folder, name, exp), sig)
