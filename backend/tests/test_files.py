"""Acceso a las imágenes guardadas (URL firmada), resumen del modo auto y nombre de los DICOM."""

import time
from pathlib import Path

from app.api.predict import _pick_top, _summary
from app.core import file_access
from conftest import dicom_bytes


def upload(client, path, headers, content, name="rx.jpg", ctype="image/jpeg"):
    return client.post(path, headers=headers, files={"file": (name, content, ctype)})


# ── archivos ────────────────────────────────────────────────────────────

def test_uploads_ya_no_es_publico(client, make_user, xray_bytes):
    body = upload(client, "/predict/auto", make_user(), xray_bytes).json()
    url = body["segmentation"]["image_url"]
    assert url.startswith("/files/segmentation/") and "sig=" in url
    name = url.split("?")[0].rsplit("/", 1)[1]
    assert client.get(f"/uploads/segmentation/{name}").status_code == 404


def test_url_firmada_sirve_la_imagen(client, make_user, xray_bytes):
    body = upload(client, "/predict/auto", make_user(), xray_bytes).json()
    r = client.get(body["segmentation"]["image_url"])
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_url_sin_firma_o_alterada_se_rechaza(client, make_user, xray_bytes):
    url = upload(client, "/predict/auto", make_user(), xray_bytes).json()["segmentation"]["image_url"]
    path = url.split("?")[0]
    assert client.get(path).status_code == 422
    assert client.get(url[:-1] + ("0" if url[-1] != "0" else "1")).status_code == 403
    # la firma de un archivo no vale para otro
    other = path.rsplit("/", 1)[0] + "/otro.png?" + url.split("?")[1]
    assert client.get(other).status_code == 403


def test_url_caducada_se_rechaza(client):
    exp = int(time.time()) - 1
    sig = file_access._signature("xrays", "a.png", exp)
    assert client.get(f"/files/xrays/a.png?exp={exp}&sig={sig}").status_code == 403


def test_no_se_firman_rutas_peligrosas():
    assert file_access.signed_url("uploads/dicom/estudio.dcm") is None
    assert file_access.signed_url("uploads/xrays/../../main.py") is None
    assert file_access.signed_url("uploads/xrays/..") is None
    assert file_access.signed_url("/etc/passwd") is None
    # los registros antiguos guardaban la url completa
    assert file_access.signed_url("http://localhost:8000/uploads/xrays/a.png").startswith("/files/xrays/a.png?")


def test_estudios_devuelven_urls_firmadas(client, make_user, xray_bytes):
    owner = make_user()
    upload(client, "/predict/auto", owner, xray_bytes)
    study = client.get("/studies", headers=owner).json()["studies"][0]
    assert client.get(study["original_image_url"]).status_code == 200
    assert client.get(study["predictions"][0]["gradcam_image_url"]).status_code == 200


# ── dicom ───────────────────────────────────────────────────────────────

def test_dicom_no_usa_el_nombre_del_cliente(client, make_user):
    before = set(Path("uploads/dicom").glob("*")) if Path("uploads/dicom").exists() else set()
    r = upload(client, "/predict/dicom", make_user(), dicom_bytes(),
               name="../../fuera.dcm", ctype="application/dicom")
    assert r.status_code == 200, r.text
    assert not Path("fuera.dcm").exists() and not Path("../fuera.dcm").exists()
    new = set(Path("uploads/dicom").glob("*")) - before
    assert len(new) == 1 and next(iter(new)).name.startswith("dicom_")


# ── resumen del modo auto ─────────────────────────────────────────────────

def _r(p, thr, positive):
    return {"probability_disease": p, "threshold_used": thr, "is_positive": positive,
            "confidence": p if positive else 1 - p}


def test_resumen_negativo_no_presenta_normal_como_hallazgo():
    ranking = [("pneumonia", _r(0.03, 0.5, False)), ("covid", _r(0.02, 0.5, False))]
    disease, result = _pick_top(ranking)
    text = _summary(disease, result)
    assert text.startswith("Ningún modelo superó su umbral")
    assert "3.0%" in text and "97" not in text


def test_resumen_destaca_la_positiva_aunque_no_sea_la_primera():
    ranking = [("tuberculosis", _r(0.70, 0.75, False)), ("pneumonia", _r(0.60, 0.5, True))]
    disease, result = _pick_top(ranking)
    assert disease == "pneumonia"
    assert _summary(disease, result) == "Mayor probabilidad de hallazgo: PNEUMONIA (60.0%, umbral 50%)."


def test_prediccion_guarda_el_umbral_real_de_tb(client, make_user):
    from app.database.base import SessionLocal
    from app.models.study import Prediction
    from conftest import png_bytes

    r = upload(client, "/predict/tuberculosis", make_user(), png_bytes((256, 256)), name="rx.png", ctype="image/png")
    assert r.status_code == 200 and r.json()["result"]["threshold_used"] == 0.75
    with SessionLocal() as db:
        assert db.get(Prediction, r.json()["prediction_id"]).threshold_used == 0.75
