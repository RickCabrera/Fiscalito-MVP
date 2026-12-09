"""
CONTA-NIF: estado de flujos de efectivo (NIF B-2) y de cambios en el capital (NIF B-4).

"Listo cuando": con el mismo ejercicio sintético de P2-05, el flujo explica al centavo la
variación de caja y bancos, cada partida cae en operación, inversión o financiamiento según
su agrupador, el cierre anual no altera el flujo, y el capital final del estado de cambios
es el "Total capital contable" del balance general. Por API: otro despacho = 404 y el
Excel se abre con la prueba de cuadre.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.contabilidad import balanza, capital_contable, catalogo, cierre, estados_nif, reportes
from app.modelos.nucleo import Cliente
from app.tenancy import asegurar_usuario
from tests.plan_p.conta_sintetico import RFC_CLIENTE
from tests.plan_p.test_contabilidad_reportes import cuentas, ejercicio_2026, linea, poliza

D = Decimal
ANIO = (date(2026, 1, 1), date(2026, 12, 31))


@pytest.fixture
def cliente(db_sesion):
    asegurar_usuario(db_sesion, "uid-nif")
    c = Cliente(despacho_id="uid-nif", clave="taller", nombre="Taller", rfc=RFC_CLIENTE)
    db_sesion.add(c)
    db_sesion.flush()
    catalogo.sembrar_base(db_sesion, c)
    return c


@pytest.fixture
def dos_despachos(sesionador):
    db = sesionador()
    asegurar_usuario(db, "uid-a")
    asegurar_usuario(db, "uid-b")
    db.add_all([Cliente(despacho_id="uid-a", clave="taller", nombre="Taller", rfc=RFC_CLIENTE),
                Cliente(despacho_id="uid-b", clave="otro", nombre="Otro", rfc=RFC_CLIENTE)])
    db.commit()
    db.close()


def _fila(rep: dict, cs: dict, numero: str) -> str:
    return linea(rep, f"c:{cs[numero].id}")["valores"]["importe"]


# ── flujo de efectivo ──


def test_rubros_por_codigo_agrupador(db_sesion, cliente):
    cs = cuentas(db_sesion, cliente)
    esperado = {"101.01": "efectivo", "102.01.01": "efectivo", "105.01": "capital_trabajo",
                "115.01": "capital_trabajo", "201.01": "capital_trabajo",
                "209.01": "capital_trabajo", "156.01": "inversion", "171.03": "sin_flujo",
                "301.01": "financiamiento", "401.01": "resultado", "601.84": "resultado"}
    for numero, rubro in esperado.items():
        assert estados_nif.rubro_flujo(cs[numero]) == rubro, numero


def _subcuenta(db, cliente, numero: str, agrupador: str, tipo: str) -> None:
    naturaleza = "deudora" if tipo == "activo" else "acreedora"
    catalogo.crear(db, cliente, numero=numero, nombre=f"Sintética {numero}",
                   codigo_agrupador=agrupador, naturaleza=naturaleza, tipo=tipo)


def test_la_tabla_va_por_agrupador_no_por_seccion(db_sesion, cliente):
    """Revisor: un préstamo bancario a corto (204) es financiamiento, no operación."""
    _subcuenta(db_sesion, cliente, "204.99", "204.01", "pasivo")   # préstamo a corto
    _subcuenta(db_sesion, cliente, "214.99", "214.01", "pasivo")   # dividendos por pagar
    _subcuenta(db_sesion, cliente, "259.99", "259.01", "pasivo")   # impuestos diferidos
    _subcuenta(db_sesion, cliente, "253.99", "253.01", "pasivo")   # cobros anticipados LP
    _subcuenta(db_sesion, cliente, "106.99", "106.01", "activo")   # préstamo otorgado
    _subcuenta(db_sesion, cliente, "103.91", "103.01", "activo")   # inversión temporal
    _subcuenta(db_sesion, cliente, "103.92", "103.02", "activo")   # fideicomiso
    cs = cuentas(db_sesion, cliente)
    rubro = {n: estados_nif.rubro_flujo(cs[n]) for n in
             ("204.99", "214.99", "259.99", "253.99", "106.99", "103.91", "103.92")}
    assert rubro == {"204.99": "financiamiento", "214.99": "financiamiento",
                     "259.99": "sin_flujo", "253.99": "capital_trabajo",
                     "106.99": "inversion", "103.91": "efectivo", "103.92": "inversion"}
    poliza(db_sesion, cliente, date(2026, 2, 1), ("102.01.01", "1000", "0"),
           ("204.99", "0", "1000"))
    poliza(db_sesion, cliente, date(2026, 2, 2), ("103.92", "300", "0"),
           ("102.01.01", "0", "300"))
    fe = estados_nif.flujo_efectivo(db_sesion, cliente, *ANIO, reportes.Opciones())
    r = fe["resumen"]
    assert r["flujo_operacion"] == "0.00"
    assert r["flujo_financiamiento"] == "1000.00" and r["flujo_inversion"] == "-300.00"
    assert r["efectivo_final"] == "700.00" and fe["cuadra"]


def test_flujo_del_ejercicio_explica_la_variacion_de_bancos(db_sesion, cliente):
    ejercicio_2026(db_sesion, cliente)
    cs = cuentas(db_sesion, cliente)
    fe = estados_nif.flujo_efectivo(db_sesion, cliente, *ANIO, reportes.Opciones())
    r = fe["resumen"]
    # Bancos: +100,000 capital −50,000 inventario −15,300 gastos +58,000 cobranza = 92,700.
    assert (r["efectivo_inicial"], r["efectivo_final"]) == ("0.00", "92700.00")
    assert r["resultado_periodo"] == "43700.00"           # = utilidad neta del ER anual
    # Operación: 43,700 + 1,000 depreciación − 58,000 clientes − 10,000 inventario
    #            + 16,000 IVA por pagar + 20,000 proveedores = 12,700.
    assert r["flujo_operacion"] == "12700.00"
    assert r["flujo_inversion"] == "-20000.00"            # compra de activo fijo
    assert r["flujo_financiamiento"] == "100000.00"       # aportación de capital
    assert r["variacion_efectivo"] == "92700.00"
    assert fe["cuadra"] and fe["diferencia"] == "0.00"
    assert _fila(fe, cs, "105.01") == "-58000.00"
    assert _fila(fe, cs, "171.03") == "1000.00"
    assert _fila(fe, cs, "201.01") == "20000.00"
    er = reportes.estado_resultados(db_sesion, cliente, *ANIO, reportes.Opciones())
    assert r["resultado_periodo"] == er["resumen"]["utilidad_neta"]


def test_flujo_de_un_mes_parte_del_saldo_de_bancos(db_sesion, cliente):
    ejercicio_2026(db_sesion, cliente)
    fe = estados_nif.flujo_efectivo(db_sesion, cliente, date(2026, 4, 1), date(2026, 4, 30),
                                    reportes.Opciones(comparar="periodo_anterior"))
    r = fe["resumen"]
    assert (r["efectivo_inicial"], r["efectivo_final"]) == ("34700.00", "92700.00")
    assert r["flujo_operacion"] == "58000.00" and fe["cuadra"]
    # Comparativo marzo: −15,300 de bancos (gasto pagado).
    final = linea(fe, "variacion_efectivo")["valores"]
    assert final["comparativo"] == "-15300.00"
    assert final["variacion"] == "73300.00"


def test_el_cierre_anual_no_mueve_el_flujo(db_sesion, cliente):
    ejercicio_2026(db_sesion, cliente)
    antes = estados_nif.flujo_efectivo(db_sesion, cliente, *ANIO, reportes.Opciones())
    cierre.cierre_anual(db_sesion, cliente, 2026, "u", traspasar_resultado=True)
    despues = estados_nif.flujo_efectivo(db_sesion, cliente, *ANIO,
                                         reportes.Opciones(incluir_cierre=True))
    assert despues["resumen"] == antes["resumen"] and despues["cuadra"]


def test_cuentas_de_orden_que_no_netean_quedan_en_la_diferencia(db_sesion, cliente):
    catalogo.crear(db_sesion, cliente, numero="899.01", nombre="Orden sintética",
                   codigo_agrupador="899.01", naturaleza="deudora", tipo="orden")
    poliza(db_sesion, cliente, date(2026, 6, 1), ("102.01.01", "500", "0"),
           ("899.01", "0", "500"))
    fe = estados_nif.flujo_efectivo(db_sesion, cliente, *ANIO, reportes.Opciones())
    assert not fe["cuadra"] and fe["diferencia"] == "500.00"


# ── cambios en el capital contable ──


def test_cambios_en_el_capital_cuadra_con_el_balance(db_sesion, cliente):
    ejercicio_2026(db_sesion, cliente)
    cc = capital_contable.cambios_capital(db_sesion, cliente, *ANIO, reportes.Opciones())
    assert [c["clave"] for c in cc["columnas"]] == ["c301", "c305", "total_capital_contable"]
    assert cc["resumen"] == {"capital_inicial": "0.00", "aumentos": "100000.00",
                             "disminuciones": "0.00", "resultado_integral": "43700.00",
                             "capital_final": "143700.00", "activo_menos_pasivo": "143700.00"}
    assert linea(cc, "saldo_final_capital")["valores"] == {
        "c301": "100000.00", "c305": "43700.00", "total_capital_contable": "143700.00"}
    assert cc["cuadra"]
    bg = reportes.balance_general(db_sesion, cliente, date(2026, 12, 31), reportes.Opciones())
    assert linea(bg, "total_capital")["valores"]["importe"] == cc["resumen"]["capital_final"]


def test_el_cuadre_del_capital_falla_si_la_balanza_no_cuadra(db_sesion, cliente):
    """Revisor: la prueba no es tautológica, es la del balance (capital = activo − pasivo)."""
    ejercicio_2026(db_sesion, cliente)
    cs = cuentas(db_sesion, cliente)
    balanza.guardar_saldos_iniciales(db_sesion, cliente, [(cs["101.01"].id, D("10"), D("0"))])
    cc = capital_contable.cambios_capital(db_sesion, cliente, *ANIO, reportes.Opciones())
    assert not cc["cuadra"] and cc["diferencia"] == "10.00"
    assert cc["resumen"]["activo_menos_pasivo"] == "143710.00"


def test_no_modifica_las_opciones_de_quien_llama(db_sesion, cliente):
    op = reportes.Opciones(comparar="anio_anterior")
    capital_contable.cambios_capital(db_sesion, cliente, *ANIO, op)
    assert op.comparar == "anio_anterior"


def test_el_cierre_no_borra_el_capital_y_el_anio_siguiente_lo_abre(db_sesion, cliente):
    poliza(db_sesion, cliente, date(2026, 5, 1), ("601.84", "3000", "0"),
           ("101.01", "0", "3000"))
    poliza(db_sesion, cliente, date(2026, 5, 2), ("101.01", "5000", "0"),
           ("301.01", "0", "5000"))
    cierre.cierre_anual(db_sesion, cliente, 2026, "u", traspasar_resultado=True)
    cc = capital_contable.cambios_capital(db_sesion, cliente, *ANIO,
                                     reportes.Opciones(incluir_cierre=True))
    final = linea(cc, "saldo_final_capital")["valores"]
    assert final["c301"] == "5000.00" and final["c305"] == "-3000.00"
    assert final["total_capital_contable"] == "2000.00" and cc["cuadra"]
    # El año siguiente arranca con esos saldos, ya con la pérdida en ejercicios anteriores.
    sig = capital_contable.cambios_capital(db_sesion, cliente, date(2027, 1, 1), date(2027, 1, 31),
                                      reportes.Opciones())
    inicio = linea(sig, "saldo_inicial_capital")["valores"]
    assert inicio["c304"] == "-3000.00" and inicio["c301"] == "5000.00"
    assert sig["resumen"]["capital_inicial"] == "2000.00"


def test_moneda_extranjera_divide_entre_el_tipo_de_cambio(db_sesion, cliente):
    ejercicio_2026(db_sesion, cliente)
    usd = estados_nif.flujo_efectivo(db_sesion, cliente, *ANIO,
                                     reportes.Opciones(moneda="USD", tipo_cambio=D("20")))
    assert usd["resumen"]["efectivo_final"] == "4635.00"


# ── API, Excel y multi-tenant ──


def test_api_excel_y_otro_despacho(api, dos_despachos):
    a, b = api("uid-a"), api("uid-b")
    base = "/api/v1/contabilidad/clientes/taller"
    a.post(f"{base}/cuentas/sembrar")
    cs = {c["numero"]: c["id"] for c in a.get(f"{base}/cuentas").json()["cuentas"]}
    r = a.post(f"{base}/polizas", json={"tipo": "diario", "fecha": "2026-03-10", "movimientos": [
        {"cuenta_id": cs["102.01.01"], "cargo": "1000.00"},
        {"cuenta_id": cs["301.01"], "abono": "1000.00"}]})
    assert r.status_code == 201, r.text
    q = "desde=2026-03-01&hasta=2026-03-31"
    fe = a.get(f"{base}/reportes/flujo-efectivo?{q}").json()
    assert fe["reporte"] == "flujo_efectivo" and fe["cuadra"]
    assert fe["resumen"]["flujo_financiamiento"] == "1000.00"
    cc = a.get(f"{base}/reportes/cambios-capital?{q}&comparar=anio_anterior").json()
    assert cc["comparativo"] is None and cc["resumen"]["capital_final"] == "1000.00"
    for reporte in ("flujo_efectivo", "cambios_capital"):
        x = a.get(f"{base}/reportes/excel?reporte={reporte}&{q}")
        assert x.status_code == 200, x.text
        ws = load_workbook(io.BytesIO(x.content)).active
        textos = [c.value for fila in ws.iter_rows() for c in fila if isinstance(c.value, str)]
        assert any(t.endswith(": cuadra") for t in textos), reporte
    assert b.get(f"{base}/reportes/flujo-efectivo?{q}").status_code == 404
    assert b.get(f"{base}/reportes/cambios-capital?{q}").status_code == 404
    assert a.get(f"{base}/reportes/flujo-efectivo?desde=2026-04-01&hasta=2026-03-01"
                 ).status_code == 422
