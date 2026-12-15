"""Tasas de excepción del tarifario publicado (config.LOAN_TARIFF_RATE_EXCEPTIONS).

Las 7 celdas a 6 meses desde 20.000.000 Gs publican una cuota menor que la del
capital a la tasa del plazo; la dirección aprobó guardarlas con una tasa menor.
Lo que se fija: el servidor la asigna él mismo (nunca la recibe), solo en la
celda exacta, al crear y al editar la propuesta; la cuota publicada se
reproduce; y cada aplicación deja un AuditLog TARIFARIO_EXCEPCION -- el único
registro, porque en pantalla no se avisa.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

import loan_service_pb2
from cas_server import config
from cas_server.db.base import SessionLocal
from cas_server.db.models import AuditLog, Client, Loan
from cas_server.services.amortization import calcular_cronograma
from cas_server.services.loan_service import LoanServicer, _tasa_vigente
from tests.server.helpers import FakeContext

_PRIMER_VENCIMIENTO = (date.today() + timedelta(days=30)).isoformat()


@pytest.fixture
def servicer():
    return LoanServicer()


def _cliente() -> uuid.UUID:
    with SessionLocal() as session:
        cliente = Client(
            first_name="Tarifa",
            last_name="Excepcion",
            national_id="9100001",
            email="tarifa@example.com",
            phone_number="0981111111",
            date_of_birth=date(1985, 1, 1),
            address="Calle 1",
            # Alcanza para la cuota de 50.000.000 a 6 meses bajo BR-LOAN-002.
            declared_monthly_income=Decimal("30000000"),
            source_of_funds="Comercio",
            is_active=True,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(cliente)
        session.commit()
        return cliente.id


def _crear(servicer, client_id, capital: str, plazo: int, cargo: str = ""):
    return servicer.CreateLoan(
        loan_service_pb2.CreateLoanRequest(
            client_id=str(client_id),
            principal_amount=capital,
            interest_rate="",
            term_months=plazo,
            charge_admin_fee=cargo,
        ),
        FakeContext(),
    )


def _prestamo(loan_id: str) -> Loan:
    with SessionLocal() as session:
        return session.get(Loan, uuid.UUID(loan_id))


def _auditorias_excepcion(loan_id: str) -> list[str]:
    with SessionLocal() as session:
        return [
            fila.action
            for fila in session.query(AuditLog).all()
            if fila.action.startswith(f"TARIFARIO_EXCEPCION loan_id={loan_id}")
        ]


# (capital, cuota publicada, gasto administrativo que deriva el formulario)
_CELDAS = [
    ("20000000", Decimal("3968389"), "280"),
    ("35000000", Decimal("6801028"), "1216"),
    ("50000000", Decimal("9666072"), "1234"),
]


@pytest.mark.parametrize("capital,cuota,cargo", _CELDAS)
def test_alta_en_celda_de_excepcion_guarda_la_tasa_y_audita(
    servicer, capital, cuota, cargo
):
    creado = _crear(servicer, _cliente(), capital, 6, cargo)
    prestamo = _prestamo(creado.loan_id)

    esperada = config.LOAN_TARIFF_RATE_EXCEPTIONS[(int(capital), 6)]
    assert prestamo.interest_rate == esperada
    assert esperada < _tasa_vigente(6)

    real = calcular_cronograma(
        Decimal(capital) + Decimal(cargo), prestamo.interest_rate, 6
    )[0].monto_cuota
    assert real <= cuota and cuota - real < Decimal("1")

    auditorias = _auditorias_excepcion(creado.loan_id)
    assert len(auditorias) == 1
    assert "origen=alta" in auditorias[0]
    assert f"tasa_aplicada={esperada}" in auditorias[0]
    assert f"tasa_base={_tasa_vigente(6)}" in auditorias[0]


@pytest.mark.parametrize(
    "capital,plazo", [("15000000", 6), ("20000001", 6), ("20000000", 12)]
)
def test_fuera_de_las_celdas_la_tasa_es_la_normal_y_no_se_audita(
    servicer, capital, plazo
):
    creado = _crear(servicer, _cliente(), capital, plazo)
    assert _prestamo(creado.loan_id).interest_rate == _tasa_vigente(plazo)
    assert _auditorias_excepcion(creado.loan_id) == []


def test_editar_la_propuesta_entra_y_sale_de_la_excepcion(servicer):
    creado = _crear(servicer, _cliente(), "20000000", 12)

    def _editar(plazo: int) -> None:
        servicer.UpdateLoanProposal(
            loan_service_pb2.UpdateLoanProposalRequest(
                loan_id=creado.loan_id,
                principal_amount="20000000",
                term_months=plazo,
                first_due_date=_PRIMER_VENCIMIENTO,
                charge_admin_fee="280",
            ),
            FakeContext(),
        )

    _editar(6)
    assert _prestamo(creado.loan_id).interest_rate == Decimal("0.3810")
    auditorias = _auditorias_excepcion(creado.loan_id)
    assert len(auditorias) == 1 and "origen=edicion" in auditorias[0]

    _editar(12)
    assert _prestamo(creado.loan_id).interest_rate == _tasa_vigente(12)
    assert len(_auditorias_excepcion(creado.loan_id)) == 1
