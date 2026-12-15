"""Tarifario publicado de cuotas (`cas_client/tarifario.py`).

Lo que se fija acá:

1. Cada una de las 92 celdas, aplicada como "Cuota deseada", produce en el
   cronograma **del servidor** exactamente la cuota publicada (a menos de un
   guaraní), con un gasto administrativo dentro del tope del servidor
   (BR-LOAN-006). Se compara contra `calcular_cronograma`/`_tope_cargos`, no
   contra números a mano.
2. La tasa es la de BR-LOAN-007 para el plazo, salvo en las 7 celdas de
   excepción aprobadas por la dirección (6 meses desde 20.000.000 Gs), donde
   es la de `LOAN_TARIFF_RATE_EXCEPTIONS` -- y el espejo del cliente coincide
   con el servidor (`_tasa_para`).
3. El formulario aplica también esas celdas sin ningún aviso en pantalla.
"""

import os
from decimal import Decimal

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from cas_client.loan_math import (  # noqa: E402
    CuotaInalcanzable,
    cargo_para_cuota_objetivo,
    tasa_vigente,
)
from cas_client.session import Session  # noqa: E402
from cas_client.tarifario import (  # noqa: E402
    PLAZOS_TARIFARIO,
    TASAS_EXCEPCION,
    cuota_tarifario,
    montos_tarifario,
    tasa_excepcion_tarifario,
)
from cas_server import config as config_servidor  # noqa: E402
from cas_server.services.amortization import calcular_cronograma  # noqa: E402
from cas_server.services.loan_service import (  # noqa: E402
    _tasa_para as _tasa_para_servidor,
    _tasa_vigente as _tasa_vigente_servidor,
    _tope_cargos as _tope_cargos_servidor,
)

# 6 meses desde 20.000.000: la cuota publicada es menor que capital/6 más el
# interés del plazo; la dirección aprobó una tasa de excepción para ellas.
_EXCEPCIONES = {
    (monto, 6)
    for monto in (
        20_000_000,
        25_000_000,
        30_000_000,
        35_000_000,
        40_000_000,
        45_000_000,
        50_000_000,
    )
}

_CELDAS = [(m, p) for m in montos_tarifario() for p in PLAZOS_TARIFARIO]


def test_la_tabla_tiene_23_montos_por_4_plazos():
    assert len(montos_tarifario()) == 23
    assert PLAZOS_TARIFARIO == (6, 10, 12, 15)


def test_consulta_puntual_y_fuera_de_tabla():
    assert cuota_tarifario("7000000", 12) == Decimal("828321")
    assert cuota_tarifario(500_000, 6) == Decimal("121063")
    assert cuota_tarifario(Decimal("50000000"), 15) == Decimal("4624001")
    # Sin interpolación: otro monto u otro plazo no está en la tabla.
    assert cuota_tarifario("7000001", 12) is None
    assert cuota_tarifario("7500000", 12) is None
    assert cuota_tarifario("7000000", 18) is None
    assert cuota_tarifario("7000000.50", 12) is None
    assert cuota_tarifario("", 12) is None
    assert cuota_tarifario("abc", 12) is None


@pytest.mark.parametrize("monto,plazo", _CELDAS)
def test_cada_celda_reproduce_la_cuota_en_el_cronograma_del_servidor(monto, plazo):
    capital = Decimal(monto)
    cuota = cuota_tarifario(monto, plazo)
    tasa_base = tasa_vigente(plazo)
    assert tasa_base == _tasa_vigente_servidor(plazo)

    if (monto, plazo) in _EXCEPCIONES:
        # Sin la excepción la celda es inalcanzable (por eso existe)...
        with pytest.raises(CuotaInalcanzable):
            cargo_para_cuota_objetivo(capital, tasa_base, plazo, cuota)
        # ...y la tasa de excepción es menor que la base, nunca mayor.
        tasa = tasa_excepcion_tarifario(monto, plazo)
        assert tasa is not None and tasa < tasa_base
    else:
        assert tasa_excepcion_tarifario(monto, plazo) is None
        tasa = tasa_base
    # El cliente y el servidor guardan la misma tasa para esta celda.
    assert tasa == _tasa_para_servidor(capital, plazo)

    cargo = cargo_para_cuota_objetivo(capital, tasa, plazo, cuota)
    assert Decimal("0") <= cargo <= _tope_cargos_servidor(capital, plazo)
    real = calcular_cronograma(capital + cargo, tasa, plazo)[0].monto_cuota
    assert real <= cuota and cuota - real < Decimal("1"), (monto, plazo, real)


