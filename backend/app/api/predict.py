"""Endpoints de análisis: por enfermedad, automático y DICOM."""

import io
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from loguru import logger
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.core.file_access import signed_url
from app.core.rate_limit import rate_limit_predict
from app.core.validation import validate_image_file
from app.database.base import get_db
from app.models.study import DiseaseType
from app.models.user import User
from app.services import inference, records
from app.services.inference import (
    dicom_to_pil, ensemble_predict, generate_gradcam, get_clinical_interpretation,
    get_validation_metrics, preprocess_image, run_segmentation, run_yolo,
)
from app.services.records import _save_study_and_prediction, _unique_name
from dicom_utils import anonymize_dicom, format_dicom_date, parse_dicom_age, stored_metadata

router = APIRouter(tags=["Análisis"])

DISEASES = [
    ('pneumonia',    ['NORMAL', 'PNEUMONIA'],    DiseaseType.PNEUMONIA),
    ('covid',        ['Normal', 'COVID'],         DiseaseType.COVID),
    ('tuberculosis', ['Normal', 'Tuberculosis'],  DiseaseType.TUBERCULOSIS),
]
DISEASE_ENUM = {name: enum for name, _, enum in DISEASES}

# el detalle queda en el log; al cliente no se le exponen rutas ni trazas internas
ERROR_500 = "Error interno al procesar la imagen. Inténtalo de nuevo o usa otro archivo."


def _rank_diseases(tensor) -> list[tuple[str, dict]]:
    """Corre los 3 ensembles y los ordena por probabilidad de enfermedad."""
    results = {}
    for disease, class_names, _ in DISEASES:
        result          = ensemble_predict(disease, tensor)
        probs_avg       = result['probs_avg']
        predicted_class = result['predicted_class']
        results[disease] = {
            'label':               class_names[predicted_class],
            'confidence':          result['confidence'],
            'is_positive':         predicted_class == 1,
            'probability_disease': float(probs_avg[1]),
            'threshold_used':      result['threshold'],
            'probabilities':       {class_names[i]: float(probs_avg[i]) for i in range(len(class_names))},
            'ensemble_detail':     result['detail'],
        }
    return sorted(results.items(), key=lambda x: x[1]['probability_disease'], reverse=True)


def _pick_top(ranking: list[tuple[str, dict]]) -> tuple[str, dict]:
    """La enfermedad a destacar: la más probable entre las que superan su umbral.

    Los umbrales difieren (TB exige 0.75), así que la primera del ranking puede no
    ser positiva aunque otra sí lo sea. Si ninguna lo supera, se toma la primera
    solo como referencia.
    """
    positives = [item for item in ranking if item[1]['is_positive']]
    return (positives or ranking)[0]


def _summary(disease: str, result: dict) -> str:
    # siempre la probabilidad de enfermedad, nunca la "confianza" de la clase
    # predicha, que en un negativo es la probabilidad de Normal
    pct = result['probability_disease'] * 100
    thr = result['threshold_used'] * 100
    if result['is_positive']:
        return f"Mayor probabilidad de hallazgo: {disease.upper()} ({pct:.1f}%, umbral {thr:.0f}%)."
    return ("Ningún modelo superó su umbral de decisión. Probabilidad más alta: "
            f"{disease.upper()} ({pct:.1f}%, umbral {thr:.0f}%).")


