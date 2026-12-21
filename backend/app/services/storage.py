from pathlib import Path
from loguru import logger


class StorageService:
    """Guarda las imágenes en uploads/ y devuelve su URL local."""

    def __init__(self):
        self.base_dir = Path("uploads")
        self.base_dir.mkdir(parents=True, exist_ok=True)
        (self.base_dir / "xrays").mkdir(exist_ok=True)
        (self.base_dir / "gradcam").mkdir(exist_ok=True)
        (self.base_dir / "segmentation").mkdir(exist_ok=True)
        (self.base_dir / "yolo").mkdir(exist_ok=True)
        logger.info("StorageService local inicializado")

    def upload_image(self, image_bytes: bytes, filename: str, folder: str = "xrays") -> str:
        """Guarda la imagen y devuelve su ruta relativa (uploads/carpeta/archivo).

        No es una URL pública: para mostrarla, la API emite una URL firmada
        (app.core.file_access.signed_url) tras comprobar el acceso al estudio.
        """
        try:
            full_path = self.base_dir / folder / filename
            full_path.parent.mkdir(parents=True, exist_ok=True)

            with open(full_path, "wb") as f:
                f.write(image_bytes)

            logger.success(f"Imagen guardada: {full_path}")
            return f"uploads/{folder}/{filename}"

        except Exception as e:
            logger.error(f"Error guardando imagen: {e}")
            raise Exception(f"No se pudo guardar la imagen: {e}")

    def delete_image(self, stored_path: str) -> bool:
        """Borra una imagen a partir de la ruta guardada en la BD."""
        from app.core.file_access import split_stored_path
        parts = split_stored_path(stored_path)
        if parts is None:
            return False
        try:
            path = self.base_dir.joinpath(*parts)
            if path.exists():
                path.unlink()
                logger.success(f"Imagen eliminada: {path}")
                return True
            return False
        except Exception as e:
            logger.error(f"Error eliminando imagen: {e}")
            return False