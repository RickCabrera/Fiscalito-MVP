"""
Exportar la bóveda en bloque: ZIP con los XML y Excel con el listado (SAT-EXP).

Lo que un despacho espera después de una descarga masiva del SAT: todos los XML del periodo
en un solo archivo, ordenados en carpetas, y una hoja con el listado para revisar y cuadrar.

- `excel_listado(db, cliente, filtros)` → `.xlsx` con hojas **Emitidos**, **Recibidos** y
  **Resumen** (conteo y totales por mes, tipo y dirección). Importes como número en la
  moneda del XML, más `Tipo de cambio` y `Total MXN`. Al pie de cada hoja, un total POR TIPO
  en pesos y sin cancelados (los E no se restan del I: van en su propio renglón), escrito como
  valor (ningún exportador del repo escribe fórmulas: `excel_seguro`). Un CFDI en otra moneda
  sin `TipoCambio` no suma y se avisa.
- `zip_de_xml(db, cliente, filtros)` → archivo temporal con
  `Emitidos/AAAA-MM/<UUID>.xml`, `Recibidos/AAAA-MM/<UUID>.xml`, el mismo `listado.xlsx` y,
  si algún XML no está en el almacén o no coincide con su huella, `FALTANTES.txt` (un XML
  perdido no cancela la exportación, igual que en `app/despacho/exportacion.py`).

Respeta los mismos filtros que la lista de la bóveda (`consulta.Filtros`) y el mismo
alcance: sólo los comprobantes del cliente. Topes (`MAX_ZIP`, `MAX_EXCEL`) para que una
petición síncrona no se coma la memoria del servidor: arriba del tope → 422 con el número
y la sugerencia de partir el rango. El ZIP se arma en un `SpooledTemporaryFile` (memoria
hasta 32 MB, disco después).
"""

from __future__ import annotations

import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Any

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.boveda_cfdi.consulta import Filtros, _condiciones, leer_xml_original
from app.exceptions import FiscalAgentError
from app.exportar.excel_seguro import libro_a_bytes
from app.integraciones.almacenamiento import Almacenamiento, obtener_almacenamiento
from app.modelos.cfdi import Comprobante
from app.modelos.nucleo import Cliente
from app.sat_verificacion import listas

MAX_ZIP = 20_000
MAX_EXCEL = 30_000
_MEMORIA_ZIP = 32 * 1024 * 1024

CARPETA = {"emitido": "Emitidos", "recibido": "Recibidos"}
NOMBRE_TIPO = {"I": "Ingreso", "E": "Egreso", "P": "Pago", "N": "Nómina", "T": "Traslado"}

# (encabezado, atributo o función, es_importe)
COLUMNAS: list[tuple[str, Any, bool]] = [
    ("UUID", "uuid", False),
    ("Fecha", lambda c: c.fecha.strftime("%Y-%m-%d %H:%M:%S"), False),
    ("Tipo", lambda c: f"{c.tipo} · {NOMBRE_TIPO.get(c.tipo, c.tipo)}", False),
    ("Serie", "serie", False),
    ("Folio", "folio", False),
    ("RFC emisor", "rfc_emisor", False),
    ("Nombre emisor", "nombre_emisor", False),
    ("RFC receptor", "rfc_receptor", False),
    ("Nombre receptor", "nombre_receptor", False),
    ("Uso CFDI", "uso_cfdi", False),
    ("Método de pago", "metodo_pago", False),
    ("Forma de pago", "forma_pago", False),
    ("Moneda", "moneda", False),
    ("Subtotal", "subtotal", True),
    ("Descuento", "descuento", True),
    ("IVA trasladado", "iva_trasladado", True),
    ("IEPS", "ieps", True),
    ("IVA retenido", "iva_retenido", True),
    ("ISR retenido", "isr_retenido", True),
    ("Total", "total", True),
    ("Tipo de cambio", "tipo_cambio", False),
    ("Total MXN", None, True),  # se llena aparte: Total × tipo de cambio
    ("Estatus SAT", "estatus_sat", False),
    ("Art. 69-B contraparte", None, False),  # se llena aparte
    ("Origen", "origen", False),
]
_IMPORTES = [i for i, (_, _, imp) in enumerate(COLUMNAS) if imp]
_COL_69B = next(i for i, (t, _, _) in enumerate(COLUMNAS) if t.startswith("Art. 69-B"))
_COL_MXN = next(i for i, (t, _, _) in enumerate(COLUMNAS) if t == "Total MXN")
MONEDAS_PESOS = {"MXN", "XXX", ""}
CENTAVO = Decimal("0.01")

_ENCABEZADO = Font(bold=True, color="FFFFFF")
_FONDO = PatternFill("solid", fgColor="1F3A5F")
_NEGRITA = Font(bold=True)
_FORMATO_IMPORTE = "#,##0.00"