async def _predict(
    file, disease: str, disease_enum, class_names: list,
    run_yolo_flag: bool,
    run_seg_flag: bool, db, current_user
):
    start    = time.time()
    contents = await file.read()

    validate_image_file(contents, file.filename, allow_dicom=False)

    tensor, original_image = preprocess_image(contents)

    result          = ensemble_predict(disease, tensor)
    probs_avg       = result['probs_avg']
    predicted_class = result['predicted_class']
    confidence      = result['confidence']
    ensemble_detail = result['detail']

    prediction_label = class_names[predicted_class]
    probabilities    = {class_names[i]: float(probs_avg[i]) for i in range(len(class_names))}
    processing_ms    = (time.time() - start) * 1000

    gradcam_url   = None
    heatmap_bytes = generate_gradcam(disease, tensor, original_image, predicted_class)
    if heatmap_bytes:
        gradcam_url = records.storage_service.upload_image(
            heatmap_bytes, _unique_name("gradcam"), "gradcam"
        )

    yolo_url   = None
    detections = []
    if run_yolo_flag and inference.yolo_model is not None:
        yolo_bytes, detections = run_yolo(contents)
        yolo_url = records.storage_service.upload_image(
            yolo_bytes, _unique_name("yolo"), "yolo"
        )

    seg_url = None
    if run_seg_flag:
        seg_bytes = run_segmentation(contents)
        seg_url   = records.storage_service.upload_image(
            seg_bytes, _unique_name("seg"), "segmentation"
        )

    clinical = get_clinical_interpretation(confidence, disease)

    study, pred = _save_study_and_prediction(
        db, current_user, contents, file.filename, disease_enum,
        disease, prediction_label, confidence, probabilities,
        ensemble_detail, processing_ms,
        gradcam_url, yolo_url, seg_url, clinical, None
    )

    response = {
        "status":       "success",
        "disease_type": disease,
        "timestamp":    datetime.utcnow().isoformat() + 'Z',
        "study_id":     str(study.id),
        "prediction_id":str(pred.id),
        "result": {
            "prediction":              prediction_label,
            "confidence":              confidence,
            "probabilities":           probabilities,
            "threshold_used":          result['threshold'],
            "clinical_interpretation": clinical,
        },
        "ensemble": {
            "models_used": ["DenseNet121", "ResNet50", "EfficientNet-B0"],
            "detail":      ensemble_detail,
        },
        "model_info": {
            "architecture":       "Ensemble (DenseNet121 + ResNet50 + EfficientNet-B0)",
            "validation_metrics": get_validation_metrics(disease),
        },
        "processing_time_ms": processing_ms,
    }

    if gradcam_url:
        response["gradcam"] = {"available": True, "heatmap_image": signed_url(gradcam_url)}

    if run_yolo_flag:
        response["yolo"] = {
            "available":  yolo_url is not None,
            "image_url":  signed_url(yolo_url),
            "detections": detections,
            "total":      len(detections),
        }

    if run_seg_flag:
        response["segmentation"] = {
            "available": seg_url is not None,
            "image_url": signed_url(seg_url),
        }

    return response


@router.post("/predict/pneumonia")
async def predict_pneumonia(
    file:        UploadFile = File(...),
    run_yolo:    bool       = Query(True),
    run_seg:     bool       = Query(True),
    db:          Session    = Depends(get_db),
    current_user: User      = Depends(get_current_user),
    _rate:       None       = Depends(rate_limit_predict),
):
    try:
        return await _predict(
            file, "pneumonia", DiseaseType.PNEUMONIA,
            ["NORMAL", "PNEUMONIA"],
            run_yolo, run_seg, db, current_user
        )
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("predict/pneumonia falló")
        raise HTTPException(status_code=500, detail=ERROR_500)


@router.post("/predict/covid")
async def predict_covid(
    file:        UploadFile = File(...),
    run_yolo:    bool       = Query(True),
    run_seg:     bool       = Query(True),
    db:          Session    = Depends(get_db),
    current_user: User      = Depends(get_current_user),
    _rate:       None       = Depends(rate_limit_predict),
):
    try:
        return await _predict(
            file, "covid", DiseaseType.COVID,
            ["Normal", "COVID"],
            run_yolo, run_seg, db, current_user
        )
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("predict/covid falló")
        raise HTTPException(status_code=500, detail=ERROR_500)


