"""Anonimización DICOM, límites por rol, bloqueo de login y errores sin detalles internos."""

import io
import json
from pathlib import Path

import pydicom

from app.api import predict as predict_api
from app.core import rate_limit
from app.database.base import SessionLocal
from app.models.study import Study
from conftest import PASSWORD, dicom_bytes, png_bytes
from dicom_utils import anonymize_dicom, parse_dicom_age


def upload(client, path, headers, content, name="rx.png", ctype="image/png"):
    return client.post(path, headers=headers, files={"file": (name, content, ctype)})


# ── dicom ───────────────────────────────────────────────────────────────

def test_anonimizar_quita_datos_del_paciente():
    original = pydicom.dcmread(io.BytesIO(dicom_bytes()))
    clean = pydicom.dcmread(io.BytesIO(anonymize_dicom(dicom_bytes())))
    assert "PatientName" not in clean and "PatientID" not in clean
    assert clean.PatientIdentityRemoved == "YES"
    assert clean.SOPInstanceUID != original.SOPInstanceUID
    assert clean.file_meta.MediaStorageSOPInstanceUID == clean.SOPInstanceUID
    assert (clean.pixel_array == original.pixel_array).all()


def test_dicom_se_guarda_anonimizado_y_con_metadatos_tecnicos(client, make_user):
    before = set(Path("uploads/dicom").glob("*")) if Path("uploads/dicom").exists() else set()
    r = upload(client, "/predict/dicom", make_user("resident"), dicom_bytes(), name="e.dcm", ctype="application/dicom")
    assert r.status_code == 200, r.text
    # a quien sube el archivo se le muestran los datos, pero no se guardan
    assert r.json()["dicom_metadata"]["patient_id"] == "P-001"

    (saved,) = set(Path("uploads/dicom").glob("*")) - before
    assert "PatientName" not in pydicom.dcmread(saved)

    with SessionLocal() as db:
        study = db.get(Study, r.json()["study_id"])
        assert study.source == "dicom"
        meta = json.loads(study.dicom_metadata)
        assert meta["modality"] == "CR"
        assert not {"patient_name", "patient_id"} & set(meta)


def test_dicom_invalido_da_400_con_mensaje_propio(client, make_user):
    r = upload(client, "/predict/dicom", make_user("resident"), b"x" * 200, name="e.dcm", ctype="application/dicom")
    assert r.status_code == 400 and "DICOM" in r.json()["detail"]


def test_edad_dicom():
    assert parse_dicom_age("045Y") == 45
    assert parse_dicom_age("018M") == 0
    assert parse_dicom_age("") is None and parse_dicom_age("abc") is None


# ── límites ─────────────────────────────────────────────────────────────

def test_viewer_tiene_un_limite_menor(client, make_user, monkeypatch):
    monkeypatch.setitem(rate_limit.RATE_LIMITS, "predict_viewer", {"max_requests": 1, "window_seconds": 3600})
    viewer, resident = make_user("viewer"), make_user("resident")
    image = png_bytes((128, 128))
    assert upload(client, "/predict/covid", viewer, image).status_code == 200
    assert upload(client, "/predict/covid", viewer, image).status_code == 429
    assert [upload(client, "/predict/covid", resident, image).status_code for _ in range(2)] == [200, 200]


def _login(client, email, password):
    return client.post("/auth/login", json={"email": email, "password": password})


def test_login_se_bloquea_tras_intentos_fallidos(client, monkeypatch):
    monkeypatch.setitem(rate_limit.RATE_LIMITS, "login", {"max_requests": 3, "window_seconds": 900})
    email = "bloqueo@pruebas.com"
    client.post("/auth/register", json={"email": email, "password": PASSWORD, "full_name": "Bloqueo"})

    assert [_login(client, email, "mala").status_code for _ in range(3)] == [401, 401, 401]
    r = _login(client, email, PASSWORD)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    # otro correo no queda bloqueado
    assert _login(client, "otro@pruebas.com", "mala").status_code == 401


def test_login_correcto_no_cuenta_como_intento(client, monkeypatch):
    monkeypatch.setitem(rate_limit.RATE_LIMITS, "login", {"max_requests": 2, "window_seconds": 900})
    email = "frecuente@pruebas.com"
    client.post("/auth/register", json={"email": email, "password": PASSWORD, "full_name": "Frecuente"})
    assert [_login(client, email, PASSWORD).status_code for _ in range(4)] == [200] * 4


# ── errores ─────────────────────────────────────────────────────────────

def test_error_interno_no_expone_detalles(client, make_user, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError(r"C:\ruta\interna\secreta.py")
    monkeypatch.setattr(predict_api, "ensemble_predict", boom)
    r = upload(client, "/predict/covid", make_user(), png_bytes((128, 128)))
    assert r.status_code == 500 and r.json()["detail"] == predict_api.ERROR_500


def test_health_no_expone_el_error_de_la_bd(client, monkeypatch):
    from app.database import base
    class BrokenEngine:
        def connect(self):
            raise RuntimeError("sqlite:///C:/datos/secretos.db")
    monkeypatch.setattr(base, "engine", BrokenEngine())
    body = client.get("/health").json()
    assert body["database"] == "error"