# -- El formulario de propuesta, con widgets reales -------------------------


class _StubClient:
    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def vista(app):
    from cas_client.views.loans_view import LoansView

    session = Session()
    session.access_token = "token"
    session.role = "MANAGER"
    return LoansView(
        client=_StubClient(), client_service=_StubClient(), session=session
    )


def _cargar(vista, capital: str, plazo: str) -> None:
    vista._new_principal.set_amount(capital)
    vista._new_term.setText(plazo)
    vista._new_term.editingFinished.emit()


def test_formulario_aplica_la_cuota_del_tarifario(vista):
    _cargar(vista, "7000000", "12")
    assert vista._new_target_installment.raw_value() == "828321"
    cargo = Decimal(vista._new_charge_admin_fee.raw_value())
    real = calcular_cronograma(Decimal("7000000") + cargo, tasa_vigente(12), 12)
    assert real[0].monto_cuota == Decimal("828321.00")
    assert "tarifario" in vista._new_target_feedback.text()


def test_salir_de_la_tabla_retira_la_cuota_y_vuelve_la_sugerencia(vista):
    _cargar(vista, "7000000", "12")
    _cargar(vista, "7000000", "18")
    assert vista._new_target_installment.raw_value() == ""
    # Vuelve la sugerencia habitual: el tope de cargos para 18 meses.
    assert vista._new_charge_admin_fee.raw_value() == str(
        _tope_cargos_servidor(Decimal("7000000"), 18).quantize(Decimal("1"))
    )


def test_cambiar_de_celda_actualiza_la_cuota(vista):
    _cargar(vista, "7000000", "12")
    _cargar(vista, "7000000", "15")
    assert vista._new_target_installment.raw_value() == "703809"


def test_no_pisa_una_cuota_tipeada_por_el_operador(vista):
    vista._new_target_installment.set_amount("900000")
    _cargar(vista, "7000000", "12")
    assert vista._new_target_installment.raw_value() == "900000"


def test_espejo_de_excepciones_coincide_con_el_servidor():
    assert TASAS_EXCEPCION == config_servidor.LOAN_TARIFF_RATE_EXCEPTIONS
    assert set(TASAS_EXCEPCION) == _EXCEPCIONES


def test_tasa_base_intacta_fuera_de_las_celdas_de_excepcion():
    # Mismo plazo, montos fuera de la tabla o de las celdas: tasa normal.
    assert _tasa_para_servidor(Decimal("20000001"), 6) == _tasa_vigente_servidor(6)
    assert _tasa_para_servidor(Decimal("15000000"), 6) == _tasa_vigente_servidor(6)
    assert _tasa_para_servidor(Decimal("20000000"), 12) == _tasa_vigente_servidor(12)


@pytest.mark.parametrize("monto", sorted(m for m, _p in _EXCEPCIONES))
def test_celda_de_excepcion_se_aplica_sin_aviso(vista, monto):
    _cargar(vista, str(monto), "6")
    cuota = cuota_tarifario(monto, 6)
    assert vista._new_target_installment.raw_value() == str(cuota)
    cargo = Decimal(vista._new_charge_admin_fee.raw_value())
    tasa = tasa_excepcion_tarifario(monto, 6)
    real = calcular_cronograma(Decimal(monto) + cargo, tasa, 6)[0].monto_cuota
    assert real <= cuota and cuota - real < Decimal("1")
    # Ningún aviso de excepción en pantalla: el mensaje es el mismo que el de
    # cualquier celda del tarifario.
    texto = vista._new_target_feedback.text().lower()
    assert texto.startswith("cuota del tarifario")
    assert "excepci" not in texto and "no se aplica" not in texto
    assert "excepci" not in vista._new_rate_line.text().lower()