@router.post("/predict/tuberculosis")
async def predict_tuberculosis(
    file:        UploadFile = File(...),
    run_yolo:    bool       = Query(True),
    run_seg:     bool       = Query(True),
    db:          Session    = Depends(get_db),
    current_user: User      = Depends(get_current_user),
    _rate:       None       = Depends(rate_limit_predict),
):
    try:
        return await _predict(
            file, "tuberculosis", DiseaseType.TUBERCULOSIS,
            ["Normal", "Tuberculosis"],
            run_yolo, run_seg, db, current_user
        )
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("predict/tuberculosis falló")
        raise HTTPException(status_code=500, detail=ERROR_500)


@router.post("/predict/auto")
async def predict_auto(
    file:          UploadFile = File(...),
    run_yolo_flag: bool       = Query(True,  alias="run_yolo"),
    run_seg_flag:  bool       = Query(True,  alias="run_seg"),
    db:            Session    = Depends(get_db),
    current_user:  User       = Depends(get_current_user),
    _rate:         None       = Depends(rate_limit_predict),
):
    """Analiza las 3 enfermedades automáticamente y devuelve ranking."""
    try:
        start    = time.time()
        contents = await file.read()

        validate_image_file(contents, file.filename, allow_dicom=False)

        tensor, original_image = preprocess_image(contents)

        ranking = _rank_diseases(tensor)
        top_disease, top_result = _pick_top(ranking)

        # grad-cam solo de la enfermedad destacada
        gradcam_url   = None
        heatmap_bytes = generate_gradcam(
            top_disease, tensor, original_image,
            1 if top_result['is_positive'] else 0
        )
        if heatmap_bytes:
            gradcam_url = records.storage_service.upload_image(
                heatmap_bytes, _unique_name("gradcam"), "gradcam"
            )

        yolo_url   = None
        detections = []
        if run_yolo_flag and inference.yolo_model is not None:
            yolo_bytes, detections = run_yolo(contents)
            yolo_url = records.storage_service.upload_image(
                yolo_bytes, _unique_name("yolo"), "yolo"
            )

        seg_url = None
        if run_seg_flag:
            seg_bytes = run_segmentation(contents)
            seg_url   = records.storage_service.upload_image(
                seg_bytes, _unique_name("seg"), "segmentation"
            )

        conclusion = _summary(top_disease, top_result)
        if yolo_url:
            conclusion += f" YOLO detectó {len(detections)} hallazgo(s) en la radiografía."

        processing_ms = (time.time() - start) * 1000
        clinical      = get_clinical_interpretation(top_result['confidence'], top_disease)

        study, pred = _save_study_and_prediction(
            db, current_user, contents, file.filename,
            DISEASE_ENUM[top_disease],
            top_disease, top_result['label'], top_result['confidence'],
            top_result['probabilities'], top_result['ensemble_detail'],
            processing_ms,
            gradcam_url, yolo_url, seg_url, clinical, None
        )

        return {
            "status":    "success",
            "mode":      "auto",
            "timestamp": datetime.utcnow().isoformat() + 'Z',
            "study_id":  str(study.id),
            "ranking":   [
                {"disease": d, "rank": i+1, **r}
                for i, (d, r) in enumerate(ranking)
            ],
            "conclusion":  conclusion,
            "gradcam":     {"available": True, "heatmap_image": signed_url(gradcam_url),
                            "analyzed_disease": top_disease},
            "yolo":        {"available": yolo_url is not None, "image_url": signed_url(yolo_url),
                            "detections": detections, "total": len(detections)},
            "segmentation":{"image_url": signed_url(seg_url)},
            "processing_time_ms": processing_ms,
        }

    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("predict/auto falló")
        raise HTTPException(status_code=500, detail=ERROR_500)


