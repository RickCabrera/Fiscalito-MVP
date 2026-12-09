"""
Estados financieros que completan el juego de la NIF B-1, desde la balanza.

- **Estado de flujos de efectivo** (NIF B-2, método indirecto).
- **Estado de cambios en el capital contable** (NIF B-4).

El estado de resultados (NIF B-3) y el balance general (NIF B-6) están en `reportes.py`;
estos dos usan la misma fuente (`balanza.totales_por_cuenta`), la misma clasificación por
código agrupador (`reportes.seccion`) y el mismo formato de respuesta (`columnas` +
`lineas` + `resumen` + `cuadra`). Por eso la tabla, el Excel y el PDF existentes los pintan
sin cambios.

FLUJO DE EFECTIVO (método indirecto)
------------------------------------
Efectivo y equivalentes = cuentas afectables con agrupador 101 (caja), 102 (bancos) y
103 (inversiones temporales, son de activo circulante). Para cualquier otra cuenta de
balance, su efecto en el efectivo del periodo es `abonos − cargos`: si los clientes suben
(cargo), el efectivo baja; si los proveedores suben (abono), el efectivo sube. Como en una
balanza cuadrada Σ(cargos − abonos) = 0 en todas las cuentas, la suma de los efectos es
exactamente la variación del efectivo. Esa es la prueba de `cuadra`. Clasificación:

- Operación: el resultado neto del periodo (cuentas de resultados); las **partidas sin flujo**
  (variación de la depreciación 171, del deterioro 172 y de la amortización acumulada 183);
  y el **capital de trabajo** (activo circulante sin efectivo y pasivo a corto plazo).
- Inversión: el resto del activo no circulante.
- Financiamiento: pasivo a largo plazo y capital contable.
- Las cuentas de orden no se usan (van en pares que netean cero). Si no netean, su neto
  queda en la diferencia del cuadre.

Las pólizas de cierre anual NUNCA entran a este estado, aunque se pida `incluir_cierre`: el
cierre sólo pasa el resultado a capital y no mueve efectivo.

SIMPLIFICACIONES: el primer renglón es la utilidad neta, no la utilidad antes de impuestos
de la NIF B-2 §50, y no separa los intereses ni el ISR pagados. Para separarlos haría falta
conocer el flujo de cada pago (las cuentas de balance no lo dicen). Esto se deja abierto
para la revisión de la contadora (ver `docs/api-contract.md`).

CAMBIOS EN EL CAPITAL CONTABLE
------------------------------
Una columna por componente del capital, según el agrupador SAT del mayor: 301 capital
social, 302 patrimonio, 303 reserva legal, 304 resultados de ejercicios anteriores, 305
resultado del ejercicio (más las cuentas de resultados que aún no se cierran) y 306 otras.
Un agrupador de capital que no está en la lista, o que no es numérico, va a 306. Renglones:
saldos al inicio, aumentos (abonos), disminuciones (cargos), resultado integral del periodo
(movimiento de las cuentas de resultados) y saldos al final. El total de los saldos al final
es el "Total capital contable" del balance general al mismo `hasta`: así se comprueba.
Igual que en el flujo, la póliza de cierre anual NO entra aunque se pida `incluir_cierre`: en
este sistema el cierre salda TODAS las cuentas (también las de balance, que reabre la póliza
de apertura del 1 de enero), así que con ella el capital final del 31 de diciembre saldría en
cero. El traspaso del resultado a 304 se ve en el periodo de la apertura del año siguiente.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.contabilidad import catalogo
from app.contabilidad.asientos import CERO
from app.contabilidad.balanza import totales_por_cuenta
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

EFECTIVO = {101, 102, 103}
SIN_FLUJO = {171, 172, 183}
COMPONENTES = ("c301", "c302", "c303", "c304", "c305", "c306")
RESULTADOS = {"ingresos", "costo", "gastos", "otros_ingresos", "otros_gastos", "impuestos"}


def _validar(desde: date, hasta: date, op: Opciones) -> None:
    if desde > hasta:
        raise FiscalAgentError("'desde' no puede ser posterior a 'hasta'.", 422)
    op.validar()


def rubro_flujo(cuenta: CuentaContable) -> str | None:
    """`efectivo`, `resultado`, `sin_flujo`, `capital_trabajo`, `inversion`, `financiamiento`
    o None (cuentas de orden)."""
    sec = seccion(cuenta)
    mayor = _mayor(cuenta)
    if sec in RESULTADOS:
        return "resultado"
    if sec == "activo_circulante":
        return "efectivo" if mayor in EFECTIVO else "capital_trabajo"
    if sec == "pasivo_corto":
        return "capital_trabajo"
    if sec == "activo_no_circulante":
        return "sin_flujo" if mayor in SIN_FLUJO else "inversion"
    if sec in ("pasivo_largo", "capital"):
        return "financiamiento"
    return None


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
    p = Presentador(op, columnas)
    t = ETIQUETAS[op.idioma]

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
        **_encabezado(op, cliente, "flujo_efectivo", desde, hasta, comp),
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


def componente(cuenta: CuentaContable) -> str:
    """La columna del estado de cambios en el capital de una cuenta de capital o resultados."""
    if seccion(cuenta) in RESULTADOS:
        return "c305"
    mayor = _mayor(cuenta)
    clave = f"c{mayor}"
    return clave if clave in COMPONENTES else "c306"


def cambios_capital(db: Session, cliente: Cliente, desde: date, hasta: date,
                    op: Opciones) -> dict[str, Any]:
    """Estado de cambios en el capital contable del periodo (sin comparativo)."""
    _validar(desde, hasta, op)
    op.comparar = "ninguno"
    por_id = {c.id: c for c in catalogo.cuentas(db, cliente)}
    hojas = totales_por_cuenta(db, cliente, desde, hasta, incluir_cierre=False)
    renglones = ("inicial", "aumentos", "disminuciones", "resultado", "final")
    m: dict[str, dict[str, Decimal]] = {r: {c: CERO for c in COMPONENTES} for r in renglones}
    for cid, t in hojas.items():
        cuenta = por_id.get(cid)
        if cuenta is None:
            continue
        sec = seccion(cuenta)
        if sec != "capital" and sec not in RESULTADOS:
            continue
        col = componente(cuenta)
        # Capital y resultados se presentan con saldo acreedor positivo.
        m["inicial"][col] += -t.inicial
        m["final"][col] += -t.final
        if sec in RESULTADOS:
            m["resultado"][col] += t.abonos - t.cargos
        else:
            m["aumentos"][col] += t.abonos
            m["disminuciones"][col] -= t.cargos
    usados = [c for c in COMPONENTES if any(m[r][c] for r in renglones)] or ["c301"]
    columnas = [*usados, "total_capital_contable"]
    for r in renglones:
        m[r]["total_capital_contable"] = sum((m[r][c] for c in usados), CERO)
    p = Presentador(op, columnas)
    t = ETIQUETAS[op.idioma]
    claves = {"inicial": "saldo_inicial_capital", "aumentos": "aumentos_capital",
              "disminuciones": "disminuciones_capital", "resultado": "resultado_integral",
              "final": "saldo_final_capital"}
    for r in renglones:
        p.total(claves[r], m[r], tipo="total" if r == "final" else "subtotal")
    # Prueba interna: inicial + movimientos = final, por componente.
    diferencia = sum(
        (m["inicial"][c] + m["aumentos"][c] + m["disminuciones"][c] + m["resultado"][c]
         - m["final"][c] for c in usados), CERO)
    return {
        **_encabezado(op, cliente, "cambios_capital", desde, hasta, None),
        "columnas": [{"clave": c, "etiqueta": t[c]} for c in columnas], "lineas": p.lineas,
        "resumen": {
            "capital_inicial": p.importe(m["inicial"]["total_capital_contable"]),
            "aumentos": p.importe(m["aumentos"]["total_capital_contable"]),
            "disminuciones": p.importe(m["disminuciones"]["total_capital_contable"]),
            "resultado_integral": p.importe(m["resultado"]["total_capital_contable"]),
            "capital_final": p.importe(m["final"]["total_capital_contable"]),
        },
        "cuadra": diferencia == 0, "diferencia": p.importe(diferencia),
        "cuadre_etiqueta": "Saldo inicial + movimientos = saldo final"
        if op.idioma == "es" else "Opening + movements = closing",
    }
