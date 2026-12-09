"""
Estados financieros que completan el juego de la NIF B-1, desde la balanza.

- **Estado de flujos de efectivo** (NIF B-2, método indirecto).
- **Estado de cambios en el capital contable** (NIF B-4): `capital_contable.py`.

El estado de resultados (NIF B-3) y el balance general (NIF B-6) están en `reportes.py`;
estos dos usan la misma fuente (`balanza.totales_por_cuenta`), la misma clasificación por
código agrupador (`reportes.seccion`) y el mismo formato de respuesta (`columnas` +
`lineas` + `resumen` + `cuadra`). Por eso la tabla, el Excel y el PDF existentes los pintan
sin cambios.

FLUJO DE EFECTIVO (método indirecto)
------------------------------------
Para cualquier cuenta de balance que no sea efectivo, su efecto en el efectivo del periodo es
`abonos − cargos`: si los clientes suben (cargo), el efectivo baja; si los proveedores suben
(abono), el efectivo sube. Como en una balanza cuadrada Σ(cargos − abonos) = 0, la suma de los
efectos es la variación del efectivo. Por eso `cuadra` sólo falla si la balanza no cuadra o
si hay cuentas de orden que no netean: el valor del estado está en la CLASIFICACIÓN, no en el
cuadre.

La clasificación es una tabla explícita por código agrupador del SAT (`RUBRO_POR_AGRUPADOR`,
NIF B-2 §§ 30-45), no por sección del balance. Por ejemplo, un préstamo bancario a corto
plazo (204) es financiamiento aunque sea pasivo a corto:

- Efectivo y equivalentes: 101, 102 y **sólo 103.01** (inversiones temporales). 103.02
  (fideicomisos) y 103.03 (otras inversiones) no cumplen por sí solas la definición de
  equivalente (alta liquidez, vencimiento ≤ 3 meses): van a inversión (§D-C6).
- Operación, partidas sin flujo: 171, 172 y 183 (depreciación, deterioro y amortización
  acumuladas); 185, 187 y 189 (impuestos y PTU diferidos activos, deterioro de inversiones);
  257, 259 y 260 (PTU e impuestos diferidos, pasivos diferidos).
- Operación, activos y pasivos de operación: 105 y 107 a 121 (clientes, deudores, estimaciones,
  pagos anticipados, impuestos, inventarios, anticipos), 201 a 203, 205 a 213 y 215 a 218
  (proveedores, acreedores, impuestos, provisiones de nómina, PTU por pagar), 253 y 255
  (cobros anticipados y beneficios a empleados a largo plazo).
- Inversión: 103.02, 103.03, 104, 106 (préstamos otorgados), 151 a 170, 173 a 182, 184, 186,
  188, 190 y 191 (activo fijo, intangibles, depósitos, inversiones permanentes).
- Financiamiento: 204 y 254 (instrumentos financieros), 214 (dividendos por pagar), 251,
  252, 256 y 258 (deudas a largo plazo) y todo el capital contable (3xx).
- Si la cuenta no tiene agrupador numérico o su mayor no está en la tabla, se usa su sección:
  activo circulante y pasivo a corto → operación; activo no circulante → inversión; pasivo a
  largo y capital → financiamiento.
- Las cuentas de orden no se usan (van en pares que netean cero). Si no netean, su neto queda
  en la diferencia del cuadre.

Las pólizas de cierre anual NUNCA entran a este estado, aunque se pida `incluir_cierre`: el
cierre sólo pasa el resultado a capital y no mueve efectivo.

SIMPLIFICACIONES (decisión abierta §D-C6 en `docs/decisiones-contables.md`):
- El primer renglón es la utilidad neta, no la utilidad antes de impuestos de la NIF B-2, y
  no separa los intereses ni el ISR pagados (las cuentas de balance no dicen cuánto se pagó).
- Venta o baja de activo fijo: el cargo a la depreciación acumulada resta en operación, y la
  utilidad o pérdida en venta no se elimina del resultado. El neto del periodo es correcto;
  la separación entre operación e inversión de esa venta, no.

El estado de cambios en el capital contable (NIF B-4) está en `capital_contable.py`.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.contabilidad import catalogo
from app.contabilidad.asientos import CERO
from app.contabilidad.balanza import totales_por_cuenta
from app.contabilidad.estados_nif_etiquetas import ETIQUETAS_NIF
from app.contabilidad.reportes import (
    ETIQUETAS,
    Agregador,
    Fila,
    Opciones,
    Presentador,
    _encabezado,
    _mayor,
    rango_comparativo,
    seccion,
)
from app.exceptions import FiscalAgentError
from app.modelos.contabilidad import CuentaContable
from app.modelos.nucleo import Cliente


def _rango(a: int, b: int) -> set[int]:
    return set(range(a, b + 1))


# NIF B-2 por código agrupador del SAT (Anexo 24). Ver el docstring del módulo.
RUBRO_POR_AGRUPADOR: dict[int, str] = {
    101: "efectivo", 102: "efectivo",
    **dict.fromkeys({171, 172, 183, 185, 187, 189, 257, 259, 260}, "sin_flujo"),
    **dict.fromkeys({105, *_rango(107, 121), *_rango(201, 203), *_rango(205, 213),
                     *_rango(215, 218), 253, 255}, "capital_trabajo"),
    **dict.fromkeys({104, 106, *_rango(151, 170), *_rango(173, 182), 184, 186, 188, 190, 191},
                    "inversion"),
    **dict.fromkeys({204, 214, 251, 252, 254, 256, 258}, "financiamiento"),
}
EQUIVALENTES = ("103.01",)  # sólo inversiones temporales (§D-C6)
POR_SECCION = {"activo_circulante": "capital_trabajo", "pasivo_corto": "capital_trabajo",
               "activo_no_circulante": "inversion", "pasivo_largo": "financiamiento",
               "capital": "financiamiento"}
RESULTADOS = {"ingresos", "costo", "gastos", "otros_ingresos", "otros_gastos", "impuestos"}


def _validar(desde: date, hasta: date, op: Opciones) -> None:
    if desde > hasta:
        raise FiscalAgentError("'desde' no puede ser posterior a 'hasta'.", 422)
    op.validar()


def rubro_flujo(cuenta: CuentaContable) -> str | None:
    """`efectivo`, `resultado`, `sin_flujo`, `capital_trabajo`, `inversion`, `financiamiento`
    o None (cuentas de orden). Tabla por agrupador; si no aplica, por sección."""
    sec = seccion(cuenta)
    if sec in RESULTADOS:
        return "resultado"
    if sec == "orden":
        return None
    mayor = _mayor(cuenta)
    if mayor == 103:
        codigo = cuenta.codigo_agrupador or ""
        return "efectivo" if codigo.startswith(EQUIVALENTES) else "inversion"
    if mayor is not None and 300 <= mayor < 400:
        return "financiamiento"
    if mayor in RUBRO_POR_AGRUPADOR:
        return RUBRO_POR_AGRUPADOR[mayor]
    return POR_SECCION.get(sec)


def _etiquetas(idioma: str) -> dict[str, str]:
    return {**ETIQUETAS[idioma], **ETIQUETAS_NIF[idioma]}


class _Presentador(Presentador):
    """El de `reportes.py`, con las etiquetas de estos dos estados."""

    def __init__(self, op: Opciones, columnas: list[str]) -> None:
        super().__init__(op, columnas)
        self.t = _etiquetas(op.idioma)


def _encabezado_nif(op: Opciones, cliente: Cliente, reporte: str, desde: date, hasta: date,
                    comp: tuple[date, date] | None) -> dict[str, Any]:
    """`reportes._encabezado` con el título de este módulo."""
    return {**_encabezado(op, cliente, "estado_resultados", desde, hasta, comp),
            "reporte": reporte, "titulo": ETIQUETAS_NIF[op.idioma][reporte]}


class _AgregadorFlujo(Agregador):
    """Como `Agregador`, pero la sección la da el rubro del flujo y el valor ya viene con signo."""

    def sumar_en(self, sec: str, hoja: CuentaContable, columna: str, valor: Decimal) -> None:
        """Suma `valor` a la sección `sec`, en la cuenta y sus ancestros (o su agrupador)."""
        tot = self.totales.setdefault(sec, {})
        tot[columna] = tot.get(columna, CERO) + valor
        filas = self.filas.setdefault(sec, {})
        for clave, numero, nombre, nivel, cid in self._llaves(hoja):
            f = filas.get(clave)
            if f is None:
                f = filas[clave] = Fila(clave, numero, nombre, nivel, cid)
            f.valores[columna] = f.valores.get(columna, CERO) + valor
            f.tiene_movimiento = f.tiene_movimiento or valor != 0


def _cargar_flujo(ag: _AgregadorFlujo, db: Session, cliente: Cliente, desde: date, hasta: date,
                  columna: str) -> dict[str, Decimal]:
    """Suma los efectos de un rango. Devuelve efectivo inicial/final y el neto de orden."""
    hojas = totales_por_cuenta(db, cliente, desde, hasta, incluir_cierre=False)
    caja = {"inicial": CERO, "final": CERO, "orden": CERO}
    for cid, t in hojas.items():
        cuenta = ag.por_id.get(cid)
        if cuenta is None:
            continue
        rubro = rubro_flujo(cuenta)
        if rubro == "efectivo":
            caja["inicial"] += t.inicial
            caja["final"] += t.final
        elif rubro is None:
            caja["orden"] += t.cargos - t.abonos
        else:
            ag.sumar_en(rubro, cuenta, columna, t.abonos - t.cargos)
    return caja


def flujo_efectivo(db: Session, cliente: Cliente, desde: date, hasta: date,
                   op: Opciones) -> dict[str, Any]:
    """Estado de flujos de efectivo del periodo, método indirecto, con comparativo."""
    _validar(desde, hasta, op)
    comp = rango_comparativo(desde, hasta, op.comparar)
    columnas = ["importe"] + (["comparativo", "variacion"] if comp else [])
    datos = ["importe"] + (["comparativo"] if comp else [])
    ag = _AgregadorFlujo(catalogo.cuentas(db, cliente), op)
    caja = {"importe": _cargar_flujo(ag, db, cliente, desde, hasta, "importe")}
    if comp:
        caja["comparativo"] = _cargar_flujo(ag, db, cliente, *comp, "comparativo")
    p = _Presentador(op, columnas)
    t = _etiquetas(op.idioma)

    def valores(sec: str) -> dict[str, Decimal]:
        return {c: ag.total(sec, c) for c in datos}

    def cuentas(sec: str) -> None:
        for f in ag.renglones(sec):
            p.cuenta(f)

    p.encabezado("actividades_operacion")
    p.total("resultado_periodo", valores("resultado"))
    if ag.renglones("sin_flujo"):
        p.encabezado("sin_flujo")
        cuentas("sin_flujo")
    p.encabezado("capital_trabajo")
    cuentas("capital_trabajo")
    operacion = {c: ag.total("resultado", c) + ag.total("sin_flujo", c)
                 + ag.total("capital_trabajo", c) for c in datos}
    p.total("flujo_operacion", operacion)
    p.encabezado("actividades_inversion")
    cuentas("inversion")
    p.total("flujo_inversion", valores("inversion"))
    p.encabezado("actividades_financiamiento")
    cuentas("financiamiento")
    p.total("flujo_financiamiento", valores("financiamiento"))
    variacion = {c: operacion[c] + ag.total("inversion", c) + ag.total("financiamiento", c)
                 for c in datos}
    p.total("variacion_efectivo", variacion, tipo="total")
    p.total("efectivo_inicial", {c: caja[c]["inicial"] for c in datos})
    p.total("efectivo_final", {c: caja[c]["final"] for c in datos}, tipo="total")
    real = caja["importe"]["final"] - caja["importe"]["inicial"]
    diferencia = real - variacion["importe"]
    return {
        **_encabezado_nif(op, cliente, "flujo_efectivo", desde, hasta, comp),
        "columnas": p.columnas_dict(), "lineas": p.lineas,
        "resumen": {
            "resultado_periodo": p.importe(ag.total("resultado", "importe")),
            "flujo_operacion": p.importe(operacion["importe"]),
            "flujo_inversion": p.importe(ag.total("inversion", "importe")),
            "flujo_financiamiento": p.importe(ag.total("financiamiento", "importe")),
            "variacion_efectivo": p.importe(variacion["importe"]),
            "efectivo_inicial": p.importe(caja["importe"]["inicial"]),
            "efectivo_final": p.importe(caja["importe"]["final"]),
            "cuentas_de_orden": p.importe(caja["importe"]["orden"]),
        },
        "cuadra": diferencia == 0, "diferencia": p.importe(diferencia),
        "cuadre_etiqueta": t["variacion_efectivo"] + " = efectivo final − inicial"
        if op.idioma == "es" else "Net change = ending − beginning cash",
    }
