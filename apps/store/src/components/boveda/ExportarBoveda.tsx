/**
 * Exportar la bóveda en bloque (SAT-EXP): el ZIP de XML por carpeta y mes, o el Excel
 * del listado, con los MISMOS filtros que tiene la tabla. La página pasa sus filtros;
 * la paginación no aplica.
 */

import { useState } from 'react';
import { FileArchive, FileSpreadsheet, Loader } from 'lucide-react';
import {
  exportarBoveda,
  nombreExportacion,
  type FiltrosBoveda,
  type FormatoExportacion,
} from '../../services/bovedaApi';
import ErrorAlert from '../common/ErrorAlert';

interface Props {
  clave: string;
  filtros: FiltrosBoveda;
  total: number | null;
}

const ETIQUETA: Record<FormatoExportacion, string> = {
  zip: 'Descargar ZIP de XML',
  xlsx: 'Descargar Excel',
};

export default function ExportarBoveda({ clave, filtros, total }: Props) {
  const [enCurso, setEnCurso] = useState<FormatoExportacion | null>(null);
  const [error, setError] = useState<string | null>(null);

  const exportar = async (formato: FormatoExportacion) => {
    setEnCurso(formato);
    setError(null);
    try {
      const blob = await exportarBoveda(clave, formato, filtros);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = nombreExportacion(clave, formato, filtros);
      a.click();
      // Diferido: revocar en el mismo tick corta la descarga en Safari y Firefox.
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo exportar la bóveda.');
    } finally {
      setEnCurso(null);
    }
  };

  const sinDatos = total === 0;
  return (
    <div style={{ display: 'grid', gap: 'var(--space-sm)' }}>
      <div style={{ display: 'flex', gap: 'var(--space-sm)', flexWrap: 'wrap', alignItems: 'center' }}>
        {(['zip', 'xlsx'] as const).map((f) => (
          <button
            key={f}
            type="button"
            className="btn-secondary"
            disabled={enCurso !== null || sinDatos}
            onClick={() => void exportar(f)}
            style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}
          >
            {enCurso === f
              ? <Loader size={16} className="spin" />
              : f === 'zip' ? <FileArchive size={16} /> : <FileSpreadsheet size={16} />}
            {ETIQUETA[f]}
          </button>
        ))}
        {total !== null && total > 0 && (
          <span style={{ color: 'var(--text-secondary)', fontSize: '0.875rem' }}>
            {total.toLocaleString('es-MX')} comprobantes con estos filtros
          </span>
        )}
      </div>
      {error && <ErrorAlert message={error} />}
    </div>
  );
}
