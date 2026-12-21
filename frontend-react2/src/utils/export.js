import { MODEL_NAMES } from '../constants';
import { diseaseLabel, fmtDate, fmtPct, isPositive, latestPrediction } from './format';

export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  // se libera en el siguiente tick: algunos navegadores cancelan la descarga si se revoca antes
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

const today = () => new Date().toISOString().slice(0, 10);

/** Construye un DiagnosticReport FHIR R4 con el resultado de la IA. */
export function buildFHIRReport(study, pred) {
  const confidence = fmtPct(pred?.confidence);
  const disease = diseaseLabel(study.disease_type);
  return {
    resourceType: 'DiagnosticReport',
    id: study.id,
    status: pred?.is_validated ? 'final' : 'preliminary',
    code: { text: 'Radiografía de tórax — Análisis IA' },
    subject: { display: study.patient_identifier || 'Paciente sin ID' },
    effectiveDateTime: study.created_at,
    // cada modelo es binario: un negativo no significa "sin hallazgos"
    conclusion: isPositive(pred)
      ? `Positivo para ${disease} según la IA. Confianza IA: ${confidence}.`
      : `Negativo para ${disease} según la IA: no supera el umbral del modelo y no descarta otras patologías. Confianza IA: ${confidence}.`,
    extension: [{
      url: 'https://github.com/JRLR22/rt26-chest-xray/fhir/StructureDefinition/ai-analysis',
      valueString: JSON.stringify({
        models: Object.values(MODEL_NAMES),
        confidence: pred?.confidence,
        validation_result: pred?.validation_result,
      }),
    }],
  };
}

export function exportFHIR(study, pred) {
  const report = buildFHIRReport(study, pred);
  downloadBlob(
    new Blob([JSON.stringify(report, null, 2)], { type: 'application/json' }),
    `FHIR_${study.id.slice(0, 8)}.json`,
  );
}

const csvCell = (v) => `"${String(v ?? '').replace(/"/g, '""')}"`;

export function buildStudiesCSV(studies) {
  const headers = ['ID', 'Enfermedad', 'Resultado', 'Confianza', 'Validado', 'Fecha'];
  const rows = studies.map(s => {
    const pred = latestPrediction(s);
    return [
      s.id,
      diseaseLabel(s.disease_type),
      isPositive(pred) ? 'Positivo' : 'Negativo',
      fmtPct(pred?.confidence),
      pred?.is_validated ? 'Sí' : 'No',
      fmtDate(s.created_at),
    ];
  });
  return [headers, ...rows].map(row => row.map(csvCell).join(',')).join('\n');
}

export function exportStudiesCSV(studies) {
  // BOM para que Excel reconozca UTF-8 (acentos)
  downloadBlob(
    new Blob(['﻿' + buildStudiesCSV(studies)], { type: 'text/csv;charset=utf-8;' }),
    `historial_${today()}.csv`,
  );
}