@dataclass
class ResultadoZip:
    """El ZIP (archivo temporal abierto, al inicio), cuántos XML lleva y cuáles faltaron."""

    archivo: IO[bytes]
    comprobantes: int
    faltantes: list[str] = field(default_factory=list)


def _contraparte(c: Comprobante) -> str:
    return c.rfc_receptor if c.direccion == "emitido" else c.rfc_emisor


def contar(db: Session, cliente: Cliente, filtros: Filtros) -> int:
    """Cuántos comprobantes del cliente cumplen los filtros."""
    return int(db.scalar(
        select(func.count(Comprobante.id)).where(*_condiciones(cliente, filtros))) or 0)


def _exigir_tope(db: Session, cliente: Cliente, filtros: Filtros, tope: int, que: str) -> int:
    n = contar(db, cliente, filtros)
    if n == 0:
        raise FiscalAgentError("No hay comprobantes con estos filtros para exportar.", 404)
    if n > tope:
        raise FiscalAgentError(
            f"Son {n:,} comprobantes y el {que} admite hasta {tope:,} por descarga. "
            "Parte el rango de fechas (por ejemplo, por mes) o filtra por emitidos/recibidos.",
            422,
        )
    return n


def _comprobantes(db: Session, cliente: Cliente, filtros: Filtros) -> list[Comprobante]:
    return list(db.scalars(
        select(Comprobante).where(*_condiciones(cliente, filtros))
        .order_by(Comprobante.fecha, Comprobante.id)
    ))


def tipo_cambio(c: Comprobante) -> Decimal | None:
    """1 para pesos; el `TipoCambio` del XML para otra moneda; None si no lo trae."""
    if (c.moneda or "").upper() in MONEDAS_PESOS:
        return Decimal("1")
    return Decimal(c.tipo_cambio) if c.tipo_cambio else None


def total_mxn(c: Comprobante) -> Decimal | None:
    """El Total en pesos, o None si es moneda extranjera sin tipo de cambio."""
    tc = tipo_cambio(c)
    return None if tc is None else (Decimal(c.total or 0) * tc).quantize(CENTAVO)


def _valor(c: Comprobante, origen: Any) -> Any:
    if origen is None:
        return ""
    v = origen(c) if callable(origen) else getattr(c, origen)
    return "" if v is None else v


def _hoja_listado(wb: Workbook, titulo: str, filas: list[Comprobante],
                  marcados: dict[str, Any]) -> None:
    h = wb.create_sheet(titulo)
    h.append([t for t, _, _ in COLUMNAS])
    for celda in h[1]:
        celda.font, celda.fill = _ENCABEZADO, _FONDO
    # Totales en pesos POR TIPO, sin cancelados. Las notas de crédito (E) se muestran en su
    # propio renglón: no se restan del ingreso (eso lo decide quien revisa el papel).
    por_tipo: dict[str, list[Any]] = defaultdict(
        lambda: [0, [Decimal("0")] * len(COLUMNAS)])
    sin_tc = 0
    for c in filas:
        renglon = [_valor(c, origen) for _, origen, _ in COLUMNAS]
        marca = marcados.get(_contraparte(c))
        if marca:
            renglon[_COL_69B] = f"{marca['lista'].upper()} · {marca['situacion']}".strip(" ·")
        for i in _IMPORTES:
            if i != _COL_MXN:
                renglon[i] = Decimal(renglon[i] or 0)
        tc = tipo_cambio(c)
        mxn = total_mxn(c)
        renglon[_COL_MXN] = mxn if mxn is not None else "sin tipo de cambio"
        if c.tipo_cambio is not None:
            renglon[_COL_MXN - 1] = Decimal(c.tipo_cambio)
        h.append(renglon)
        if c.estatus_sat == "cancelado":
            continue
        if tc is None:
            sin_tc += 1
            continue
        t = por_tipo[c.tipo]
        t[0] += 1
        for i in _IMPORTES:
            if i == _COL_MXN:
                t[1][i] += mxn
            else:
                t[1][i] += (renglon[i] * tc).quantize(CENTAVO)
    for tipo, (n, sumas) in sorted(por_tipo.items()):
        pie: list[Any] = [""] * len(COLUMNAS)
        pie[0] = f"Total {NOMBRE_TIPO.get(tipo, tipo)} en MXN, sin cancelados ({n})"
        for i in _IMPORTES:
            pie[i] = sumas[i]
        h.append(pie)
        for celda in h[h.max_row]:
            celda.font = _NEGRITA
    if sin_tc:
        h.append([f"{sin_tc} CFDI en moneda extranjera sin tipo de cambio: "
                  "no suman en los totales."])
    for i in _IMPORTES:
        letra = get_column_letter(i + 1)
        for (celda,) in h.iter_rows(min_row=2, min_col=i + 1, max_col=i + 1):
            celda.number_format = _FORMATO_IMPORTE
        h.column_dimensions[letra].width = 14
    for i, ancho in ((0, 38), (1, 20), (6, 32), (8, 32)):
        h.column_dimensions[get_column_letter(i + 1)].width = ancho
    h.freeze_panes = "B2"
    h.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNAS))}{max(h.max_row, 1)}"


