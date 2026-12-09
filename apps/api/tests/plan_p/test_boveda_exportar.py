"""
SAT-EXP: exportar la bóveda en bloque (ZIP de XML + Excel del listado).

"Listo cuando": con la bóveda cargada, un periodo sale en un ZIP con `Emitidos/` y
`Recibidos/` por mes y los XML byte por byte; el Excel trae una hoja por dirección y un
resumen, con totales sin cancelados; respeta filtros, despacho, topes y deja bitácora. CFDI
sintéticos (`cfdi_sintetico.py`): nada real.
"""

import io
import zipfile

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.boveda_cfdi import exportacion
from app.modelos.auditoria import EventoAuditoria
from app.modelos.cfdi import Comprobante
from app.modelos.nucleo import Cliente
from app.modelos.sat_verificacion import ContribuyenteListaSat
from app.tenancy import asegurar_usuario
from tests.plan_p.cfdi_sintetico import RFC_CLIENTE, RFC_PROVEEDOR, cfdi, pago, uuid_n

BASE = "/api/v1/boveda/clientes"

U_ENE = uuid_n(1)        # emitida, enero
U_FEB = uuid_n(2)        # emitida, febrero
U_GASTO = uuid_n(3)      # recibida de RFC_PROVEEDOR (en la 69-B), febrero
U_CANCELADA = uuid_n(4)  # emitida, febrero, cancelada ante el SAT
U_PAGO = uuid_n(5)       # complemento de pago, marzo
U_FORMULA = uuid_n(6)    # recibida con un nombre de emisor que Excel tomaría por fórmula

ORIGINALES = {
    U_ENE: cfdi(U_ENE, fecha="2026-01-10T09:00:00"),
    U_FEB: cfdi(U_FEB, fecha="2026-02-03T09:00:00", subtotal="2000.00", total="2320.00",
                iva="320.00"),
    U_GASTO: cfdi(U_GASTO, emisor=RFC_PROVEEDOR, receptor=RFC_CLIENTE,
                  fecha="2026-02-15T12:00:00"),
    U_CANCELADA: cfdi(U_CANCELADA, fecha="2026-02-20T09:00:00"),
    U_PAGO: pago(U_PAGO, [U_ENE]),
    U_FORMULA: cfdi(U_FORMULA, emisor="SINT010101AA1", receptor=RFC_CLIENTE,
                    fecha="2026-02-25T09:00:00").replace(
        b'Nombre="EMISOR SINTETICO"', b'Nombre="=HYPERLINK(&quot;http://x&quot;)"'),
}


@pytest.fixture
def almacen_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FISCALITO_ALMACEN_DIR", str(tmp_path / "almacen"))
    monkeypatch.delenv("FISCALITO_ALMACENAMIENTO", raising=False)
    return tmp_path / "almacen"


@pytest.fixture
def cargada(api, sesionador, almacen_dir):
    db = sesionador()
    asegurar_usuario(db, "uid-a")
    asegurar_usuario(db, "uid-b")
    db.add_all([
        Cliente(despacho_id="uid-a", clave="taller", nombre="Taller", rfc=RFC_CLIENTE),
        Cliente(despacho_id="uid-b", clave="otro", nombre="Otro", rfc=RFC_CLIENTE),
        ContribuyenteListaSat(lista="69b", rfc=RFC_PROVEEDOR, nombre="PROVEEDOR",
                              situacion="definitivo"),
    ])
    db.commit()
    db.close()
    a = api("uid-a")
    r = a.post(f"{BASE}/taller/cfdi",
               files=[("archivos", (f"{u}.xml", x, "text/xml")) for u, x in ORIGINALES.items()])
    assert r.json()["importados"] == len(ORIGINALES), r.text
    db = sesionador()
    db.scalar(select(Comprobante).where(Comprobante.uuid == U_CANCELADA)).estatus_sat = "cancelado"
    db.commit()
    db.close()
    return a


def _zip(r) -> zipfile.ZipFile:
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(r.content))


def _libro(contenido: bytes):
    return load_workbook(io.BytesIO(contenido))


def _uuids(hoja) -> list[str]:
    return [f[0] for f in hoja.iter_rows(min_row=2, values_only=True)
            if f[0] and not str(f[0]).startswith("Total")]


# ── ZIP ──