@router.post("/predict/dicom")
async def predict_dicom(
    file:          UploadFile = File(...),
    run_yolo_flag: bool       = Query(True, alias="run_yolo"),
    run_seg_flag:  bool       = Query(True, alias="run_seg"),
    db:            Session    = Depends(get_db),
    current_user:  User       = Depends(get_current_user),
    _rate:         None       = Depends(rate_limit_predict),
):
    if not file.filename.lower().endswith(".dcm"):
        raise HTTPException(status_code=400, detail="Solo se aceptan archivos .dcm")

    try:
        contents = await file.read()
        start    = time.time()

        validate_image_file(contents, file.filename, allow_dicom=True)

        try:
            pil_image, dicom_metadata = dicom_to_pil(contents)
            anonymized = anonymize_dicom(contents)
        except ValueError as e:
            # mensajes propios de dicom_utils, sin detalles internos
            raise HTTPException(status_code=400, detail=str(e))

        # se guarda la copia anonimizada, con nombre generado: el del cliente podría
        # llevar "../" o una ruta absoluta, y dos estudios con el mismo nombre se pisarían
        dicom_path = Path("uploads/dicom") / _unique_name("dicom", "dcm")
        dicom_path.parent.mkdir(parents=True, exist_ok=True)
        dicom_path.write_bytes(anonymized)

        # el resto del pipeline trabaja con bytes de imagen, no con objetos pil
        buf = io.BytesIO()
        pil_image.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        tensor, original_image = preprocess_image(png_bytes)

        ranking = _rank_diseases(tensor)
        ranking_list = [
            {"disease": d, "rank": i + 1, **r}
            for i, (d, r) in enumerate(ranking)
        ]
        top_disease, top_result = _pick_top(ranking)

        gradcam_url   = None
        heatmap_bytes = generate_gradcam(
            top_disease, tensor, original_image,
            1 if top_result['is_positive'] else 0
        )
        if heatmap_bytes:
            gradcam_url = records.storage_service.upload_image(
                heatmap_bytes, _unique_name("gradcam"), "gradcam"
            )

        yolo_url   = None
        detections = []
        if run_yolo_flag and inference.yolo_model is not None:
            yolo_bytes, detections = run_yolo(png_bytes)
            yolo_url = records.storage_service.upload_image(
                yolo_bytes, _unique_name("yolo"), "yolo"
            )

        seg_url = None
        if run_seg_flag:
            seg_bytes = run_segmentation(png_bytes)
            seg_url   = records.storage_service.upload_image(
                seg_bytes, _unique_name("seg"), "segmentation"
            )

        clinical = get_clinical_interpretation(top_result['confidence'], top_disease)

        study, pred = _save_study_and_prediction(
            db, current_user, png_bytes, file.filename,
            DISEASE_ENUM[top_disease],
            top_disease, top_result['label'], top_result['confidence'],
            top_result['probabilities'], top_result['ensemble_detail'],
            (time.time() - start) * 1000,
            gradcam_url, yolo_url, seg_url, clinical, None,
            source="dicom",
            dicom_metadata=stored_metadata(dicom_metadata),
            patient_age=parse_dicom_age(dicom_metadata.get("patient_age", "")),
            patient_sex=dicom_metadata.get("patient_sex") or None,
        )

        # los datos del paciente se devuelven a quien subió el archivo, pero no se guardan
        display_meta = {
            **dicom_metadata,
            "study_date_formatted": format_dicom_date(dicom_metadata.get("study_date", "")),
            "file_name": file.filename,
        }

        conclusion = (
            _summary(top_disease, top_result) + " "
            + (f"YOLO detectó {len(detections)} hallazgo(s). " if yolo_url else "")
            + "Metadatos DICOM extraídos correctamente."
        )

        return {
            "status":         "success",
            "mode":           "dicom",
            "study_id":       str(study.id),
            "dicom_metadata": display_meta,
            "ranking":        ranking_list,
            "conclusion":     conclusion,
            "gradcam":        {"heatmap_image": signed_url(gradcam_url), "analyzed_disease": top_disease},
            "yolo":           {"available": yolo_url is not None, "image_url": signed_url(yolo_url),
                               "detections": detections, "total": len(detections)},
            "segmentation":   {"image_url": signed_url(seg_url)},
        }

    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.exception("predict/dicom falló")
        raise HTTPException(status_code=500, detail=ERROR_500)