def _hoja_resumen(wb: Workbook, cliente: Cliente, filas: list[Comprobante],
                  filtros: Filtros) -> None:
    h = wb.create_sheet("Resumen", 0)
    rango = f"{filtros.desde or 'inicio'} a {filtros.hasta or 'hoy'}"
    h.append([f"{cliente.nombre} · {cliente.rfc or ''}".strip(" ·")])
    h.append([f"Bóveda de CFDI · {rango}"])
    h.append([])
    h.append(["Periodo", "Dirección", "Tipo", "Vigentes", "Cancelados", "Total vigentes MXN"])
    for celda in h[4]:
        celda.font, celda.fill = _ENCABEZADO, _FONDO
    grupos: dict[tuple[str, str, str], list[Any]] = defaultdict(lambda: [0, 0, Decimal("0")])
    for c in filas:
        g = grupos[(c.fecha.strftime("%Y-%m"), c.direccion, c.tipo)]
        if c.estatus_sat == "cancelado":
            g[1] += 1
        else:
            g[0] += 1
            g[2] += total_mxn(c) or Decimal("0")
    for (periodo, direccion, tipo), (vig, canc, total) in sorted(grupos.items()):
        h.append([periodo, CARPETA.get(direccion, direccion),
                  NOMBRE_TIPO.get(tipo, tipo), vig, canc, total])
        h.cell(row=h.max_row, column=6).number_format = _FORMATO_IMPORTE
    h["A1"].font = Font(bold=True, size=13)
    for letra, ancho in (("A", 12), ("B", 12), ("C", 12), ("D", 10), ("E", 11), ("F", 18)):
        h.column_dimensions[letra].width = ancho


def _marcados(db: Session, filas: list[Comprobante]) -> dict[str, dict[str, str]]:
    """69-B/69 de las contrapartes, en lotes (un IN enorme rompe SQLite y estorba a Postgres)."""
    rfcs = sorted({_contraparte(c) for c in filas if _contraparte(c)})
    salida: dict[str, dict[str, str]] = {}
    for i in range(0, len(rfcs), 900):
        salida.update(listas.rfcs_marcados(db, rfcs[i:i + 900]))
    return salida


def _libro(db: Session, cliente: Cliente, filas: list[Comprobante], filtros: Filtros) -> bytes:
    marcados = _marcados(db, filas)
    wb = Workbook()
    wb.remove(wb.active)
    _hoja_listado(wb, "Emitidos", [c for c in filas if c.direccion == "emitido"], marcados)
    _hoja_listado(wb, "Recibidos", [c for c in filas if c.direccion == "recibido"], marcados)
    _hoja_resumen(wb, cliente, filas, filtros)
    return libro_a_bytes(wb)


def excel_listado(db: Session, cliente: Cliente, filtros: Filtros) -> tuple[bytes, int]:
    """El `.xlsx` del listado y cuántos comprobantes trae."""
    _exigir_tope(db, cliente, filtros, MAX_EXCEL, "Excel")
    filas = _comprobantes(db, cliente, filtros)
    return _libro(db, cliente, filas, filtros), len(filas)


def zip_de_xml(
    db: Session, cliente: Cliente, filtros: Filtros, almacen: Almacenamiento | None = None
) -> ResultadoZip:
    """ZIP con los XML originales por carpeta y mes, más el listado. Posición al inicio."""
    _exigir_tope(db, cliente, filtros, MAX_ZIP, "ZIP")
    almacen = almacen or obtener_almacenamiento()
    filas = _comprobantes(db, cliente, filtros)
    destino = tempfile.SpooledTemporaryFile(max_size=_MEMORIA_ZIP)  # noqa: SIM115 — se entrega abierto
    faltantes: list[str] = []
    try:
        with zipfile.ZipFile(destino, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for c in filas:
                carpeta = CARPETA.get(c.direccion, "Otros")
                try:
                    datos = leer_xml_original(c, almacen)
                except Exception:  # noqa: BLE001 — un XML perdido no cancela la exportación
                    faltantes.append(f"{c.uuid}\t{carpeta}\t{c.fecha:%Y-%m-%d}")
                    continue
                zf.writestr(f"{carpeta}/{c.fecha:%Y-%m}/{c.uuid}.xml", datos)
            zf.writestr("listado.xlsx", _libro(db, cliente, filas, filtros))
            if faltantes:
                zf.writestr(
                    "FALTANTES.txt",
                    "Estos CFDI están en la bóveda pero su XML no se pudo leer del almacén (o no "
                    "coincide con su huella). Vuelve a subirlos o descárgalos de nuevo del SAT.\n\n"
                    "UUID\tCarpeta\tFecha\n" + "\n".join(faltantes) + "\n",
                )
    except Exception:
        destino.close()
        raise
    destino.seek(0)
    return ResultadoZip(destino, len(filas) - len(faltantes), faltantes)
