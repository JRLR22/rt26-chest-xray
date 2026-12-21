import io
import pydicom
import numpy as np
from PIL import Image
from pydicom.errors import InvalidDicomError
from pydicom.pixel_data_handlers.util import apply_modality_lut
from pydicom.uid import generate_uid


def dicom_to_pil(dicom_bytes: bytes) -> tuple[Image.Image, dict]:
    """Convierte bytes DICOM a imagen PIL RGB normalizada y extrae metadatos."""
    try:
        dcm = pydicom.dcmread(io.BytesIO(dicom_bytes))
    except InvalidDicomError:
        raise ValueError("El archivo no es un DICOM válido.")

    metadata = {
        "patient_name":    str(getattr(dcm, "PatientName",    "Desconocido")),
        "patient_id":      str(getattr(dcm, "PatientID",      "")),
        "patient_age":     str(getattr(dcm, "PatientAge",     "")),
        "patient_sex":     str(getattr(dcm, "PatientSex",     "")),
        "study_date":      str(getattr(dcm, "StudyDate",      "")),
        "study_time":      str(getattr(dcm, "StudyTime",      "")),
        "modality":        str(getattr(dcm, "Modality",       "CR")),
        "institution":     str(getattr(dcm, "InstitutionName","Sin institución")),
        "manufacturer":    str(getattr(dcm, "Manufacturer",   "")),
        "study_description": str(getattr(dcm, "StudyDescription", "")),
        "series_description": str(getattr(dcm, "SeriesDescription", "")),
        "body_part":       str(getattr(dcm, "BodyPartExamined", "")),
        "kvp":             str(getattr(dcm, "KVP", "")),
        "exposure":        str(getattr(dcm, "Exposure", "")),
    }

    try:
        # rescale slope/intercept: la ventana del equipo se expresa en esas unidades
        img_array = apply_modality_lut(dcm.pixel_array, dcm)
    except Exception:
        raise ValueError("No se pudo leer la imagen del DICOM (formato o compresión no soportados).")

    img_array = np.asarray(img_array, dtype=np.float32)

    # aplica la ventana del equipo (window center/width) si viene en el archivo
    if hasattr(dcm, "WindowCenter") and hasattr(dcm, "WindowWidth"):
        wc = float(dcm.WindowCenter) if not isinstance(dcm.WindowCenter, pydicom.multival.MultiValue) \
             else float(dcm.WindowCenter[0])
        ww = float(dcm.WindowWidth) if not isinstance(dcm.WindowWidth, pydicom.multival.MultiValue) \
             else float(dcm.WindowWidth[0])
        img_min = wc - ww / 2
        img_max = wc + ww / 2
        img_array = np.clip(img_array, img_min, img_max)

    arr_min, arr_max = img_array.min(), img_array.max()
    if arr_max > arr_min:
        img_array = (img_array - arr_min) / (arr_max - arr_min) * 255.0
    img_array = img_array.astype(np.uint8)

    # en monochrome1 el 0 es blanco: se invierte para que todas queden igual
    photometric = str(getattr(dcm, "PhotometricInterpretation", "MONOCHROME2"))
    if photometric == "MONOCHROME1":
        img_array = 255 - img_array

    if len(img_array.shape) == 2:
        pil_image = Image.fromarray(img_array, mode="L").convert("RGB")
    elif len(img_array.shape) == 3 and img_array.shape[2] == 3:
        pil_image = Image.fromarray(img_array, mode="RGB")
    else:
        pil_image = Image.fromarray(img_array).convert("RGB")

    return pil_image, metadata


def format_dicom_date(date_str: str) -> str:
    """Convierte '20240315' a '15/03/2024'"""
    if len(date_str) == 8:
        return f"{date_str[6:8]}/{date_str[4:6]}/{date_str[0:4]}"
    return date_str


# datos que identifican al paciente, a quien lo atendió o al lugar y equipo;
# además se vacían todos los nombres de persona (VR "PN") en cualquier nivel
IDENTIFYING_TAGS = [
    "PatientName", "PatientID", "PatientBirthDate", "PatientBirthTime", "PatientAddress",
    "PatientTelephoneNumbers", "PatientMotherBirthName", "OtherPatientIDs",
    "OtherPatientIDsSequence", "OtherPatientNames", "MedicalRecordLocator",
    "AccessionNumber", "StudyID", "InstitutionName", "InstitutionAddress",
    "InstitutionalDepartmentName", "StationName", "DeviceSerialNumber",
    "ReferringPhysicianName", "ReferringPhysicianAddress", "PerformingPhysicianName",
    "NameOfPhysiciansReadingStudy", "OperatorsName", "RequestingPhysician",
    "PhysiciansOfRecord", "AdmissionID", "IssuerOfPatientID",
]


def anonymize_dicom(dicom_bytes: bytes) -> bytes:
    """Copia del DICOM sin datos identificativos, para guardarla en disco.

    No borra texto incrustado en los píxeles (algunos equipos lo queman en la imagen).
    """
    dcm = pydicom.dcmread(io.BytesIO(dicom_bytes))
    dcm.remove_private_tags()

    for keyword in IDENTIFYING_TAGS:
        if keyword in dcm:
            delattr(dcm, keyword)

    def blank_person_names(dataset, element):
        if element.VR == "PN":
            element.value = ""
    dcm.walk(blank_person_names)

    # los uid originales permiten enlazar el estudio con el sistema del hospital
    for keyword in ("StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID"):
        if keyword in dcm:
            setattr(dcm, keyword, generate_uid())
    if getattr(dcm, "file_meta", None) is not None and "SOPInstanceUID" in dcm:
        dcm.file_meta.MediaStorageSOPInstanceUID = dcm.SOPInstanceUID
    dcm.PatientIdentityRemoved = "YES"

    buf = io.BytesIO()
    dcm.save_as(buf)
    return buf.getvalue()


def stored_metadata(metadata: dict) -> dict:
    """Subconjunto técnico de los metadatos que se puede guardar en la BD."""
    keys = ("modality", "manufacturer", "body_part", "kvp", "exposure",
            "study_description", "series_description")
    return {k: metadata[k] for k in keys if metadata.get(k)}


def parse_dicom_age(age: str) -> int | None:
    """'045Y' -> 45; las edades en meses, semanas o días (pediatría) -> 0."""
    if len(age) == 4 and age[:3].isdigit() and age[3] in "YMWD":
        return int(age[:3]) if age[3] == "Y" else 0
    return None