def test_zip_por_carpeta_y_mes_byte_por_byte(cargada):
    r = cargada.get(f"{BASE}/taller/exportar/zip")
    z = _zip(r)
    nombres = set(z.namelist())
    assert nombres == {
        f"Emitidos/2026-01/{U_ENE}.xml",
        f"Emitidos/2026-02/{U_FEB}.xml",
        f"Emitidos/2026-02/{U_CANCELADA}.xml",  # cancelado: se ve y se descarga
        f"Emitidos/{_mes_pago(cargada)}/{U_PAGO}.xml",
        f"Recibidos/2026-02/{U_GASTO}.xml",
        f"Recibidos/2026-02/{U_FORMULA}.xml",
        "listado.xlsx",
    }
    for nombre in nombres - {"listado.xlsx"}:
        uuid = nombre.rsplit("/", 1)[1].removesuffix(".xml")
        assert z.read(nombre) == ORIGINALES[uuid]
    assert r.headers["x-comprobantes"] == "6" and r.headers["x-faltantes"] == "0"
    assert 'filename="cfdi_taller_inicio_hoy.zip"' in r.headers["content-disposition"]


def _mes_pago(a) -> str:
    fila = next(c for c in a.get(f"{BASE}/taller/cfdi").json()["comprobantes"]
                if c["uuid"] == U_PAGO)
    return fila["fecha"][:7]


def test_zip_respeta_filtros(cargada):
    r = cargada.get(f"{BASE}/taller/exportar/zip",
                    params={"desde": "2026-02-01", "hasta": "2026-02-28", "direccion": "recibido"})
    z = _zip(r)
    assert sorted(n for n in z.namelist() if n.endswith(".xml")) == sorted([
        f"Recibidos/2026-02/{U_GASTO}.xml", f"Recibidos/2026-02/{U_FORMULA}.xml"])
    assert "cfdi_taller_2026-02-01_2026-02-28_recibido.zip" in r.headers["content-disposition"]


def test_xml_perdido_no_cancela_y_queda_en_faltantes(cargada, almacen_dir):
    perdido = next(p for p in almacen_dir.rglob("*.xml") if U_FEB.lower() in p.name.lower())
    perdido.unlink()
    r = cargada.get(f"{BASE}/taller/exportar/zip")
    z = _zip(r)
    assert f"Emitidos/2026-02/{U_FEB}.xml" not in z.namelist()
    assert U_FEB in z.read("FALTANTES.txt").decode()
    assert r.headers["x-faltantes"] == "1" and r.headers["x-comprobantes"] == "5"


# ── Excel ──


def test_excel_hojas_columnas_y_totales_sin_cancelados(cargada):
    r = cargada.get(f"{BASE}/taller/exportar/xlsx")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    wb = _libro(r.content)
    assert wb.sheetnames == ["Resumen", "Emitidos", "Recibidos"]

    em = wb["Emitidos"]
    encabezado = [c.value for c in em[1]]
    assert encabezado == [t for t, _, _ in exportacion.COLUMNAS]
    assert set(_uuids(em)) == {U_ENE, U_FEB, U_CANCELADA, U_PAGO}
    i_total = encabezado.index("Total")
    pies = {f[0]: f for f in em.iter_rows(min_row=2, values_only=True)
            if str(f[0]).startswith("Total ")}
    # Un renglón por tipo, en pesos y sin cancelados: 1160 (enero) + 2320 (febrero).
    ingreso = pies["Total Ingreso en MXN, sin cancelados (2)"]
    assert ingreso[i_total] == pytest.approx(3480.00)
    assert ingreso[encabezado.index("Total MXN")] == pytest.approx(3480.00)
    assert "Total Pago en MXN, sin cancelados (1)" in pies
    fila_ene = next(f for f in em.iter_rows(min_row=2, values_only=True) if f[0] == U_ENE)
    assert isinstance(fila_ene[i_total], (int, float)) and fila_ene[i_total] == 1160.0
    assert fila_ene[encabezado.index("Estatus SAT")] in ("desconocido", "vigente")

    rec = wb["Recibidos"]
    i69 = encabezado.index("Art. 69-B contraparte")
    gasto = next(f for f in rec.iter_rows(min_row=2, values_only=True) if f[0] == U_GASTO)
    assert gasto[i69] == "69B · definitivo"

    res = wb["Resumen"]
    filas = [f for f in res.iter_rows(min_row=5, values_only=True) if f[0]]
    feb_emitidos = next(f for f in filas if f[:3] == ("2026-02", "Emitidos", "Ingreso"))
    assert feb_emitidos[3:5] == (1, 1)  # 1 vigente, 1 cancelado
    assert feb_emitidos[5] == pytest.approx(2320.00)


