"""
Estado de cambios en el capital contable (NIF B-4), desde la balanza.

Comparte fuente, clasificación, forma de respuesta, presentador y etiquetas con el flujo de
efectivo (`estados_nif.py`) y con los estados de `reportes.py`.

CAMBIOS EN EL CAPITAL CONTABLE
------------------------------
Una columna por componente del capital, según el agrupador SAT del mayor: 301 capital
social, 302 patrimonio, 303 reserva legal, 304 resultados de ejercicios anteriores, 305
resultado del ejercicio (más las cuentas de resultados que aún no se cierran) y 306 otras.
Un agrupador de capital que no está en la lista, o que no es numérico, va a 306. Renglones:
saldos al inicio, aumentos (abonos), disminuciones (cargos), resultado del periodo
(movimiento de las cuentas de resultados) y saldos al final.

SIMPLIFICACIÓN (§D-C6): aumentos y disminuciones van en bruto, no por concepto
(aportaciones, reembolsos, dividendos, traspasos), porque la póliza no lo dice. Un traspaso
entre componentes aparece en los dos renglones. El resultado del periodo es el resultado neto:
si hubiera otro resultado integral (ORI) en 306, cae en aumentos o disminuciones.

CUADRE: el capital final debe ser igual a activo − pasivo a `hasta` (los saldos finales de las
cuentas de activo y pasivo de la misma balanza, más el neto de orden). Es la misma prueba del
balance general: falla si la balanza no cuadra (p. ej. saldos iniciales mal capturados).

La póliza de cierre anual NO entra aunque se pida `incluir_cierre`: en este sistema el cierre
salda TODAS las cuentas (también las de balance, que reabre la apertura del 1 de enero), así
que con ella el capital final del 31 de diciembre saldría en cero. El traspaso del resultado a
304 se ve en el periodo que contiene la apertura del año siguiente. Compáralo contra el balance
general SIN pólizas de cierre.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.contabilidad import catalogo
from app.contabilidad.asientos import CERO
from app.contabilidad.balanza import totales_por_cuenta
from app.contabilidad.estados_nif import (
    RESULTADOS,
    _encabezado_nif,
    _etiquetas,
    _Presentador,
    _validar,
)
from app.contabilidad.reportes import Opciones, _mayor, seccion
from app.modelos.contabilidad import CuentaContable
from app.modelos.nucleo import Cliente

COMPONENTES = ("c301", "c302", "c303", "c304", "c305", "c306")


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
    op = replace(op, comparar="ninguno")
    _validar(desde, hasta, op)
    por_id = {c.id: c for c in catalogo.cuentas(db, cliente)}
    hojas = totales_por_cuenta(db, cliente, desde, hasta, incluir_cierre=False)
    renglones = ("inicial", "aumentos", "disminuciones", "resultado", "final")
    m: dict[str, dict[str, Decimal]] = {r: {c: CERO for c in COMPONENTES} for r in renglones}
    activo_menos_pasivo = CERO  # saldo deudor de activo, pasivo y orden: la otra mitad
    for cid, t in hojas.items():
        cuenta = por_id.get(cid)
        if cuenta is None:
            continue
        sec = seccion(cuenta)
        if sec != "capital" and sec not in RESULTADOS:
            activo_menos_pasivo += t.final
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
    p = _Presentador(op, columnas)
    t = _etiquetas(op.idioma)
    claves = {"inicial": "saldo_inicial_capital", "aumentos": "aumentos_capital",
              "disminuciones": "disminuciones_capital", "resultado": "resultado_integral",
              "final": "saldo_final_capital"}
    for r in renglones:
        p.total(claves[r], m[r], tipo="total" if r == "final" else "subtotal")
    # Capital final contra activo − pasivo de la misma balanza (la prueba del balance).
    diferencia = activo_menos_pasivo - m["final"]["total_capital_contable"]
    return {
        **_encabezado_nif(op, cliente, "cambios_capital", desde, hasta, None),
        "columnas": [{"clave": c, "etiqueta": t[c]} for c in columnas], "lineas": p.lineas,
        "resumen": {
            "capital_inicial": p.importe(m["inicial"]["total_capital_contable"]),
            "aumentos": p.importe(m["aumentos"]["total_capital_contable"]),
            "disminuciones": p.importe(m["disminuciones"]["total_capital_contable"]),
            "resultado_integral": p.importe(m["resultado"]["total_capital_contable"]),
            "capital_final": p.importe(m["final"]["total_capital_contable"]),
            "activo_menos_pasivo": p.importe(activo_menos_pasivo),
        },
        "cuadra": diferencia == 0, "diferencia": p.importe(diferencia),
        "cuadre_etiqueta": "Capital final = activo − pasivo"
        if op.idioma == "es" else "Closing equity = assets − liabilities",
    }