def test_moneda_extranjera_se_convierte_y_sin_tipo_de_cambio_no_suma(api, cargada):
    dolares = uuid_n(7)
    sin_tc = uuid_n(8)
    xml_usd = cfdi(dolares, fecha="2026-03-02T09:00:00").replace(
        b'Moneda="MXN"', b'Moneda="USD" TipoCambio="20.000000"')
    xml_sin = cfdi(sin_tc, fecha="2026-03-03T09:00:00").replace(b'Moneda="MXN"', b'Moneda="USD"')
    assert b'Moneda="USD"' in xml_usd, "el sintético cambió de forma"
    r = cargada.post(f"{BASE}/taller/cfdi", files=[
        ("archivos", ("usd.xml", xml_usd, "text/xml")),
        ("archivos", ("sin.xml", xml_sin, "text/xml"))])
    assert r.json()["importados"] == 2, r.text
    wb = _libro(cargada.get(f"{BASE}/taller/exportar/xlsx",
                            params={"desde": "2026-03-01", "hasta": "2026-03-31",
                                    "tipo": "I"}).content)
    em = wb["Emitidos"]
    enc = [c.value for c in em[1]]
    filas = {f[0]: f for f in em.iter_rows(min_row=2, values_only=True)}
    assert filas[dolares][enc.index("Total MXN")] == pytest.approx(23200.00)
    assert filas[sin_tc][enc.index("Total MXN")] == "sin tipo de cambio"
    pie = filas["Total Ingreso en MXN, sin cancelados (1)"]
    assert pie[enc.index("Total MXN")] == pytest.approx(23200.00)
    assert pie[enc.index("Subtotal")] == pytest.approx(20000.00)
    assert any(str(k).startswith("1 CFDI en moneda extranjera") for k in filas)


def test_excel_no_deja_formulas_de_datos_externos(cargada):
    wb = _libro(cargada.get(f"{BASE}/taller/exportar/xlsx").content)
    rec = wb["Recibidos"]
    i = [c.value for c in rec[1]].index("Nombre emisor")
    celda = next(f[i] for f in rec.iter_rows(min_row=2) if f[0].value == U_FORMULA)
    assert celda.data_type == "s" and celda.value.startswith("=HYPERLINK")
    assert celda.quotePrefix


# ── alcance, topes y bitácora ──


def test_otro_despacho_es_404_y_sin_token_401(cargada, api):
    b = api("uid-b")
    assert b.get(f"{BASE}/taller/exportar/zip").status_code == 404
    assert b.get(f"{BASE}/taller/exportar/xlsx").status_code == 404
    # El cliente `otro` de B tiene el mismo RFC pero su bóveda está vacía.
    assert b.get(f"{BASE}/otro/exportar/zip").status_code == 404
    assert cargada.get(f"{BASE}/taller/exportar/zip",
                       headers={"Authorization": ""}).status_code == 401


def test_sin_comprobantes_404_y_tope_422(cargada, monkeypatch):
    r = cargada.get(f"{BASE}/taller/exportar/zip", params={"desde": "2025-01-01",
                                                          "hasta": "2025-01-31"})
    assert r.status_code == 404
    monkeypatch.setattr(exportacion, "MAX_ZIP", 2)
    monkeypatch.setattr(exportacion, "MAX_EXCEL", 2)
    for formato in ("zip", "xlsx"):
        r = cargada.get(f"{BASE}/taller/exportar/{formato}")
        assert r.status_code == 422
        assert "Parte el rango" in r.text
    assert cargada.get(f"{BASE}/taller/exportar/zip",
                       params={"hasta": "2026-01-31"}).status_code == 200
    assert cargada.get(f"{BASE}/taller/exportar/zip",
                       params={"desde": "2026-03-01", "hasta": "2026-01-01"}).status_code == 422


def test_cada_exportacion_deja_renglon_en_la_bitacora(cargada, sesionador):
    cargada.get(f"{BASE}/taller/exportar/zip", params={"direccion": "emitido"})
    cargada.get(f"{BASE}/taller/exportar/xlsx")
    db = sesionador()
    eventos = {e.accion: e for e in db.scalars(
        select(EventoAuditoria).where(EventoAuditoria.accion.like("boveda.exportar_%")))}
    db.close()
    assert set(eventos) == {"boveda.exportar_zip", "boveda.exportar_xlsx"}
    z = eventos["boveda.exportar_zip"]
    assert z.uid == "uid-a" and z.cliente_clave == "taller"
    assert z.detalle["direccion"] == "emitido" and z.detalle["comprobantes"] == 4
    assert eventos["boveda.exportar_xlsx"].detalle["comprobantes"] == 6
