from decimal import ROUND_HALF_UP, Decimal

import grpc
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QTextDocument
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from cas_client import (
    documents,
    documents_docx,
    payment_deletion,
    payoff,
    printing,
    theme,
)
from cas_client.formatting import (
    DISPLAY_DATE_PLACEHOLDER,
    es_fecha_valida,
    fecha,
    fecha_a_iso,
    fecha_hora,
    gs,
    rate_percent,
    rate_percent_mensual,
)
from cas_client.grpc_client import ApiError, ClientServiceClient, LoanServiceClient
from cas_client.loan_math import (
    CuotaInalcanzable,
    cargo_para_cuota_objetivo,
    cronograma_estimado,
    cuota_estimada,
    tasa_vigente,
    tope_cargos,
)
from cas_client.page_layout import aplicar_hoja
from cas_client.tarifario import cuota_tarifario, tasa_excepcion_tarifario
from cas_client.rbac_ui import (
    FIXED_INTEREST_RATE,
    MAX_CHARGES_RATIO,
    RATE_MIN_TERM_MONTHS,
    can_delete_loan,
    can_delete_payment,
    can_revert_default,
    can_edit_installment_amount,
    can_originate_credit,
    role_at_least,
    tier_label,
)
from cas_client.session import Session
from cas_client.widgets.async_worker import AsyncWorker
from cas_client.widgets.base_view import BaseView
from cas_client.widgets.card import (
    card,
    labeled_combo,
    labeled_field,
    section_label,
    stat_tile,
)
from cas_client.widgets.currency_input import CurrencyInput
from cas_client.widgets.form_input import FormInput
from cas_client.widgets.responsive_grid import ResponsiveGrid
from cas_client.widgets.scroll_area import wrap_scrollable
from cas_client.widgets.table import set_empty_message, size_columns, style_table
from cas_client.widgets.toast import Toast

(
    _PAGE_SEARCH,
    _PAGE_CREATE,
    _PAGE_DETAIL,
    _PAGE_SCHEDULE,
    _PAGE_EDIT_PROPOSAL,
    _PAGE_ACTIVE_LOANS,
) = range(6)

# BR-CAJA-004. El valor viaja tal cual al servidor (payment_method), que solo
# acepta estos dos; "TRANSFERENCIA" va primero para que sea el preseleccionado
# -- sigue siendo el medio habitual, el efectivo es la excepción de ventanilla.
_PAYMENT_METHODS = (
    ("Transferencia / descuento", "TRANSFERENCIA"),
    ("Efectivo (caja)", "EFECTIVO"),
)
# El mismo par, invertido, para leer el medio que devuelve el servidor en el
# historial de cobros (BR-LOAN-016) sin repetir las etiquetas.
_PAYMENT_METHOD_LABELS = {valor: etiqueta for etiqueta, valor in _PAYMENT_METHODS}

_LOANS_TABLE_HEADERS = (
    "Estado",
    "Cuotas",
    "Capital (Gs)",
    "Tasa de interés",
    "Plazo (meses)",
    "Saldo restante (Gs)",
)

_ACTIVE_LOANS_TABLE_HEADERS = (
    "Cliente",
    "Cuotas",
    "Capital (Gs)",
    "Tasa de interés",
    "Plazo (meses)",
    "Saldo restante (Gs)",
)

_SCHEDULE_TABLE_HEADERS = (
    "Cuota",
    "Vencimiento",
    "Monto cuota (Gs)",
    "Capital (Gs)",
    "Interés (Gs)",
    "Saldo restante (Gs)",
    "",
)
_SCHEDULE_COL_ADJUST = len(_SCHEDULE_TABLE_HEADERS) - 1

# Vista previa de cronograma en el formulario de propuesta (antes de guardar,
# por lo tanto sin fecha de vencimiento -- no hay loan_id con el que pedirle
# el cronograma real al servidor -- ni columna de ajuste -- BR-LOAN-008 solo
# existe sobre un préstamo ACTIVE).
_PREVIEW_TABLE_HEADERS = (
    "Cuota",
    "Capital (Gs)",
    "Interés (Gs)",
    "Cuota total (Gs)",
    "Saldo restante (Gs)",
)

# Historial de cobros del préstamo (BR-LOAN-016). "Registrado por" estira:
# es la columna de ancho más variable (nombre y apellido del operador).
_PAYMENT_HEADERS = (
    "Fecha y hora",
    "Monto (Gs)",
    # BR-LOAN-017: separada del monto a propósito -- el monto es lo que fue al
    # cronograma y la mora el recargo, y el historial es justo donde se
    # discute la diferencia.
    "Mora (Gs)",
    "Medio",
    "Cuota(s)",
    "Registrado por",
)

_ESTADOS_LABEL = {
    "PENDING": "Pendiente",
    "APPROVED": "Aprobado",
    "ACTIVE": "Activo",
    # LoanStatusEnum.PAID se muestra como "Cancelado" (antes "Pagado") por
    # pedido de la entidad: es el término con que la agencia nombra un
    # préstamo saldado. Sólo cambia la etiqueta, igual que EXPIRED abajo.
    "PAID": "Cancelado",
    "DEFAULTED": "Incumplido",
    # LoanStatusEnum.EXPIRED se muestra como "Rechazado" por decisión de
    # producto (antes "Caducado") -- el estado del servidor no cambió, solo la
    # etiqueta que ve el usuario. Ver documents.py, que tiene su propia copia
    # de este mapa para los documentos generados.
    "EXPIRED": "Rechazado",
}

# (background, foreground) per status -- single source of truth now lives in
# theme.LOAN_STATUS_COLORS so dashboard_view.py's stat tiles can reuse the same
# mapping without importing from this view module.
_STATUS_STYLE = theme.LOAN_STATUS_COLORS

_DOCUMENT_LABELS = {
    # A diferencia de los otros cinco, no es un documento legal ni se
    # entrega al cliente: es de uso interno, para imprimir y analizar antes
    # de decidir la aprobación (o no) del préstamo -- por eso va primero y
    # se habilita sin importar el estado del préstamo (ver _on_detail_loaded).
    "ficha_cliente": "Ficha de cliente (análisis para aprobación)",
    "liquidacion": "Liquidación de préstamo",
    "pagare": "Pagaré",
    "contrato": "Contrato",
    "cronograma": "Cronograma de pago (para el cliente)",
    # BR-LOAN-011. A diferencia de los otros cuatro, este no se puede armar en
    # cualquier momento a partir del préstamo: describe UN pago puntual, así
    # que solo se habilita después de registrar uno (ver _last_payment).
    "comprobante": "Comprobante del último pago registrado",
}


_PAYMENT_STATUS_LABEL = {
    "AL_DIA": "Al día",
    "CUOTA_VENCIDA": "Cuota vencida",
}

# BR-LOAN-006: los 4 cargos, en el orden en que se cargan y se muestran. La
# tupla es (atributo del formulario, etiqueta, nombre del campo en la RPC) y es
# la ÚNICA lista: el formulario de propuesta, el resumen del detalle y el
# armado de la llamada la recorren, así que agregar o renombrar un cargo se
# hace en un solo lugar en vez de en cinco bloques copiados.
_CHARGE_FIELDS = (
    ("_charge_interest_tax", "Impuesto s/ intereses", "charge_interest_tax"),
    ("_charge_admin_fee", "Gastos administrativos por desembolso", "charge_admin_fee"),
    (
        "_charge_cancellation_insurance",
        "Seguro de cancelación de deuda",
        "charge_cancellation_insurance",
    ),
    (
        "_charge_contracted_insurance",
        "Seguros contratados",
        "charge_contracted_insurance",
    ),
)

# Filas del resumen del préstamo, en el orden en que se leen: primero cómo se
# arma el costo (capital -> cargos -> total del crédito -> interés -> total a
# pagar), después qué recibe y qué paga el cliente. Cada entrada es
# (atributo del campo de la respuesta, etiqueta, destacada). Las destacadas son
# las tres cifras que el operador le dice al cliente en voz alta.
_SUMMARY_ROWS = (
    ("principal_amount", "Capital solicitado", False),
    ("total_charges", "Total de cargos", False),
    ("total_credit_with_charges", "Total del crédito", True),
    ("total_interest", "Total de interés", False),
    ("total_to_pay", "Total a pagar", True),
    ("installment_amount", "Cuota mensual", True),
    ("amount_to_disburse", "A desembolsar al cliente", False),
    ("total_paid", "Total pagado", False),
    ("remaining_balance", "Saldo restante", False),
    ("accrued_late_fee", "Mora devengada", False),
)

# BR-LOAN-017: la mora se pinta en rojo cuando hay algo devengado y apagada
# cuando no, en vez de ocultarse -- una celda que aparece y desaparece mueve
# la grilla entera y deja al operador sin saber si el préstamo no tiene mora o
# si la pantalla no la muestra. Va al lado del saldo y NO sumada a él: el
# saldo es la deuda, la mora el recargo por haberse atrasado (misma distinción
# que el dashboard hace entre saldo pendiente y monto vencido).
_SUMMARY_ROWS_MORA = "accrued_late_fee"

# Texto que explica, una sola vez, cómo se compone el costo del préstamo. Lo
# usan el alta y la edición de la propuesta: es lo que hace entendible que el
# cliente reciba una cifra y amortice otra. Deliberadamente sin el detalle de
# porcentajes (BR-LOAN-006, en specs/loans/README) -- eso queda fuera de la
# pantalla, esto solo explica qué significa el número.
_CHARGES_HINT = (
    "Los cargos se financian junto con el capital: se suman para formar el "
    "Total del crédito, que es el monto que amortizan las cuotas y sobre el "
    "que se calcula el interés. El cliente igual recibe en mano solo el "
    "capital solicitado. Dejar un cargo vacío es no aplicarlo."
)


def _es_monto_positivo(texto: str) -> bool:
    """True si el string decimal que manda el servidor es mayor a cero.

    Los montos viajan como string por el contrato (`"0.00"`, `""` cuando no
    aplica), así que compararlos con `"0.00"` a mano falla con `"0"` o `"0.0"`.
    """
    if not texto:
        return False
    try:
        return Decimal(texto) > 0
    except (ArithmeticError, ValueError):
        return False


def _tasa_de_plazo(plazo_meses: int, capital: str | None = None) -> Decimal:
    """BR-LOAN-007: la tasa que el servidor va a guardar para ese plazo.

    Con `capital`, si la celda (capital, plazo) tiene tasa de excepción del
    tarifario (`cas_client/tarifario.py`) devuelve esa, igual que el servidor
    (`loan_service._tasa_para`). Sin aviso en pantalla, por decisión de la
    entidad: el registro de la excepción es interno.

    Atajo sobre `loan_math.tasa_vigente` con las constantes de esta pantalla,
    para que los tres cálculos de la propuesta (cuota deseada, cuota
    resultante y cronograma estimado) no puedan quedarse con la tasa base
    mientras el servidor usa otra.
    """
    if capital:
        excepcion = tasa_excepcion_tarifario(capital, plazo_meses)
        if excepcion is not None:
            return excepcion
    return tasa_vigente(plazo_meses, Decimal(FIXED_INTEREST_RATE), RATE_MIN_TERM_MONTHS)


def _apply_action_gate(
    button,
    *,
    statuses: tuple[str, ...],
    tier: str,
    loan_status: str,
    role: str,
    role_ok: bool,
) -> str:
    """Habilita un botón de acción y, cuando queda deshabilitado, le pone en el
    tooltip *por qué*.

    Un botón gris sin explicación se lee como "la opción no está" -- el
    operador no tiene forma de distinguir "este préstamo todavía no llegó a
    ese estado" de "tu usuario no tiene el nivel" de "el sistema está fallando",
    y las tres se resuelven de manera muy distinta (aprobar primero, pedírselo
    a un superior, o avisar que algo anda mal).

    El nivel se nombra con tier_label() y no con el rol del backend, para que
    el mensaje use las mismas palabras que la pantalla de Usuarios y el
    encabezado ("Agente de Créditos", no "MANAGER").

    Devuelve el texto del tooltip ("" si la acción está disponible), para que
    el llamador pueda reusarlo si además quiere mostrarlo en otro lado.
    """
    status_ok = loan_status in statuses
    button.setEnabled(status_ok and role_ok)
    if status_ok and role_ok:
        button.setToolTip("")
        return ""
    motivos = []
    if not status_ok:
        etiquetas = ", ".join(_ESTADOS_LABEL.get(e, e) for e in statuses)
        motivos.append(
            f"este préstamo está {_ESTADOS_LABEL.get(loan_status, loan_status)} "
            f"y la acción solo aplica a: {etiquetas}"
        )
    if not role_ok:
        motivos.append(
            f"requiere nivel {tier_label(tier)} o superior "
            f"(su nivel es {tier_label(role)})"
        )
    tooltip = "No disponible: " + "; ".join(motivos) + "."
    button.setToolTip(tooltip)
    return tooltip


def _charges_breakdown_text(loan) -> str:
    """Desglose de los cargos que se capitalizaron, o una frase que diga que no
    hay ninguno.

    Sin esto, "Total de cargos" es una cifra que aparece sumada al capital sin
    que se pueda ver de dónde salió -- justo lo que el cliente pregunta cuando
    ve que amortiza más de lo que recibió.
    """
    partes = [
        f"{label}: {gs(getattr(loan, field_name))}"
        for _attribute, label, field_name in _CHARGE_FIELDS
        if getattr(loan, field_name)
    ]
    if not partes:
        return "Sin cargos aplicados: el total del crédito es el capital solicitado."
    return "Cargos aplicados — " + "  ·  ".join(partes)


def _cuotas_texto_y_color(loan) -> tuple[str, str]:
    """Texto/color de la columna "Cuotas" -- BR-LOAN-009's payment_status
    solo viene poblado para préstamos ACTIVE (el resto de los estados ya se
    explican solos vía la columna "Estado", así que muestran "-" acá en vez
    de repetir la misma info dos veces)."""
    if loan.payment_status == "CUOTA_VENCIDA":
        return f"Cuota vencida ({loan.overdue_installments_count})", theme.ERROR
    if loan.payment_status == "AL_DIA":
        return "Al día", theme.SUCCESS
    return "-", theme.TEXT_MUTED


def _apply_status_badge(label: QLabel, status: str) -> None:
    label.setText(_ESTADOS_LABEL.get(status, status))
    bg, fg = _STATUS_STYLE.get(status, (theme.TEXT_MUTED, "white"))
    label.setStyleSheet(
        f"background-color: {bg}; color: {fg}; border-radius: 10px; "
        "padding: 3px 10px; font-size: 12px; font-weight: 600;"
    )


def _friendly_message(exc: Exception) -> str:
    if isinstance(exc, ApiError):
        if exc.code == grpc.StatusCode.NOT_FOUND:
            return "No se encontró el préstamo o el cliente."
        if exc.code == grpc.StatusCode.INVALID_ARGUMENT:
            return f"Datos inválidos: {exc.message}"
        if exc.code == grpc.StatusCode.FAILED_PRECONDITION:
            return exc.message
        if exc.code == grpc.StatusCode.PERMISSION_DENIED:
            return "No tiene permisos para realizar esta acción."
        if exc.code == grpc.StatusCode.UNAVAILABLE:
            return "No se pudo conectar con el servidor."
        return "Ocurrió un error inesperado. Intente nuevamente."
    return f"No se pudo conectar con el servidor: {exc}"


# Promovido a documents.py una vez que dashboard_view.py (reporte de cierre de
# período) pasó a ser un segundo call site del mismo manejo de error de E/S.
_friendly_file_error = documents.friendly_file_error


class LoansView(BaseView):
    """Ciclo de vida de préstamos -- sistema alemán (cuota fija), specs/loans/README."""

    view_client_requested = Signal(str)  # client_id

    def __init__(
        self,
        client: LoanServiceClient,
        client_service: ClientServiceClient,
        session: Session,
        parent: QWidget | None = None,
    ):
        # Sin título propio: lo muestra la barra superior (HeaderBar.set_section)
        # junto con la línea de ayuda de la sección.
        super().__init__(parent=parent)
        self._client = client
        self._client_service = client_service
        self._session = session
        self._worker: AsyncWorker | None = None
        self._current_client_id: str | None = None
        self._current_client_name: str | None = None
        self._selected_loan_id: str | None = None
        self._detail_loan = None
        self._pending_document: tuple[str, str] | None = None
        # BR-LOAN-011: RecordPaymentResponse del último pago registrado en
        # esta sesión, junto al préstamo al que corresponde. El servidor no
        # expone un historial de pagos, así que el comprobante solo puede
        # emitirse para el pago recién hecho -- se descarta al cambiar de
        # préstamo para no emitir un comprobante contra el préstamo equivocado.
        self._last_payment = None
        self._last_payment_loan_id: str | None = None
        self._pending_schedule_after_create = False
        # BR-LOAN-016: historial de cobros del préstamo abierto. Vive aparte
        # de _last_payment porque no es "lo que registré yo recién" sino "lo
        # que registró cualquiera": es lo que hace visible un cobro para el
        # resto del personal.
        self._payments_worker: AsyncWorker | None = None
        self._payment_entries: list = []
        self._payments_total_installments = 0

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setFixedHeight(4)
        self._progress.hide()
        self.content_layout.addWidget(self._progress)

        self._stack = QStackedWidget()
        self.content_layout.addWidget(self._stack)

        self._stack.addWidget(self._build_search_page())
        self._stack.addWidget(wrap_scrollable(self._build_create_page()))
        self._stack.addWidget(wrap_scrollable(self._build_detail_page()))
        self._stack.addWidget(self._build_schedule_page())
        self._stack.addWidget(wrap_scrollable(self._build_edit_proposal_page()))
        self._stack.addWidget(self._build_active_loans_page())

        self._toast = Toast(self)

    def apply_role(self, role: str) -> None:
        """BR-CAJA-005: el Cajero consulta préstamos y cuotas y registra
        cobros, pero no origina crédito -- CreateLoan/UpdateLoanProposal son
        CREDIT_ANALYST_AND_ABOVE en rbac.py. Los botones por estado
        (Aprobar/Desembolsar/Marcar incumplido) ya se resuelven por rol en
        _load_detail(); acá solo va lo que vive fuera del detalle.

        MainWindow llama a esto en cada cambio de operador (login, logout y
        expiración de sesión), así que es también el punto donde se borra lo
        que quedó de la sesión anterior."""
        self.clear_session_state()
        self._new_button.setVisible(can_originate_credit(role))

    def clear_session_state(self) -> None:
        """Borra lo que pertenece a la sesión del operador anterior.

        La vista se construye una sola vez y sobrevive al logout: sin esto, el
        siguiente operador entraba a una pantalla que seguía mostrando el
        préstamo y el cliente del anterior, y con el Comprobante de Pago
        habilitado sobre un cobro que no registró él (BR-LOAN-011: el
        comprobante sólo existe para el pago de la sesión en curso)."""
        self._last_payment = None
        self._last_payment_loan_id = None
        self._selected_loan_id = None
        self._detail_loan = None
        self._current_client_id = None
        self._current_client_name = None
        self._payment_entries = []
        self._payments_total_installments = 0
        self._payments_table.setRowCount(0)
        self._client_search_input.clear()
        self._client_results_table.setRowCount(0)
        self._stack.setCurrentIndex(_PAGE_SEARCH)

    def load_client(self, client_id: str, display_name: str) -> None:
        """Entry point used by MainWindow when navigating here from ClientsView."""
        self._stack.setCurrentIndex(_PAGE_SEARCH)
        self._show_loans_for(client_id, display_name)

    # ---- Página de búsqueda ---------------------------------------------

    def _build_search_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self._search_title = QLabel("")
        self._search_title.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        layout.addWidget(self._search_title)

        # Dos filas de 2 controles y no una sola de 4: un QHBoxLayout fijo con
        # 4 controles deja que el campo de búsqueda absorba toda la
        # compresión (es el único con stretch), y wrap_scrollable() tiene el
        # scroll horizontal desactivado a propósito. Con las fuentes de esta
        # máquina todavía entraba, pero HEADING_FONT_FAMILY/BODY_FONT_FAMILY
        # no se empaquetan con la app (ver theme.py): en un equipo sin
        # Comfortaa/Inter las métricas del fallback son más anchas y el
        # campo se angosta hasta quedar inservible.
        #
        # Tampoco es un ResponsiveGrid único de 4 celdas como en la página de
        # detalle: ahí son todos botones y reparten el ancho por igual, pero
        # acá eso le pondría un techo de ~1/4 del ancho al campo de búsqueda,
        # que hoy se estira a todo lo que sobra.
        search_row = QHBoxLayout()
        self._client_search_input = FormInput("Buscar cliente por nombre o documento")
        self._client_search_input.returnPressed.connect(self._on_client_search_submit)
        search_row.addWidget(self._client_search_input, stretch=1)

        client_search_button = QPushButton("Buscar cliente")
        client_search_button.setStyleSheet(theme.secondary_button_style())
        client_search_button.clicked.connect(self._on_client_search_submit)
        search_row.addWidget(client_search_button)
        layout.addLayout(search_row)

        # Misma idea que delete_row en la página de detalle: alineados a la
        # derecha y a su tamaño natural, sin estirarse.
        toolbar_row = QHBoxLayout()
        toolbar_row.addStretch()

        active_loans_button = QPushButton("Ver préstamos activos")
        active_loans_button.setStyleSheet(theme.secondary_button_style())
        active_loans_button.clicked.connect(self._show_active_loans_page)
        toolbar_row.addWidget(active_loans_button)

        # BR-CAJA-005: originar un crédito pasó a CREDIT_ANALYST_AND_ABOVE.
        # La visibilidad real la fija apply_role(), que MainWindow llama al
        # iniciar sesión -- acá la vista todavía no conoce el rol.
        self._new_button = QPushButton("Nuevo préstamo")
        self._new_button.setStyleSheet(theme.accent_button_style())
        self._new_button.clicked.connect(self._show_create_page)
        toolbar_row.addWidget(self._new_button)
        layout.addLayout(toolbar_row)

        # ---- Sub-estado 1: elegir cliente -----------------------------
        self._client_search_section = QWidget()
        search_section_layout = QVBoxLayout(self._client_search_section)
        search_section_layout.setContentsMargins(0, 0, 0, 0)
        search_section_layout.setSpacing(8)

        # Con "Estado": la búsqueda devuelve también clientes dados de baja
        # (BR-CLI-004), y sin la columna un operador elegía uno inactivo y se
        # encontraba con que el servidor le rechazaba el préstamo sin que la
        # pantalla hubiera dicho nunca por qué.
        self._client_results_table = QTableWidget(0, 3)
        self._client_results_table.setHorizontalHeaderLabels(
            ("Nombre", "Documento", "Estado")
        )
        size_columns(self._client_results_table, stretch_column=0)
        self._client_results_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._client_results_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._client_results_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._client_results_table.cellDoubleClicked.connect(
            self._on_client_row_activated
        )
        self._client_results_table.itemSelectionChanged.connect(
            self._update_picker_buttons
        )
        style_table(self._client_results_table)
        set_empty_message(
            self._client_results_table,
            "Busque un cliente por nombre o documento para ver sus préstamos.",
        )
        search_section_layout.addWidget(self._client_results_table, stretch=1)

        picker_toolbar = QHBoxLayout()
        self._show_loans_button = QPushButton("Ver préstamos")
        self._show_loans_button.setStyleSheet(theme.secondary_button_style())
        self._show_loans_button.setEnabled(False)
        self._show_loans_button.clicked.connect(self._show_loans_for_selected)
        picker_toolbar.addWidget(self._show_loans_button)

        self._view_client_button = QPushButton("Ver ficha del cliente")
        self._view_client_button.setStyleSheet(theme.secondary_button_style())
        self._view_client_button.setEnabled(False)
        self._view_client_button.clicked.connect(self._view_client_for_selected)
        picker_toolbar.addWidget(self._view_client_button)
        picker_toolbar.addStretch()
        search_section_layout.addLayout(picker_toolbar)

        layout.addWidget(self._client_search_section, stretch=1)

        # ---- Sub-estado 2: préstamos del cliente elegido --------------
        self._loans_section = QWidget()
        loans_section_layout = QVBoxLayout(self._loans_section)
        loans_section_layout.setContentsMargins(0, 0, 0, 0)
        loans_section_layout.setSpacing(8)

        back_to_search_button = QPushButton("← Nueva búsqueda")
        back_to_search_button.setFlat(True)
        back_to_search_button.setStyleSheet(theme.flat_button_style())
        back_to_search_button.clicked.connect(self._show_client_search)
        loans_section_layout.addWidget(back_to_search_button)

        self._loans_table = QTableWidget(0, len(_LOANS_TABLE_HEADERS))
        self._loans_table.setHorizontalHeaderLabels(_LOANS_TABLE_HEADERS)
        # La columna "Cuotas" ("Cuota vencida (N)") ya no necesita un ancho
        # fijo de 150px: size_columns la mide contra su propio contenido.
        size_columns(self._loans_table, stretch_column=0)
        self._loans_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._loans_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._loans_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._loans_table.cellDoubleClicked.connect(self._on_row_activated)
        style_table(self._loans_table)
        set_empty_message(self._loans_table, "Este cliente todavía no tiene préstamos.")
        loans_section_layout.addWidget(self._loans_table, stretch=1)

        layout.addWidget(self._loans_section, stretch=1)
        self._loans_section.hide()

        return page

    # ---- Página de préstamos activos (todos los clientes) -----------------

    def _build_active_loans_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        back_button = QPushButton("← Volver")
        back_button.setFlat(True)
        back_button.setStyleSheet(theme.flat_button_style())
        back_button.clicked.connect(lambda: self._stack.setCurrentIndex(_PAGE_SEARCH))
        layout.addWidget(back_button)

        title = QLabel("Préstamos activos")
        title.setStyleSheet(
            f"font-size: 16px; font-weight: 600; font-family: {theme.HEADING_FONT_FAMILY};"
        )
        layout.addWidget(title)

        self._active_loans_table = QTableWidget(0, len(_ACTIVE_LOANS_TABLE_HEADERS))
        self._active_loans_table.setHorizontalHeaderLabels(_ACTIVE_LOANS_TABLE_HEADERS)
        size_columns(self._active_loans_table, stretch_column=0)
        self._active_loans_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._active_loans_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._active_loans_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._active_loans_table.cellDoubleClicked.connect(
            self._on_active_loan_row_activated
        )
        style_table(self._active_loans_table)
        set_empty_message(
            self._active_loans_table, "No hay préstamos activos en este momento."
        )
        layout.addWidget(self._active_loans_table, stretch=1)

        return page

    def _show_active_loans_page(self) -> None:
        self._stack.setCurrentIndex(_PAGE_ACTIVE_LOANS)
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.list_active_loans,
            self._session.access_token,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(self._on_active_loans_success)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_active_loans_success(self, response) -> None:
        self._active_loans_table.setRowCount(0)
        for loan in response.loans:
            row = self._active_loans_table.rowCount()
            self._active_loans_table.insertRow(row)
            cuotas_texto, cuotas_color = _cuotas_texto_y_color(loan)
            values = (
                loan.client_name,
                cuotas_texto,
                gs(loan.principal_amount),
                rate_percent(loan.interest_rate),
                str(loan.term_months),
                gs(loan.remaining_balance),
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, (loan.id, loan.client_id))
                if col == 1:
                    item.setForeground(QColor(cuotas_color))
                    if cuotas_texto != "-":
                        bold_font = item.font()
                        bold_font.setBold(True)
                        item.setFont(bold_font)
                self._active_loans_table.setItem(row, col, item)

    def _on_active_loan_row_activated(self, row: int, _column: int) -> None:
        item = self._active_loans_table.item(row, 0)
        if item is None:
            return
        loan_id, client_id = item.data(Qt.ItemDataRole.UserRole)
        self._current_client_id = client_id
        self._stack.setCurrentIndex(_PAGE_DETAIL)
        self._load_detail(loan_id)

    def _show_client_search(self) -> None:
        self._search_title.setText("")
        self._loans_section.hide()
        self._client_search_section.show()

    def _update_picker_buttons(self) -> None:
        has_selection = bool(self._client_results_table.selectedItems())
        self._show_loans_button.setEnabled(has_selection)
        self._view_client_button.setEnabled(has_selection)
        # "Nuevo préstamo" ya no depende de haber pasado por "Ver préstamos"
        # primero: alcanza con elegir un cliente en los resultados de la
        # búsqueda. Antes había que esperar el viaje al servidor de
        # list_client_loans (que a quien solo quiere cargar un préstamo
        # nuevo no le sirve de nada) solo para que _current_client_id
        # quedara asignado.
        client_id = self._selected_client_id()
        if client_id:
            self._current_client_id = client_id
            self._current_client_name = self._client_results_table.item(
                self._client_results_table.currentRow(), 0
            ).text()

    def _selected_client_id(self) -> str | None:
        row = self._client_results_table.currentRow()
        if row < 0:
            return None
        item = self._client_results_table.item(row, 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _on_client_search_submit(self) -> None:
        term = self._client_search_input.text().strip()
        if not term:
            self._toast.show_message("Ingrese un nombre o documento para buscar.")
            return
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client_service.search_clients,
            self._session.access_token,
            search_term=term,
            page_size=20,
            page_token=0,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(self._on_client_search_success)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_client_search_success(self, response) -> None:
        self._client_results_table.setRowCount(0)
        # Una búsqueda nueva invalida la selección anterior -- sin este
        # reseteo, "Nuevo préstamo" podía quedar habilitado apuntando
        # todavía al cliente de una búsqueda previa hasta que se
        # seleccionara uno nuevo.
        self._current_client_id = None
        self._current_client_name = None
        for client in response.clients:
            row = self._client_results_table.rowCount()
            self._client_results_table.insertRow(row)
            full_name = f"{client.first_name} {client.last_name}"
            estado = "Activo" if client.is_active else "Inactivo"
            for col, value in enumerate((full_name, client.national_id, estado)):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, client.id)
                self._client_results_table.setItem(row, col, item)
        self._update_picker_buttons()

    def _on_client_row_activated(self, row: int, _column: int) -> None:
        self._client_results_table.selectRow(row)
        self._show_loans_for_selected()

    def _show_loans_for_selected(self) -> None:
        client_id = self._selected_client_id()
        if not client_id:
            return
        display_name = self._client_results_table.item(
            self._client_results_table.currentRow(), 0
        ).text()
        self._show_loans_for(client_id, display_name)

    def _view_client_for_selected(self) -> None:
        client_id = self._selected_client_id()
        if client_id:
            self.view_client_requested.emit(client_id)

    def _show_loans_for(self, client_id: str, display_name: str) -> None:
        self._current_client_name = display_name
        self._search_title.setText(f"Préstamos de {display_name}")
        self._client_search_section.hide()
        self._loans_section.show()
        self._run_list(client_id)

    def _run_list(self, client_id: str) -> None:
        self._current_client_id = client_id
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.list_client_loans,
            self._session.access_token,
            client_id,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(self._on_list_success)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_list_success(self, response) -> None:
        self._loans_table.setRowCount(0)
        for loan in response.loans:
            row = self._loans_table.rowCount()
            self._loans_table.insertRow(row)
            cuotas_texto, cuotas_color = _cuotas_texto_y_color(loan)
            values = (
                _ESTADOS_LABEL.get(loan.status, loan.status),
                cuotas_texto,
                gs(loan.principal_amount),
                rate_percent(loan.interest_rate),
                str(loan.term_months),
                gs(loan.remaining_balance),
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, loan.id)
                if col == 0:
                    bg, _fg = _STATUS_STYLE.get(
                        loan.status, (theme.TEXT_MUTED, "white")
                    )
                    item.setForeground(QColor(bg))
                    bold_font = item.font()
                    bold_font.setBold(True)
                    item.setFont(bold_font)
                elif col == 1:
                    item.setForeground(QColor(cuotas_color))
                    if cuotas_texto != "-":
                        bold_font = item.font()
                        bold_font.setBold(True)
                        item.setFont(bold_font)
                self._loans_table.setItem(row, col, item)

    def _on_row_activated(self, row: int, _column: int) -> None:
        item = self._loans_table.item(row, 0)
        if item is None:
            return
        self._load_detail(item.data(Qt.ItemDataRole.UserRole))

    # ---- Página de alta ---------------------------------------------------

    # ---- Formulario de propuesta (alta y edición comparten forma) ---------

    def _build_proposal_form(self, prefix: str, submit_text: str, on_submit) -> QWidget:
        """Arma el formulario de propuesta completo: términos + cargos +
        garantía + un único botón de guardado.

        El alta y la edición usan exactamente el mismo formulario porque
        describen la misma cosa. Antes la edición eran tres tarjetas con tres
        botones independientes ("Guardar propuesta" / "Guardar garantía" /
        "Guardar cargos"), y desde que los cargos se capitalizan (BR-LOAN-006)
        eso pasó a ser directamente engañoso: guardar los términos sin los
        cargos mostraba una cuota que dejaba de ser la real en cuanto se
        guardaba la segunda tarjeta. Un solo guardado envía la propuesta
        entera y el servidor valida el tope del 40% sobre el conjunto.

        `prefix` nombra los widgets ("_new" / "_edit") para que las dos
        páginas coexistan sin pisarse los campos.
        """
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # -- Términos --
        terms_frame, terms = card()
        terms.addWidget(section_label("Datos del préstamo"))

        grid = ResponsiveGrid(min_cell_width=220)
        principal_field, principal_input = labeled_field(
            "Capital solicitado (Gs)", "Ej. 10.000.000", input_cls=CurrencyInput
        )
        term_field, term_input = labeled_field("Plazo en meses", "Ej. 6, 12, 18")
        due_field, due_input = labeled_field(
            "Primer vencimiento", DISPLAY_DATE_PLACEHOLDER
        )
        grid.add_widget(principal_field)
        grid.add_widget(term_field)
        grid.add_widget(due_field)
        terms.addWidget(grid)
        setattr(self, f"{prefix}_principal", principal_input)
        setattr(self, f"{prefix}_term", term_input)
        setattr(self, f"{prefix}_first_due_date", due_input)

        # BR-LOAN-007: la tasa dejó de ser un campo. Se muestra como dato para
        # que siga estando a la vista de quien arma la propuesta, pero no hay
        # nada que tipear ni un rol que la desbloquee. Revisado 2026-08-28: ya
        # no se llama "45%" a esto -- por ley el interés no puede superar el
        # 20%, así que el resto hasta el 60% pactado (revisado 2026-09-08,
        # antes 45%) se cobra como cargo administrativo financiado (ver la
        # tarjeta de cargos, abajo), no como interés. El detalle de
        # porcentajes no se explica en pantalla (queda en
        # specs/loans/README) -- solo se avisa dónde está.
        # Revisado 2026-09-22: la tasa depende del plazo (BR-LOAN-007), así
        # que esta línea dejó de ser un texto fijo y se reescribe cada vez que
        # cambia el plazo. Si dijera siempre "20% anual", un préstamo a 6
        # meses mostraría en pantalla una tasa distinta de la que el servidor
        # guarda y de la que el Pagaré declara.
        rate_line = QLabel()
        rate_line.setWordWrap(True)
        rate_line.setStyleSheet(
            f"color: {theme.PRIMARY}; font-size: 12px; font-weight: 600;"
        )
        terms.addWidget(rate_line)
        setattr(self, f"{prefix}_rate_line", rate_line)
        self._refresh_rate_line(prefix)

        hint = QLabel(
            "Cada mes se amortiza la misma porción de capital y se cobra un "
            "interés fijo sobre el monto original, por lo que todas las "
            "cuotas son iguales. Esa cuota no puede exceder el 40% del "
            "ingreso declarado del cliente."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        terms.addWidget(hint)
        layout.addWidget(terms_frame)

        # -- Cargos capitalizados (BR-LOAN-006) --
        charges_frame, charges = card()
        charges.addWidget(section_label("Cargos y seguros financiados"))
        charges_grid = ResponsiveGrid(min_cell_width=220)
        for attribute, label, _field_name in _CHARGE_FIELDS:
            field, widget = labeled_field(
                f"{label} (Gs)", "Ej. 500.000", input_cls=CurrencyInput
            )
            charges_grid.add_widget(field)
            setattr(self, f"{prefix}{attribute}", widget)
        charges.addWidget(charges_grid)

        # -- Cuota objetivo: se escribe la cuota, se calcula el cargo --
        # El operador razona en cuotas redondas ("que pague 250.000"), no en
        # cargos. Este campo invierte la cuenta: calcula el gasto
        # administrativo que hace que la cuota dé ese monto, y lo escribe en
        # el campo de arriba, que sigue siendo editable a mano.
        target_grid = ResponsiveGrid(min_cell_width=220)
        target_field, target_input = labeled_field(
            "Cuota deseada (Gs) — opcional", "Ej. 250.000", input_cls=CurrencyInput
        )
        target_grid.add_widget(target_field)
        setattr(self, f"{prefix}_target_installment", target_input)
        charges.addWidget(target_grid)

        target_feedback = QLabel("")
        target_feedback.setWordWrap(True)
        target_feedback.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        charges.addWidget(target_feedback)
        setattr(self, f"{prefix}_target_feedback", target_feedback)
        target_input.editingFinished.connect(
            lambda: self._apply_target_installment(prefix)
        )

        # BR-LOAN-006: sugiere el tope de "Gastos administrativos por
        # desembolso" (40% anual del capital, prorrateado por el plazo) en
        # cuanto el operador completa capital y plazo, para que no tenga que
        # calcularlo a mano. Solo sugiere -- no pisa un valor ya cargado, y el
        # servidor vuelve a validar el tope real al guardar.
        # Tarifario publicado: si capital y plazo coinciden con una celda de
        # la tabla, su cuota pasa a ser la "Cuota deseada". Va conectado
        # *antes* que la sugerencia del tope, porque una vez que la tabla fija
        # el gasto administrativo la sugerencia ya no debe tocarlo.
        principal_input.editingFinished.connect(lambda: self._apply_tariff(prefix))
        term_input.editingFinished.connect(lambda: self._apply_tariff(prefix))
        principal_input.editingFinished.connect(lambda: self._suggest_admin_fee(prefix))
        term_input.editingFinished.connect(lambda: self._suggest_admin_fee(prefix))
        term_input.editingFinished.connect(lambda: self._refresh_rate_line(prefix))
        # Si cambian capital o plazo despues de fijar una cuota objetivo, el
        # cargo calculado deja de producir esa cuota: se recalcula solo, si no
        # el formulario mostraria una cuota que ya no es la que va a salir.
        principal_input.editingFinished.connect(
            lambda: self._apply_target_installment(prefix, solo_si_ya_hay=True)
        )
        term_input.editingFinished.connect(
            lambda: self._apply_target_installment(prefix, solo_si_ya_hay=True)
        )
        charges_hint = QLabel(_CHARGES_HINT)
        charges_hint.setWordWrap(True)
        charges_hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        charges.addWidget(charges_hint)

        # Vista previa del cronograma completo con los valores actuales del
        # formulario, sin guardar nada: para ajustar la cuota (a mano o vía
        # "Cuota deseada") hace falta ver más que el primer monto que ya
        # muestra target_feedback -- en particular cómo evoluciona el saldo y
        # si la última cuota queda razonable. No llama al servidor porque el
        # préstamo todavía no existe.
        preview_row = QHBoxLayout()
        preview_row.addStretch()
        preview_button = QPushButton("Ver cronograma estimado")
        preview_button.setCursor(Qt.CursorShape.PointingHandCursor)
        preview_button.setStyleSheet(theme.secondary_button_style())
        preview_button.clicked.connect(lambda: self._on_preview_schedule(prefix))
        preview_row.addWidget(preview_button)
        charges.addLayout(preview_row)

        layout.addWidget(charges_frame)

        # -- Garantía (BR-LOAN-005) --
        guarantee_frame, guarantee = card()
        guarantee.addWidget(section_label("Garantía"))
        guarantee_grid = ResponsiveGrid(min_cell_width=220)
        type_field, type_input = labeled_field("Tipo de garantía", "Ej. SOLA FIRMA")
        amount_field, amount_input = labeled_field(
            "Monto aplicado (Gs)", "Ej. 6.434.769", input_cls=CurrencyInput
        )
        guarantee_grid.add_widget(type_field)
        guarantee_grid.add_widget(amount_field)
        guarantee.addWidget(guarantee_grid)
        setattr(self, f"{prefix}_guarantee_type", type_input)
        setattr(self, f"{prefix}_guarantee_amount", amount_input)
        guarantee_hint = QLabel(
            "Ambos campos se completan juntos, o se dejan ambos vacíos (sin "
            "garantía). La garantía no altera la cuota."
        )
        guarantee_hint.setWordWrap(True)
        guarantee_hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        guarantee.addWidget(guarantee_hint)
        layout.addWidget(guarantee_frame)

        submit_button = QPushButton(submit_text)
        submit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        submit_button.setStyleSheet(theme.accent_button_style(padding="10px"))
        submit_button.clicked.connect(on_submit)
        submit_row = QHBoxLayout()
        submit_row.addStretch()
        submit_row.addWidget(submit_button)
        layout.addLayout(submit_row)

        return container

    def _plazo_del_formulario(self, prefix: str) -> int | None:
        """El plazo tipeado, o None si todavía no es un entero positivo.

        Tres handlers distintos necesitaban exactamente esta lectura y cada
        uno la hacía por su cuenta; ahora también la necesita la línea de
        tasa, que depende del plazo desde 2026-09-22.
        """
        term_text = getattr(self, f"{prefix}_term").text().strip()
        if not term_text:
            return None
        try:
            term_months = int(term_text)
        except ValueError:
            return None
        return term_months if term_months > 0 else None

    def _refresh_rate_line(self, prefix: str) -> None:
        """BR-LOAN-007: reescribe la línea de tasa para el plazo tipeado.

        Sin plazo cargado muestra la tasa base (la de 12 meses o más), que es
        el caso habitual. Con un plazo corto muestra la tasa que realmente se
        va a guardar, porque es la que el Pagaré va a declarar.
        """
        rate_line = getattr(self, f"{prefix}_rate_line", None)
        if rate_line is None:
            return
        term_months = self._plazo_del_formulario(prefix)
        tasa = tasa_vigente(
            term_months if term_months is not None else RATE_MIN_TERM_MONTHS,
            Decimal(FIXED_INTEREST_RATE),
            RATE_MIN_TERM_MONTHS,
        )
        porcentaje = f"{tasa * 100:f}".rstrip("0").rstrip(".")
        if term_months is not None and term_months < RATE_MIN_TERM_MONTHS:
            encabezado = (
                f"Interés a {term_months} meses: {porcentaje}% anual "
                f"({rate_percent_mensual(str(tasa))} mensual sobre el monto "
                f"original). Un plazo menor a {RATE_MIN_TERM_MONTHS} meses se "
                f"cobra como uno de {RATE_MIN_TERM_MONTHS}, así que el interés "
                "total es el mismo."
            )
        else:
            encabezado = (
                f"Interés legal: {porcentaje}% anual "
                f"({rate_percent_mensual(str(tasa))} mensual sobre el monto "
                "original) — es fijo para todos los usuarios."
            )
        rate_line.setText(f"{encabezado} Costos Administrativos generados más abajo.")

    def _suggest_admin_fee(self, prefix: str) -> None:
        """BR-LOAN-006: sugiere "Gastos administrativos por desembolso" con
        el tope de cargos (40% anual del capital, con piso de un año de
        prorrateo), para que el operador no tenga que calcularlo a mano.

        No pisa un monto ya cargado -- ni el que el operador haya tipeado, ni
        el que trae una propuesta existente al abrir la edición (que se
        precarga con `set_amount`, el cual no dispara `editingFinished`) --
        y sigue siendo editable: esto es solo una comodidad de carga, el
        servidor es quien hace valer el tope real.
        """
        admin_fee_input = getattr(self, f"{prefix}_charge_admin_fee")
        if admin_fee_input.raw_value():
            return
        principal = getattr(self, f"{prefix}_principal").raw_value()
        term_months = self._plazo_del_formulario(prefix)
        if not principal or term_months is None:
            return
        # Vía loan_math y no con la fórmula escrita acá: era la tercera copia
        # de la misma cuenta (servidor, loan_math, esta vista) y la que se
        # olvidó al agregar el piso de plazo habría sugerido la mitad del
        # tope real en un préstamo corto.
        sugerido = tope_cargos(
            Decimal(principal), MAX_CHARGES_RATIO, term_months, RATE_MIN_TERM_MONTHS
        ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        admin_fee_input.set_amount(str(sugerido))

    def _apply_tariff(self, prefix: str) -> None:
        """Aplica la cuota del tarifario publicado (`cas_client/tarifario.py`)
        cuando capital y plazo coinciden con una celda de la tabla.

        La cuota de la tabla se escribe en "Cuota deseada" y se aplica por el
        mismo camino que una cuota tipeada a mano: **la tasa y el tope de
        cargos no cambian**, la diferencia entra como gasto administrativo.

        Nunca pisa una cuota deseada que escribió el operador: solo escribe
        sobre el campo vacío o sobre la cuota que el propio tarifario puso
        antes (`_tariff_target`). Si capital o plazo salen de la tabla, retira
        lo que el tarifario había puesto (cuota y, si nadie lo editó, el
        gasto administrativo derivado) para que la sugerencia normal vuelva a
        actuar en vez de quedar una cuota de tabla para otro monto.
        """
        target_input = getattr(self, f"{prefix}_target_installment")
        feedback = getattr(self, f"{prefix}_target_feedback")
        admin_fee_input = getattr(self, f"{prefix}_charge_admin_fee")
        puesta_antes = getattr(self, f"{prefix}_tariff_target", None)
        cargo_antes = getattr(self, f"{prefix}_tariff_fee", None)
        actual = target_input.raw_value()
        es_del_tarifario = puesta_antes is not None and actual == puesta_antes

        if actual and not es_del_tarifario:
            return  # cuota tipeada por el operador: manda la suya

        principal = getattr(self, f"{prefix}_principal").raw_value()
        term_months = self._plazo_del_formulario(prefix)
        cuota = (
            cuota_tarifario(principal, term_months)
            if principal and term_months is not None
            else None
        )

        if cuota is None:
            if es_del_tarifario:
                target_input.clear()
                feedback.setText("")
                if (
                    cargo_antes is not None
                    and admin_fee_input.raw_value() == cargo_antes
                ):
                    admin_fee_input.clear()
            setattr(self, f"{prefix}_tariff_target", None)
            setattr(self, f"{prefix}_tariff_fee", None)
            return

        target_input.set_amount(str(cuota))
        setattr(self, f"{prefix}_tariff_target", target_input.raw_value())
        self._apply_target_installment(prefix)
        if target_input.raw_value() and feedback.text().startswith(
            "Cuota del tarifario"
        ):
            setattr(self, f"{prefix}_tariff_fee", admin_fee_input.raw_value())
        else:
            # Celda que la tasa legal no permite (la cuota publicada es menor
            # que la del capital sin cargos): se retira la cuota de tabla y
            # queda el cálculo normal, avisando por qué.
            motivo = feedback.text()
            target_input.clear()
            if cargo_antes is not None and admin_fee_input.raw_value() == cargo_antes:
                admin_fee_input.clear()
            setattr(self, f"{prefix}_tariff_target", None)
            setattr(self, f"{prefix}_tariff_fee", None)
            feedback.setStyleSheet(f"color: {theme.ERROR}; font-size: 12px;")
            feedback.setText(
                f"La cuota del tarifario ({gs(str(cuota))}) no se aplica con "
                f"la tasa vigente: {motivo}"
            )

    def _apply_target_installment(
        self, prefix: str, solo_si_ya_hay: bool = False
    ) -> None:
        """Calcula el gasto administrativo que hace que la cuota dé el monto
        que el operador escribió en "Cuota deseada".

        Es la inversa de la cuenta que hace el cronograma, y existe porque el
        operador negocia en cuotas redondas, no en cargos: sin esto tendría que
        tantear el monto del cargo hasta que la cuota diera lo que quiere.

        **El excedente entra como cargo financiado, no como interés.** La tasa
        es fija por ley en el 20% (BR-LOAN-007) y este campo no la toca; lo que
        sube la cuota es un gasto administrativo acotado por el tope del 40%
        (BR-LOAN-006). Si la cuota pedida exigiera pasarse de ese tope, se
        avisa y **no** se escribe nada: recortar en silencio dejaría al
        operador creyendo que cargó una cuota que el servidor no va a producir.

        `solo_si_ya_hay` es para los reenganches desde capital/plazo: si esos
        cambian después de fijar una cuota objetivo, el cargo ya calculado deja
        de producirla, así que se recalcula -- pero sin molestar cuando el
        operador nunca usó este campo.
        """
        target_input = getattr(self, f"{prefix}_target_installment")
        feedback = getattr(self, f"{prefix}_target_feedback")
        objetivo_texto = target_input.raw_value()
        if not objetivo_texto:
            if not solo_si_ya_hay:
                feedback.setText("")
            return
        if solo_si_ya_hay and not objetivo_texto:
            return

        principal = getattr(self, f"{prefix}_principal").raw_value()
        term_text = getattr(self, f"{prefix}_term").text().strip()
        if not (principal and term_text):
            feedback.setText("Complete primero el capital y el plazo.")
            return
        try:
            term_months = int(term_text)
        except ValueError:
            feedback.setText("El plazo debe ser un número entero de meses.")
            return

        # El tope es sobre la suma de los cuatro cargos, así que el
        # administrativo solo puede ocupar lo que los otros tres dejan libre.
        otros = Decimal("0")
        for attribute, _label, _field in _CHARGE_FIELDS:
            if attribute == "_charge_admin_fee":
                continue
            valor = getattr(self, f"{prefix}{attribute}").raw_value()
            if valor:
                otros += Decimal(valor)

        try:
            cargo = cargo_para_cuota_objetivo(
                Decimal(principal),
                _tasa_de_plazo(term_months, principal),
                term_months,
                Decimal(objetivo_texto),
                otros_cargos=otros,
                ratio_maximo=MAX_CHARGES_RATIO,
            )
        except CuotaInalcanzable as exc:
            feedback.setText(str(exc))
            feedback.setStyleSheet(f"color: {theme.ERROR}; font-size: 12px;")
            return

        getattr(self, f"{prefix}_charge_admin_fee").set_amount(str(cargo))
        resultante = cuota_estimada(
            Decimal(principal),
            _tasa_de_plazo(term_months, principal),
            term_months,
            otros + cargo,
        )
        feedback.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        origen = (
            "Cuota del tarifario: "
            if objetivo_texto == getattr(self, f"{prefix}_tariff_target", None)
            else ""
        )
        feedback.setText(
            f"{origen}Gastos administrativos fijados en {gs(str(cargo))} para que "
            f"las {term_months} cuotas queden en {gs(str(resultante))}."
        )

    def _on_preview_schedule(self, prefix: str) -> None:
        """Muestra el cronograma completo que resultaría de guardar la
        propuesta *tal como está el formulario ahora mismo*, sin guardar nada.

        Existe para que ajustar la cuota (a mano, o vía "Cuota deseada") no
        obligue a guardar la propuesta, entrar al detalle del préstamo y
        abrir su cronograma para ver si el resultado es razonable -- todo eso
        vivía necesariamente *después* de guardar porque
        `GetAmortizationSchedule` necesita un `loan_id` que a esta altura
        todavía no existe. `loan_math.cronograma_estimado` recalcula la
        misma fórmula en el cliente para poder mostrarlo antes.
        """
        principal = getattr(self, f"{prefix}_principal").raw_value()
        term_text = getattr(self, f"{prefix}_term").text().strip()
        if not (principal and term_text):
            self._toast.show_message(
                "Complete el capital y el plazo para ver el cronograma."
            )
            return
        try:
            term_months = int(term_text)
        except ValueError:
            self._toast.show_message("El plazo debe ser un número entero de meses.")
            return

        total_cargos = Decimal("0")
        for attribute, _label, _field in _CHARGE_FIELDS:
            valor = getattr(self, f"{prefix}{attribute}").raw_value()
            if valor:
                total_cargos += Decimal(valor)

        try:
            cuotas = cronograma_estimado(
                Decimal(principal),
                _tasa_de_plazo(term_months, principal),
                term_months,
                total_cargos,
            )
        except CuotaInalcanzable as exc:
            self._toast.show_message(str(exc))
            return

        self._show_schedule_preview_dialog(cuotas)

    def _show_schedule_preview_dialog(self, cuotas) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Cronograma estimado")
        dialog.resize(560, 420)
        layout = QVBoxLayout(dialog)

        note = QLabel(
            "Vista previa calculada con los datos actuales del formulario -- "
            "todavía no se guardó nada. El servidor recalcula el cronograma "
            "real (y vuelve a validar el tope de cargos) al guardar la "
            "propuesta."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        layout.addWidget(note)

        table = QTableWidget(0, len(_PREVIEW_TABLE_HEADERS))
        table.setHorizontalHeaderLabels(_PREVIEW_TABLE_HEADERS)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        for cuota in cuotas:
            row = table.rowCount()
            table.insertRow(row)
            values = (
                str(cuota.numero),
                gs(str(cuota.capital)),
                gs(str(cuota.interes)),
                gs(str(cuota.cuota)),
                gs(str(cuota.saldo)),
            )
            for col, value in enumerate(values):
                table.setItem(row, col, QTableWidgetItem(value))
        size_columns(table, stretch_column=0)
        style_table(table)
        layout.addWidget(table, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        dialog.exec()

    def _proposal_fields(self, prefix: str) -> dict | None:
        """Lee un formulario de propuesta y devuelve los argumentos de la RPC,
        o None (mostrando el aviso correspondiente) si falta algo.

        Compartido por el alta y la edición: los dos mandan la propuesta
        entera, así que validarla dos veces por separado solo daba lugar a que
        una de las dos copias se quedara atrás.
        """
        principal = getattr(self, f"{prefix}_principal").raw_value()
        term = getattr(self, f"{prefix}_term").text().strip()
        due_input = getattr(self, f"{prefix}_first_due_date")
        first_due_date = due_input.text().strip()
        if not (principal and term):
            self._toast.show_message("Complete el capital y el plazo.")
            return None
        try:
            term_months = int(term)
        except ValueError:
            self._toast.show_message("El plazo debe ser un número entero de meses.")
            return None
        if first_due_date and not es_fecha_valida(first_due_date):
            due_input.set_error(True)
            self._toast.show_message(
                "Revise el primer vencimiento: use el formato "
                f"{DISPLAY_DATE_PLACEHOLDER}."
            )
            return None
        due_input.set_error(False)

        guarantee_type = getattr(self, f"{prefix}_guarantee_type").text().strip()
        guarantee_amount = getattr(self, f"{prefix}_guarantee_amount").raw_value()
        if bool(guarantee_type) != bool(guarantee_amount):
            self._toast.show_message(
                "Complete el tipo y el monto de la garantía juntos, o deje "
                "ambos vacíos."
            )
            return None

        campos = {
            "principal_amount": principal,
            "term_months": term_months,
            "first_due_date": fecha_a_iso(first_due_date) if first_due_date else "",
            "guarantee_type": guarantee_type,
            "guarantee_amount": guarantee_amount,
        }
        for attribute, _label, field_name in _CHARGE_FIELDS:
            campos[field_name] = getattr(self, f"{prefix}{attribute}").raw_value()
        return campos

    def _clear_proposal_form(self, prefix: str) -> None:
        for suffix in (
            "_principal",
            "_term",
            "_first_due_date",
            "_guarantee_type",
            "_guarantee_amount",
        ):
            getattr(self, f"{prefix}{suffix}").clear()
        for attribute, _label, _field_name in _CHARGE_FIELDS:
            getattr(self, f"{prefix}{attribute}").clear()

    # ---- Página de alta ---------------------------------------------------

    def _build_create_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        back_button = QPushButton("← Volver")
        back_button.setFlat(True)
        back_button.setStyleSheet(theme.flat_button_style())
        back_button.clicked.connect(lambda: self._stack.setCurrentIndex(_PAGE_SEARCH))
        layout.addWidget(back_button)

        # Referencia visible del cliente al que quedará asociado este préstamo
        # -- antes el formulario no mostraba nada y el vínculo con el cliente
        # (self._current_client_id, obligatorio en CreateLoan) era invisible
        # para quien lo estaba completando.
        self._create_client_label = QLabel("")
        self._create_client_label.setStyleSheet(
            f"font-size: 14px; font-weight: 600; color: {theme.PRIMARY};"
        )
        layout.addWidget(self._create_client_label)

        layout.addWidget(
            self._build_proposal_form(
                "_new", "Solicitar préstamo", self._on_create_submit
            )
        )
        layout.addStretch()
        return page

    def _show_create_page(self) -> None:
        if not self._current_client_id:
            self._toast.show_message(
                "Seleccione primero un cliente para poder crear un préstamo."
            )
            return
        self._create_client_label.setText(
            f"Cliente: {self._current_client_name or self._current_client_id}"
        )
        self._clear_proposal_form("_new")
        self._stack.setCurrentIndex(_PAGE_CREATE)

    def _on_create_submit(self) -> None:
        campos = self._proposal_fields("_new")
        if campos is None:
            return

        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.create_loan,
            self._session.access_token,
            error_translator=_friendly_message,
            client_id=self._current_client_id,
            **campos,
        )
        self._worker.succeeded.connect(self._on_create_success)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_create_success(self, response) -> None:
        self._toast.show_message(
            "Préstamo solicitado (estado Pendiente). Mostrando el cronograma "
            "de cuotas."
        )
        self._run_list(self._current_client_id)
        self._pending_schedule_after_create = True
        self._load_detail(response.loan_id)

    # ---- Página de edición de propuesta (BR-LOAN-004) ----------------------

    def _build_edit_proposal_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        back_button = QPushButton("← Volver")
        back_button.setFlat(True)
        back_button.setStyleSheet(theme.flat_button_style())
        back_button.clicked.connect(lambda: self._stack.setCurrentIndex(_PAGE_DETAIL))
        layout.addWidget(back_button)

        layout.addWidget(
            self._build_proposal_form(
                "_edit", "Guardar propuesta", self._on_edit_proposal_submit
            )
        )

        note = QLabel(
            "Solo se puede editar mientras el préstamo esté Pendiente. Guardar "
            "reemplaza la propuesta completa: términos, cargos y garantía."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        layout.addWidget(note)
        layout.addStretch()
        return page

    def _show_edit_proposal_page(self) -> None:
        if self._detail_loan is None:
            return
        loan = self._detail_loan
        self._edit_principal.set_amount(loan.principal_amount)
        self._edit_term.setText(str(loan.term_months))
        self._edit_first_due_date.setText(fecha(loan.first_due_date))
        self._edit_guarantee_type.setText(loan.guarantee_type)
        self._edit_guarantee_amount.set_amount(loan.guarantee_amount)
        for attribute, _label, field_name in _CHARGE_FIELDS:
            getattr(self, f"_edit{attribute}").set_amount(getattr(loan, field_name))
        self._stack.setCurrentIndex(_PAGE_EDIT_PROPOSAL)

    def _on_edit_proposal_submit(self) -> None:
        campos = self._proposal_fields("_edit")
        if campos is None:
            return
        if not campos["first_due_date"]:
            self._edit_first_due_date.set_error(True)
            self._toast.show_message("Indique el primer vencimiento.")
            return

        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.update_loan_proposal,
            self._session.access_token,
            error_translator=_friendly_message,
            loan_id=self._selected_loan_id,
            **campos,
        )
        self._worker.succeeded.connect(
            lambda _r: self._on_action_success("Propuesta actualizada.")
        )
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    # ---- Página de detalle -------------------------------------------------

    def _build_detail_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        back_button = QPushButton("← Volver")
        back_button.setFlat(True)
        back_button.setStyleSheet(theme.flat_button_style())
        back_button.clicked.connect(lambda: self._stack.setCurrentIndex(_PAGE_SEARCH))
        layout.addWidget(back_button)

        # -- Tarjeta resumen: título/estado + datos del préstamo --
        summary_frame, summary = card()
        summary.addWidget(section_label("Resumen del préstamo"))
        title_row = QHBoxLayout()
        self._detail_title = QLabel("")
        self._detail_title.setStyleSheet(
            f"font-size: 18px; font-weight: 600; font-family: {theme.HEADING_FONT_FAMILY};"
        )
        title_row.addWidget(self._detail_title, stretch=1)
        self._detail_badge = QLabel("")
        title_row.addWidget(self._detail_badge)
        # Second badge for BR-LOAN-009's payment_status ("Al día" / "Cuota
        # vencida") -- only shown for ACTIVE loans, which the loan status
        # badge alone doesn't distinguish (an ACTIVE loan could be current
        # or behind on payments).
        self._detail_payment_badge = QLabel("")
        title_row.addWidget(self._detail_payment_badge)
        summary.addLayout(title_row)

        # Condiciones del préstamo: lo que no es plata (plazo, tasa, fechas,
        # garantía). Va arriba y en una sola línea porque es contexto, no el
        # número que se busca al abrir la pantalla.
        self._detail_info = QLabel("")
        self._detail_info.setStyleSheet(f"color: {theme.TEXT_MUTED};")
        self._detail_info.setWordWrap(True)
        summary.addWidget(self._detail_info)

        # Composición del costo, en cifras separadas y etiquetadas. Antes esto
        # era un párrafo de texto corrido con seis montos pegados con "·": con
        # los cargos capitalizados hay tres totales distintos (total del
        # crédito, total a pagar, a desembolsar) que se parecen entre sí, y
        # confundirlos es cobrarle mal al cliente.
        self._detail_amount_labels: dict[str, QLabel] = {}
        self._detail_amount_captions: dict[str, QLabel] = {}
        amounts = ResponsiveGrid(min_cell_width=180, spacing=8)
        for field_name, label_text, destacada in _SUMMARY_ROWS:
            cell = QWidget()
            column = QVBoxLayout(cell)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(2)
            caption = QLabel(label_text)
            caption.setWordWrap(True)
            caption.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px;")
            column.addWidget(caption)
            value = QLabel("-")
            # El color va explícito en las dos ramas: un QLabel sin color
            # declarado toma la paleta del sistema, no la del tema (la misma
            # trampa que documenta flat_button_style()), y ahí el monto queda
            # ilegible o directamente invisible según el tema del escritorio.
            value.setStyleSheet(
                f"font-size: 15px; font-weight: 700; color: {theme.PRIMARY};"
                if destacada
                else f"font-size: 14px; font-weight: 600; color: {theme.TEXT_PRIMARY};"
            )
            column.addWidget(value)
            self._detail_amount_labels[field_name] = value
            self._detail_amount_captions[field_name] = caption
            amounts.add_widget(cell)
        summary.addWidget(amounts)

        self._detail_charges_breakdown = QLabel("")
        self._detail_charges_breakdown.setWordWrap(True)
        self._detail_charges_breakdown.setStyleSheet(
            f"color: {theme.TEXT_MUTED}; font-size: 12px;"
        )
        summary.addWidget(self._detail_charges_breakdown)
        layout.addWidget(summary_frame)

        # -- Tarjeta de acciones: ciclo de vida + registro de pago --
        actions_frame, actions_card = card()
        actions_card.addWidget(section_label("Acciones y cobro"))
        # ResponsiveGrid y no un QHBoxLayout: con 6 botones en una fila fija,
        # el ancho mínimo de esta tarjeta era 744px contra un viewport de
        # 604px en la ventana mínima de la app (900x560, ver main_window.py), y
        # wrap_scrollable() tiene el scroll horizontal desactivado a
        # propósito -- así que "Registrar pago" y "Eliminar préstamo" quedaban
        # literalmente fuera de la pantalla, sin forma de llegar a ellos. El
        # grid reflota a menos columnas en vez de recortar.
        actions = ResponsiveGrid(min_cell_width=150, spacing=8)
        for attribute, label, handler in (
            (
                "_edit_proposal_button",
                "Editar propuesta",
                self._show_edit_proposal_page,
            ),
            ("_approve_button", "Aprobar", self._on_approve),
            ("_disburse_button", "Desembolsar", self._on_disburse),
            ("_default_button", "Marcar incumplido", self._on_mark_defaulted),
            # BR-LOAN-014: la contraparte de "Marcar incumplido", pegada a él
            # a propósito -- son la misma decisión en los dos sentidos.
            (
                "_revert_default_button",
                "Revertir incumplimiento",
                self._on_revert_default,
            ),
            ("_schedule_button", "Ver cronograma", self._on_view_schedule),
        ):
            button = QPushButton(label)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(theme.secondary_button_style())
            button.clicked.connect(handler)
            setattr(self, attribute, button)
            actions.add_widget(button)
        actions_card.addWidget(actions)

        # BR-LOAN-012 va en su propia fila, alineada a la derecha, y no como
        # una celda más del grid de arriba: es la única acción de la tarjeta
        # que no se puede deshacer, y mezclarla entre las otras cinco (que en
        # el grid además cambian de posición al reflotar) invitaría a errarle
        # de botón.
        delete_row = QHBoxLayout()
        delete_row.addStretch()
        self._delete_button = QPushButton("Eliminar préstamo")
        self._delete_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_button.setStyleSheet(theme.danger_button_style())
        self._delete_button.setToolTip(
            "Elimina definitivamente el préstamo, en cualquier estado, junto "
            "con sus pagos registrados. No se puede deshacer."
        )
        self._delete_button.clicked.connect(self._on_delete_loan)
        delete_row.addWidget(self._delete_button)
        actions_card.addLayout(delete_row)

        # Misma razón que la fila de acciones: 5 controles fijos no entraban.
        payment_row = ResponsiveGrid(min_cell_width=190, spacing=10)

        # BR-LOAN-010: el monto ya no se tipea libremente -- se elige la
        # cuota puntual que se está saldando y el monto sale fijo de ahí
        # (el servidor lo recalcula por su cuenta igual, esto es solo para
        # que el usuario vea antes de confirmar). La modificación real del
        # monto de una cuota sigue siendo exclusivamente vía "Ajustar" en
        # el cronograma (UpdateInstallmentAmount), no acá.
        installment_field, self._payment_installment_combo = labeled_combo(
            "Cuota a pagar"
        )
        self._payment_installment_combo.currentIndexChanged.connect(
            self._on_payment_installment_changed
        )
        payment_row.add_widget(installment_field)

        amount_field, self._payment_amount_display = labeled_field(
            "Monto a registrar (Gs)", input_cls=CurrencyInput
        )
        # Incluye la mora devengada (BR-LOAN-017), igual que la tarjeta de
        # cobro de CashView: el servidor cobra cuota + mora, así que mostrar
        # sólo la cuota haría que se registrara un monto distinto del que el
        # operador vio antes de confirmar. El desglose va en
        # _payment_breakdown, debajo de la fila.
        self._payment_amount_display.setReadOnly(True)
        payment_row.add_widget(amount_field)

        # BR-LOAN-018: sólo con "Pago total del préstamo". Deshabilitado y no
        # oculto, mismo criterio (y mismo motivo) que en la tarjeta de cobro
        # de CashView.
        discount_field, self._payment_discount_input = labeled_field(
            "Descuento por pago total (Gs)", "0", input_cls=CurrencyInput
        )
        self._payment_discount_input.setEnabled(False)
        self._payment_discount_input.textChanged.connect(self._refresh_payment_total)
        payment_row.add_widget(discount_field)

        # BR-CAJA-004: el efectivo volvió a ser un medio de cobro válido, y se
        # imputa a la caja abierta del operador. El campo de referencia solo
        # aplica al resto de los medios -- se deshabilita al elegir Efectivo
        # en vez de ocultarse, para que el usuario vea que el campo existe y
        # entienda por qué no se lo pide.
        method_field, self._payment_method_combo = labeled_combo("Medio de pago")
        payment_row.add_widget(method_field)

        reference_field, self._payment_reference_input = labeled_field(
            "Código/número de transferencia"
        )
        payment_row.add_widget(reference_field)

        # Empty caption-height spacer keeps the button's top edge aligned with
        # the labeled inputs beside it rather than sitting a row too high.
        button_wrapper = QWidget()
        button_column = QVBoxLayout(button_wrapper)
        button_column.setContentsMargins(0, 0, 0, 0)
        button_column.setSpacing(4)
        button_column.addWidget(QLabel(""))
        self._record_payment_button = QPushButton("Registrar pago")
        self._record_payment_button.setCursor(Qt.CursorShape.PointingHandCursor)
        # Es la acción principal de la pantalla para el cobrador: va en el
        # estilo de llamada a la acción, no en el mismo gris que "Aprobar" o
        # "Ver cronograma". Antes se perdía entre otros cinco botones iguales.
        self._record_payment_button.setStyleSheet(theme.accent_button_style())
        self._record_payment_button.clicked.connect(self._on_record_payment)
        button_column.addWidget(self._record_payment_button)
        payment_row.add_widget(button_wrapper)

        # Ticket térmico del cobro recién hecho. Vive en el grid (que reflota)
        # y no en la fila de Documentos, que ya tiene 4 controles fijos por
        # documento y no admite un quinto sin recortarse en la ventana mínima.
        ticket_wrapper = QWidget()
        ticket_column = QVBoxLayout(ticket_wrapper)
        ticket_column.setContentsMargins(0, 0, 0, 0)
        ticket_column.setSpacing(4)
        ticket_column.addWidget(QLabel(""))
        self._ticket_button = QPushButton("Imprimir ticket")
        self._ticket_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ticket_button.setStyleSheet(theme.secondary_button_style())
        self._ticket_button.setToolTip(
            "Imprime el ticket de 80 mm del último cobro registrado en esta "
            "sesión, en la impresora térmica."
        )
        self._ticket_button.setEnabled(False)
        self._ticket_button.clicked.connect(self._on_print_fresh_ticket)
        ticket_column.addWidget(self._ticket_button)
        payment_row.add_widget(ticket_wrapper)
        actions_card.addWidget(payment_row)

        # BR-LOAN-017: por qué el monto a registrar no coincide con la cuota.
        # Mismo criterio (y mismo texto) que la tarjeta de cobro de la caja:
        # quien cobra tiene que poder explicárselo al cliente.
        self._payment_breakdown = QLabel("")
        self._payment_breakdown.setWordWrap(True)
        self._payment_breakdown.setStyleSheet(
            f"color: {theme.ERROR}; font-size: 12px; font-weight: 600;"
        )
        self._payment_breakdown.hide()
        actions_card.addWidget(self._payment_breakdown)

        # Se puebla DESPUÉS de que existe el campo de referencia: el primer
        # addItem() mueve el índice de -1 a 0 y dispara _on_payment_method_
        # changed, que lo toca. Mismo orden (y mismo motivo) que en cash_view.
        for label, value in _PAYMENT_METHODS:
            self._payment_method_combo.addItem(label, value)
        self._payment_method_combo.currentIndexChanged.connect(
            self._on_payment_method_changed
        )

        payment_hint = QLabel(
            "Efectivo se cobra en ventanilla y se imputa a la caja abierta del "
            "operador. Transferencia cubre transferencia bancaria, descuento "
            "directo o descuento en cuenta específica, y exige la referencia. "
            "El monto sale fijo de la cuota elegida; para cambiar el monto de "
            'una cuota use "Ajustar" en el cronograma.'
        )
        payment_hint.setWordWrap(True)
        payment_hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 12px;")
        actions_card.addWidget(payment_hint)
        layout.addWidget(actions_frame)

        # -- Tarjeta de cobros registrados (BR-LOAN-016) --
        #
        # Hasta que existió esta tarjeta, un cobro solo lo veía quien lo
        # registraba y solo hasta cambiar de pantalla: el resto del personal
        # tenía que pedirle el papel o mirar el saldo y deducir. Acá queda el
        # historial completo del préstamo, y desde acá se reimprime el
        # comprobante de cualquier cobro anterior.
        payments_frame, payments_card = card()
        payments_card.addWidget(section_label("Cobros registrados"))
        self._payments_caption = QLabel("")
        self._payments_caption.setWordWrap(True)
        self._payments_caption.setStyleSheet(
            f"color: {theme.TEXT_MUTED}; font-size: 12px;"
        )
        payments_card.addWidget(self._payments_caption)

        self._payments_table = QTableWidget(0, len(_PAYMENT_HEADERS))
        self._payments_table.setHorizontalHeaderLabels(_PAYMENT_HEADERS)
        size_columns(self._payments_table, stretch_column=4)
        self._payments_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self._payments_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self._payments_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self._payments_table.itemSelectionChanged.connect(self._on_payment_row_selected)
        self._payments_table.setMaximumHeight(180)
        style_table(self._payments_table)
        set_empty_message(
            self._payments_table,
            "Este préstamo todavía no tiene cobros registrados.",
        )
        payments_card.addWidget(self._payments_table)

        # Botones fuera de la tabla y no un widget por fila: una celda con
        # widget no se puede medir con ResizeToContents (la trampa que ya
        # documenta la columna "Ajustar" del cronograma), y acá serían dos por
        # fila. Se elige la fila y se reimprime.
        reprint_row = ResponsiveGrid(min_cell_width=200, spacing=8)
        self._reprint_ticket_button = QPushButton("Reimprimir ticket (80 mm)")
        self._reprint_ticket_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reprint_ticket_button.setStyleSheet(theme.secondary_button_style())
        self._reprint_ticket_button.clicked.connect(self._on_reprint_ticket)
        reprint_row.add_widget(self._reprint_ticket_button)

        self._reprint_receipt_button = QPushButton("Reimprimir comprobante A4")
        self._reprint_receipt_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reprint_receipt_button.setStyleSheet(theme.secondary_button_style())
        self._reprint_receipt_button.clicked.connect(self._on_reprint_receipt)
        reprint_row.add_widget(self._reprint_receipt_button)

        # BR-LOAN-019. Mismo patrón que la reimpresión: se elige la fila y se
        # actúa. Rojo de contorno (danger_button_style) para que no compita con
        # las reimpresiones, que es lo que se aprieta casi siempre.
        self._delete_payment_button = QPushButton("Eliminar cobro")
        self._delete_payment_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_payment_button.setStyleSheet(theme.danger_button_style())
        self._delete_payment_button.setToolTip(
            "Elimina el cobro elegido si se registró por error. Pide un motivo, "
            "que queda auditado."
        )
        self._delete_payment_button.clicked.connect(self._on_delete_payment)
        reprint_row.add_widget(self._delete_payment_button)
        payments_card.addWidget(reprint_row)
        self._on_payment_row_selected()
        layout.addWidget(payments_frame)

        # -- Tarjeta de documentos: Liquidación / Pagaré / Contrato --
        docs_frame, docs_card = card()
        docs_card.addWidget(section_label("Documentos"))
        docs_hint = QLabel(
            "El Pagaré y el Contrato son instrumentos legales: se emiten con las "
            "condiciones autorizadas por la entidad (interés compensatorio, mora "
            "y vencimiento anticipado). Verificá los datos del cliente antes de "
            "imprimir y entregar para la firma."
        )
        docs_hint.setWordWrap(True)
        docs_hint.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px;")
        docs_card.addWidget(docs_hint)

        self._document_buttons: dict[
            str, tuple[QPushButton, QPushButton, QPushButton]
        ] = {}
        for kind, label in _DOCUMENT_LABELS.items():
            row = QHBoxLayout()
            row.addWidget(QLabel(label), stretch=1)
            download_button = QPushButton("Descargar PDF")
            download_button.setStyleSheet(theme.secondary_button_style())
            download_button.clicked.connect(
                lambda _checked=False, k=kind: self._start_document_export(
                    k, "download"
                )
            )
            row.addWidget(download_button)
            docx_button = QPushButton("Descargar DOCX")
            docx_button.setStyleSheet(theme.secondary_button_style())
            docx_button.clicked.connect(
                lambda _checked=False, k=kind: self._start_document_export(
                    k, "download_docx"
                )
            )
            row.addWidget(docx_button)
            print_button = QPushButton("Imprimir")
            print_button.setStyleSheet(theme.secondary_button_style())
            print_button.clicked.connect(
                lambda _checked=False, k=kind: self._start_document_export(k, "print")
            )
            row.addWidget(print_button)
            docs_card.addLayout(row)
            self._document_buttons[kind] = (download_button, docx_button, print_button)
        layout.addWidget(docs_frame)

        layout.addStretch()
        return page

    def _load_detail(self, loan_id: str) -> None:
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.get_loan_by_id,
            self._session.access_token,
            loan_id,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(self._on_detail_loaded)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_detail_loaded(self, loan) -> None:
        self._selected_loan_id = loan.id
        self._detail_loan = loan
        # El historial se pide junto con el detalle, así que un cobro que
        # registró otro operador aparece con solo abrir el préstamo.
        self._load_payments(loan.id)
        self._detail_title.setText(f"Préstamo {loan.id[:8]}…")
        _apply_status_badge(self._detail_badge, loan.status)
        if loan.payment_status:
            cuotas_texto, cuotas_color = _cuotas_texto_y_color(loan)
            self._detail_payment_badge.setText(cuotas_texto)
            self._detail_payment_badge.setStyleSheet(
                f"background-color: {cuotas_color}; color: white; border-radius: 10px; "
                "padding: 3px 10px; font-size: 12px; font-weight: 600;"
            )
            self._detail_payment_badge.show()
        else:
            self._detail_payment_badge.hide()
        garantia = (
            f"{loan.guarantee_type} ({gs(loan.guarantee_amount)})"
            if loan.guarantee_type
            else "sin garantía"
        )
        self._detail_info.setText(
            f"Plazo: {loan.term_months} cuotas  ·  "
            f"Tasa de interés: {rate_percent(loan.interest_rate)} anual "
            f"({rate_percent_mensual(loan.interest_rate)} mensual)  ·  "
            f"Primer vencimiento: {fecha(loan.first_due_date)}  ·  "
            f"Garantía: {garantia}"
        )
        for field_name, value_label in self._detail_amount_labels.items():
            value_label.setText(gs(getattr(loan, field_name)))
            if field_name == _SUMMARY_ROWS_MORA:
                hay_mora = _es_monto_positivo(loan.accrued_late_fee)
                value_label.setStyleSheet(
                    "font-size: 14px; font-weight: 700; "
                    + (
                        f"color: {theme.ERROR};"
                        if hay_mora
                        else f"color: {theme.TEXT_MUTED};"
                    )
                )
        # BR-LOAN-018: con descuento, total_paid incluye lo condonado. Misma
        # fila (y mismo texto) que la Liquidación, para que no discrepen.
        pagado_etiqueta, pagado_valor = documents.fila_total_pagado_prestamo(loan)
        self._detail_amount_captions["total_paid"].setText(pagado_etiqueta)
        self._detail_amount_labels["total_paid"].setText(pagado_valor)
        self._detail_charges_breakdown.setText(_charges_breakdown_text(loan))

        puede_pagare_contrato = loan.status in ("APPROVED", "ACTIVE", "PAID")
        total_pagado = Decimal(loan.total_paid) if loan.total_paid else Decimal("0")
        puede_liquidacion = loan.status == "PAID" or total_pagado > 0
        # El ticket térmico es para el cobro recién registrado (sin marca de
        # reimpresión); los anteriores se reimprimen desde la tabla de cobros.
        hay_cobro_reciente = (
            self._last_payment is not None and self._last_payment_loan_id == loan.id
        )
        self._ticket_button.setEnabled(hay_cobro_reciente)
        for kind, (
            download_button,
            docx_button,
            print_button,
        ) in self._document_buttons.items():
            if kind == "ficha_cliente":
                # Uso interno para decidir la aprobación: tiene que estar
                # disponible especialmente en PENDING, antes de que exista
                # "puede_pagare_contrato" -- no se restringe por estado.
                enabled = True
            elif kind == "liquidacion":
                enabled = puede_liquidacion
            elif kind == "comprobante":
                # BR-LOAN-011: solo hay comprobante para un pago concreto, y
                # solo se conserva el de esta sesión (ver _last_payment).
                enabled = (
                    self._last_payment is not None
                    and self._last_payment_loan_id == loan.id
                )
            else:
                enabled = puede_pagare_contrato
            # "cronograma" se entrega al cliente una vez que el préstamo tiene
            # un cronograma confirmado (mismo criterio que pagaré/contrato:
            # APPROVED/ACTIVE/PAID), no ya en PENDING, aunque el cronograma
            # sea calculable desde antes -- entregarlo antes de la aprobación
            # induciría a pensar que los términos ya están cerrados.
            download_button.setEnabled(enabled)
            docx_button.setEnabled(enabled)
            print_button.setEnabled(enabled)

        role = self._session.role
        # Cada acción del grid dice en su tooltip por qué está deshabilitada:
        # ver _apply_action_gate(). "Desembolsar" es el caso que más se
        # confunde con una opción ausente -- necesita el préstamo Aprobado
        # *y* nivel Agente de Créditos, y un Estándar que acaba de aprobarlo
        # se queda mirando un botón gris sin saber cuál de las dos le falta.
        _apply_action_gate(
            self._edit_proposal_button,
            statuses=("PENDING",),
            tier="CREDIT_ANALYST",
            loan_status=loan.status,
            role=role,
            role_ok=can_originate_credit(role),
        )
        _apply_action_gate(
            self._approve_button,
            statuses=("PENDING",),
            tier="CREDIT_ANALYST",
            loan_status=loan.status,
            role=role,
            role_ok=role_at_least(role, "CREDIT_ANALYST"),
        )
        _apply_action_gate(
            self._disburse_button,
            statuses=("APPROVED",),
            tier="MANAGER",
            loan_status=loan.status,
            role=role,
            role_ok=role_at_least(role, "MANAGER"),
        )
        _apply_action_gate(
            self._default_button,
            statuses=("ACTIVE",),
            tier="CREDIT_ANALYST",
            loan_status=loan.status,
            role=role,
            role_ok=role_at_least(role, "CREDIT_ANALYST"),
        )
        # BR-LOAN-014. Se deshabilita (no se oculta) como el resto del grid de
        # acciones: sólo el borrado, que es irreversible, se esconde por rol.
        _apply_action_gate(
            self._revert_default_button,
            statuses=("DEFAULTED",),
            tier="CREDIT_ANALYST",
            loan_status=loan.status,
            role=role,
            role_ok=can_revert_default(role),
        )
        # BR-LOAN-012. Se oculta (no se deshabilita) para quien no tiene el
        # rol, misma convención que el ítem "Usuarios" del sidebar. Desde
        # 2026-10-07 ningún estado lo impide (decisión de la entidad).
        self._delete_button.setVisible(can_delete_loan(role))
        can_pay = loan.status == "ACTIVE" and role_at_least(role, "CASHIER")
        self._record_payment_button.setEnabled(can_pay)
        self._payment_installment_combo.setEnabled(can_pay)
        self._payment_method_combo.setEnabled(can_pay)
        self._payment_reference_input.setEnabled(can_pay)
        # Re-aplica la regla de BR-CAJA-004 sobre el campo de referencia: si
        # el medio seleccionado era Efectivo, la línea de arriba lo acaba de
        # re-habilitar y hay que volver a apagarlo.
        self._on_payment_method_changed(self._payment_method_combo.currentIndex())
        if can_pay:
            self._load_pending_installments()
        else:
            self._payment_installment_combo.clear()
            self._payment_amount_display.clear()

        self._stack.setCurrentIndex(_PAGE_DETAIL)

        if self._pending_schedule_after_create:
            self._pending_schedule_after_create = False
            self._on_view_schedule()

    def _run_loan_action(
        self, worker_fn, *args, on_success, on_failure=None, **kwargs
    ) -> None:
        """`on_failure` es opcional y se suma al manejo de error habitual, no
        lo reemplaza: lo usa el cobro para volver a habilitar su botón."""
        self._set_loading(True)
        self._worker = AsyncWorker(
            worker_fn,
            self._session.access_token,
            *args,
            error_translator=_friendly_message,
            **kwargs,
        )
        self._worker.succeeded.connect(on_success)
        self._worker.failed.connect(self._on_error)
        if on_failure is not None:
            self._worker.failed.connect(on_failure)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_approve(self) -> None:
        self._run_loan_action(
            self._client.approve_loan,
            self._selected_loan_id,
            on_success=lambda _r: self._on_action_success("Préstamo aprobado."),
        )

    def _on_disburse(self) -> None:
        self._run_loan_action(
            self._client.disburse_loan,
            self._selected_loan_id,
            on_success=lambda _r: self._on_action_success("Préstamo desembolsado."),
        )

    def _on_mark_defaulted(self) -> None:
        confirm = QMessageBox.question(
            self, "Confirmar", "¿Marcar este préstamo como incumplido?"
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self._run_loan_action(
            self._client.mark_defaulted,
            self._selected_loan_id,
            on_success=lambda _r: self._on_action_success(
                "Préstamo marcado como incumplido."
            ),
        )

    def _on_revert_default(self) -> None:
        """BR-LOAN-014: levanta el incumplimiento para poder volver a cobrar.

        Pide el motivo (el servidor lo exige) pero, a diferencia del borrado,
        sin diálogo previo de confirmación: la acción es reversible -- se puede
        volver a marcar incumplido -- y no destruye nada, así que dos ventanas
        seguidas serían ruido. El préstamo vuelve a ACTIVE y, si el cliente
        sigue en mora, la fila "Cuotas" lo mostrará igual: el estado del
        préstamo y el estado de pago son cosas distintas (BR-LOAN-009).
        """
        if self._selected_loan_id is None:
            return
        motivo, ok = QInputDialog.getText(
            self,
            "Revertir incumplimiento",
            "Indique por qué se levanta el incumplimiento (queda auditado):",
        )
        if not ok:
            return
        motivo = motivo.strip()
        if not motivo:
            self._toast.show_message(
                "Debe indicar el motivo para revertir el incumplimiento."
            )
            return
        self._run_loan_action(
            self._client.revert_default,
            self._selected_loan_id,
            motivo,
            on_success=lambda _r: self._on_action_success(
                "Incumplimiento revertido: el préstamo vuelve a estar activo."
            ),
        )

    def _on_delete_loan(self) -> None:
        """BR-LOAN-012: eliminar un préstamo cargado por error.

        Dos pasos a propósito -- una confirmación que dice exactamente qué se
        va a borrar y que no se puede deshacer, y recién después el motivo,
        que el servidor exige y que queda en el AuditLog como único rastro del
        préstamo. Cancelar en cualquiera de los dos aborta sin llamar al
        servidor.
        """
        if self._selected_loan_id is None or self._detail_loan is None:
            return
        loan = self._detail_loan
        estado = _ESTADOS_LABEL.get(loan.status, loan.status)
        # Desde que se puede borrar un préstamo que ya cobró, la confirmación
        # tiene que decir cuánta plata cobrada desaparece con él: es lo que el
        # operador necesita para asumir el riesgo sabiendo qué borra.
        aviso_pagos = (
            f"Se eliminarán también sus pagos registrados "
            f"({gs(loan.total_paid)} cobrados). El efectivo ya ingresado a "
            "caja no se modifica.\n\n"
            if _es_monto_positivo(loan.total_paid)
            else ""
        )
        confirm = QMessageBox.question(
            self,
            "Eliminar préstamo",
            f"¿Eliminar definitivamente el préstamo {loan.id[:8]}… "
            f"({estado}, capital {gs(loan.principal_amount)})?\n\n"
            + aviso_pagos
            + "Esta acción no se puede deshacer: el préstamo desaparece del "
            "sistema y solo queda el registro de auditoría.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        motivo, ok = QInputDialog.getText(
            self,
            "Motivo de la eliminación",
            "Indique por qué se elimina este préstamo (queda auditado):",
        )
        if not ok:
            return
        motivo = motivo.strip()
        if not motivo:
            self._toast.show_message(
                "Debe indicar el motivo de la eliminación para continuar."
            )
            return

        self._run_loan_action(
            self._client.delete_loan,
            self._selected_loan_id,
            motivo,
            on_success=self._on_loan_deleted,
        )

    def _on_loan_deleted(self, response) -> None:
        """El préstamo ya no existe, así que no se puede recargar el detalle
        como hace _on_action_success -- se vuelve a la lista del cliente, que
        es donde tiene sentido quedar parado después de borrar. Se limpia
        además todo el estado que apuntaba al préstamo borrado (incluido el
        comprobante en memoria), para que ningún botón siga operando sobre un
        id que ya no resuelve."""
        self._selected_loan_id = None
        self._detail_loan = None
        self._last_payment = None
        self._last_payment_loan_id = None
        self._pending_schedule_after_create = False
        self._toast.show_message("Préstamo eliminado.")
        client_id = response.client_id or self._current_client_id
        if client_id:
            # Se vuelve siempre a la lista de préstamos del cliente, aunque
            # se haya llegado al detalle desde otro lado (p. ej. la cartera
            # activa): es la lista donde el borrado se nota.
            self._client_search_section.hide()
            self._loans_section.show()
            self._run_list(client_id)
        self._stack.setCurrentIndex(_PAGE_SEARCH)

    def _load_pending_installments(self) -> None:
        """Puebla "Cuota a pagar" con las cuotas todavía no cubiertas
        (BR-LOAN-010) -- fetch separado del detalle porque necesita el
        cronograma completo (GetAmortizationSchedule), no solo lo que ya
        trae GetLoanById."""
        self._payment_installment_combo.clear()
        self._payment_amount_display.clear()
        self._installments_worker = AsyncWorker(
            self._client.get_amortization_schedule,
            self._session.access_token,
            self._selected_loan_id,
            error_translator=_friendly_message,
        )
        self._installments_worker.succeeded.connect(
            self._on_pending_installments_loaded
        )
        self._installments_worker.failed.connect(self._on_error)
        self._installments_worker.start()

    def _on_pending_installments_loaded(self, response) -> None:
        self._payment_installment_combo.clear()
        for installment in response.installments:
            if installment.is_paid:
                continue
            label = (
                f"Cuota {installment.installment_number} · "
                f"Vence {fecha(installment.due_date)} · {gs(installment.amount_due)}"
            )
            if _es_monto_positivo(installment.late_fee):
                label += f" + mora {gs(installment.late_fee)}"
            self._payment_installment_combo.addItem(
                label,
                (
                    installment.installment_number,
                    installment.amount_due,
                    installment.late_fee,
                ),
            )
        # BR-LOAN-018: al final, igual que en CashView.
        opcion_total = payoff.payoff_item(response)
        if opcion_total is not None:
            self._payment_installment_combo.addItem(*opcion_total)
        has_pending = self._payment_installment_combo.count() > 0
        self._record_payment_button.setEnabled(
            has_pending and self._record_payment_button.isEnabled()
        )
        self._on_payment_installment_changed(
            self._payment_installment_combo.currentIndex()
        )

    def _on_payment_method_changed(self, _index: int) -> None:
        """BR-CAJA-004: la referencia solo tiene sentido fuera del efectivo.
        Se deshabilita (y se limpia) en vez de ocultarse, para que quede claro
        que el campo existe y por qué no se pide en este medio."""
        es_efectivo = self._payment_method_combo.currentData() == "EFECTIVO"
        self._payment_reference_input.setEnabled(
            not es_efectivo and self._record_payment_button.isEnabled()
        )
        if es_efectivo:
            self._payment_reference_input.clear()
            self._payment_reference_input.set_error(False)

    def _on_payment_installment_changed(self, index: int) -> None:
        data = self._payment_installment_combo.itemData(index)
        # El descuento es sólo de la cancelación total (BR-LOAN-018): al pasar
        # a una cuota se borra, para que no viaje escondido después.
        es_total = payoff.is_pay_in_full(data)
        self._payment_discount_input.setEnabled(es_total)
        if not es_total:
            self._payment_discount_input.clear()
            self._payment_discount_input.set_error(False)
        self._refresh_payment_total()

    def _refresh_payment_total(self) -> None:
        data = self._payment_installment_combo.itemData(
            self._payment_installment_combo.currentIndex()
        )
        if data is None:
            self._payment_amount_display.clear()
            self._payment_breakdown.hide()
            return
        _numero, monto_pendiente, mora = data
        es_total = payoff.is_pay_in_full(data)
        descuento = self._payment_discount_input.raw_value() if es_total else ""
        # El campo muestra el TOTAL que el servidor va a registrar: monto
        # menos descuento más la mora devengada (BR-LOAN-017/018). Mostrar
        # otra cifra dejaría al operador confirmando un monto distinto del que
        # se cobra.
        total = payoff.amount_to_collect(monto_pendiente, mora, descuento)
        self._payment_amount_display.set_amount(str(total))
        if es_total:
            self._payment_discount_input.set_error(
                payoff.discount_error(descuento, monto_pendiente) is not None
            )
        texto = payoff.breakdown_text(monto_pendiente, mora, descuento, es_total)
        self._payment_breakdown.setText(texto)
        self._payment_breakdown.setVisible(bool(texto))

    def _on_record_payment(self) -> None:
        index = self._payment_installment_combo.currentIndex()
        data = self._payment_installment_combo.itemData(index)
        if data is None:
            self._toast.show_message("No hay cuotas pendientes para registrar un pago.")
            return
        numero_cuota, monto, _mora = data
        es_total = payoff.is_pay_in_full(data)
        descuento = self._payment_discount_input.raw_value() if es_total else ""
        error_descuento = payoff.discount_error(descuento, monto) if es_total else None
        if error_descuento:
            self._payment_discount_input.set_error(True)
            self._toast.show_message(error_descuento)
            return
        medio = self._payment_method_combo.currentData()
        reference = self._payment_reference_input.text().strip()
        # BR-CAJA-004: en efectivo no hay referencia que pedir -- la
        # trazabilidad la da el movimiento de caja que genera el servidor.
        if medio != "EFECTIVO" and not reference:
            self._payment_reference_input.set_error(True)
            self._toast.show_message(
                "Ingrese el código o número de transferencia del pago."
            )
            return
        self._payment_reference_input.set_error(False)
        # Apagado mientras el cobro viaja, misma razón que en CashView: hasta
        # que vuelve el RPC el combo sigue ofreciendo la misma cuota, y un
        # segundo clic manda un segundo cobro. Se rehabilita sólo si falla; si
        # sale bien, la recarga del detalle deja el botón como corresponda.
        self._record_payment_button.setEnabled(False)
        self._run_loan_action(
            self._client.record_payment,
            self._selected_loan_id,
            reference,
            installment_number=0 if es_total else numero_cuota,
            payment_method=medio,
            pay_in_full=es_total,
            discount_amount=descuento,
            on_success=self._on_payment_recorded,
            on_failure=lambda _mensaje: self._record_payment_button.setEnabled(True),
        )

    def _on_payment_recorded(self, response) -> None:
        self._payment_reference_input.clear()
        self._last_payment = response
        self._last_payment_loan_id = self._selected_loan_id
        cuotas = documents.cuotas_cubiertas_texto(
            response.covered_installments, response.total_installments
        )
        # BR-LOAN-017: si se cobró mora hay que decirlo acá, porque el monto
        # registrado no coincide con la cuota que el operador eligió.
        mora = (
            f" Se cobraron además {gs(response.late_fee_amount)} de mora "
            f"(total {gs(response.total_charged)})."
            if _es_monto_positivo(response.late_fee_amount)
            else ""
        )
        # BR-LOAN-018: el monto imputado es el saldo entero; lo que se recibió
        # es otro número, y el operador tiene que verlo.
        if response.paid_in_full:
            mora = (
                f" Préstamo cancelado: se recibieron {gs(response.total_charged)}"
                + (
                    f" con un descuento de {gs(response.discount_amount)}"
                    if _es_monto_positivo(response.discount_amount)
                    else ""
                )
                + (
                    f" (incluye {gs(response.late_fee_amount)} de mora)"
                    if _es_monto_positivo(response.late_fee_amount)
                    else ""
                )
                + "."
            )
        # _on_action_success recarga el detalle, que es lo que re-habilita la
        # fila del comprobante en la tarjeta de Documentos.
        self._on_action_success(
            f"Pago registrado — {cuotas}.{mora} Puede descargar el comprobante "
            'en "Documentos".'
        )

    def _on_action_success(self, message: str) -> None:
        self._toast.show_message(message)
        self._load_detail(self._selected_loan_id)

    # ---- Cobros registrados (BR-LOAN-016) --------------------------------

    def _load_payments(self, loan_id: str) -> None:
        """Historial de cobros del préstamo abierto.

        Se pide en cada carga del detalle (y por lo tanto también después de
        registrar un pago, que recarga el detalle): es la forma en que un
        cobro hecho por otro operador aparece en esta pantalla sin que nadie
        tenga que avisar.
        """
        self._payments_worker = AsyncWorker(
            self._client.list_loan_payments,
            self._session.access_token,
            loan_id,
            error_translator=_friendly_message,
        )
        self._payments_worker.succeeded.connect(self._on_payments_loaded)
        # Un fallo acá no debe tapar el detalle, que sí cargó: se informa y la
        # tabla queda vacía con su mensaje.
        self._payments_worker.failed.connect(self._on_error)
        self._payments_worker.start()

    def _on_payments_loaded(self, response) -> None:
        self._payment_entries = list(response.payments)
        self._payments_total_installments = response.total_installments
        self._payments_table.setRowCount(0)
        for entry in self._payment_entries:
            row = self._payments_table.rowCount()
            self._payments_table.insertRow(row)
            celdas = (
                fecha_hora(entry.paid_at.ToDatetime()),
                payoff.history_amount_text(entry),
                (
                    gs(entry.late_fee_amount)
                    if _es_monto_positivo(entry.late_fee_amount)
                    else "—"
                ),
                _PAYMENT_METHOD_LABELS.get(entry.payment_method, entry.payment_method),
                documents.cuotas_cubiertas_texto(
                    entry.covered_installments, response.total_installments
                ),
                entry.recorded_by_name or "No registrado",
            )
            for col, texto in enumerate(celdas):
                self._payments_table.setItem(row, col, QTableWidgetItem(texto))
        if self._payment_entries:
            # BR-LOAN-018: total_paid incluye lo condonado en una cancelación.
            descuentos = sum(
                (
                    Decimal(entry.discount_amount)
                    for entry in self._payment_entries
                    if _es_monto_positivo(entry.discount_amount)
                ),
                Decimal("0"),
            )
            pagado = (
                f"Total cancelado {gs(response.total_paid)} "
                f"(desc. {gs(str(descuentos))})"
                if descuentos > 0
                else f"Total pagado {gs(response.total_paid)}"
            )
            self._payments_caption.setText(
                f"{len(self._payment_entries)} cobro(s) · {pagado} · "
                f"Saldo {gs(response.remaining_balance)}. "
                "Elegí un cobro para volver a imprimir su comprobante."
            )
        else:
            self._payments_caption.setText(
                "Todo cobro registrado por cualquier operador aparece acá."
            )
        self._on_payment_row_selected()

    def _on_payment_row_selected(self) -> None:
        hay_seleccion = self._selected_payment_entry() is not None
        self._reprint_ticket_button.setEnabled(hay_seleccion)
        self._reprint_receipt_button.setEnabled(hay_seleccion)
        self._delete_payment_button.setEnabled(
            hay_seleccion and can_delete_payment(self._session.role)
        )

    def _on_delete_payment(self) -> None:
        """BR-LOAN-019: eliminar el cobro elegido. Confirmación y motivo en
        payment_deletion.py, compartidos con CashView."""
        entry = self._selected_payment_entry()
        if entry is None:
            return
        motivo = payment_deletion.ask_delete_reason(
            self,
            entry,
            self._payments_total_installments,
            is_latest=entry is self._payment_entries[0],
        )
        if motivo is None:
            return
        if not motivo:
            self._toast.show_message(
                "Debe indicar el motivo de la eliminación para continuar."
            )
            return
        self._run_loan_action(
            self._client.delete_loan_payment,
            entry.id,
            motivo,
            on_success=lambda response, pid=entry.id: self._on_payment_deleted(
                pid, response
            ),
        )

    def _on_payment_deleted(self, payment_id: str, response) -> None:
        # El comprobante en memoria (BR-LOAN-011) no puede seguir imprimible
        # si describe justo el cobro que se acaba de borrar.
        if (
            self._last_payment is not None
            and self._last_payment.payment_id == payment_id
        ):
            self._last_payment = None
            self._last_payment_loan_id = None
        self._on_action_success(payment_deletion.success_message(response))

    def _selected_payment_entry(self):
        fila = self._payments_table.currentRow()
        if fila < 0 or fila >= len(self._payment_entries):
            return None
        return self._payment_entries[fila]

    def _on_reprint_ticket(self) -> None:
        self._start_reprint("ticket")

    def _on_reprint_receipt(self) -> None:
        self._start_reprint("comprobante")

    def _start_reprint(self, formato: str) -> None:
        """Reimprime el cobro elegido. Necesita los datos del cliente, que el
        préstamo no trae -- mismo camino que la tarjeta de Documentos."""
        entry = self._selected_payment_entry()
        if entry is None or self._detail_loan is None:
            return
        pago = documents.CobroHistorico(entry, self._payments_total_installments)
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client_service.get_client_by_id,
            self._session.access_token,
            self._detail_loan.client_id,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(
            lambda client: self._render_reprint(formato, client, pago)
        )
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _render_reprint(self, formato: str, client, pago) -> None:
        loan = self._detail_loan
        if formato == "ticket":
            self._print_ticket(loan, client, pago)
            return
        html = documents.comprobante_pago_html(loan, client, pago)
        self._print_html(html, "Reimprimir comprobante de pago")

    def _on_print_fresh_ticket(self) -> None:
        """Ticket del cobro que se acaba de registrar -- no lleva marca de
        reimpresión porque es el primer papel de ese cobro."""
        if self._detail_loan is None or self._last_payment is None:
            return
        if self._last_payment_loan_id != self._detail_loan.id:
            return
        pago = self._last_payment
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client_service.get_client_by_id,
            self._session.access_token,
            self._detail_loan.client_id,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(
            lambda client: self._print_ticket(self._detail_loan, client, pago)
        )
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _print_ticket(self, loan, client, payment) -> None:
        """Ticket de 80 mm en la impresora térmica, sin diálogo.

        Mismo camino que cash_view: imprime directo a la térmica configurada
        en TICKET_PRINTER_NAME -- ver printing.print_ticket().

        Vive también acá y no sólo en la caja porque los otros roles cobran
        desde esta pantalla: hasta ahora sólo podían emitir el A4, aunque el
        papel que el cliente se lleva sea el mismo.
        """
        try:
            printing.print_ticket(loan, client, payment)
        except printing.PrinterNotFoundError as exc:
            self._toast.show_message(str(exc))
            return
        except printing.PrinterError as exc:
            self._toast.show_message(str(exc))
            return
        self._toast.show_message("Ticket enviado a la impresora.")

    def _print_html(self, html: str, titulo: str) -> None:
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        dialog.setWindowTitle(titulo)
        if dialog.exec() != QPrintDialog.DialogCode.Accepted:
            return
        # Después del diálogo: aceptarlo reemplaza el layout de página por el
        # de la impresora elegida (ver page_layout.aplicar_hoja).
        aplicar_hoja(printer)
        document = QTextDocument()
        document.setHtml(html)
        try:
            document.print_(printer)
        except OSError as exc:
            self._toast.show_message(_friendly_file_error(exc))

    # ---- Página de cronograma (sistema alemán) ----------------------------

    def _build_schedule_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        back_button = QPushButton("← Volver")
        back_button.setFlat(True)
        back_button.setStyleSheet(theme.flat_button_style())
        back_button.clicked.connect(lambda: self._stack.setCurrentIndex(_PAGE_DETAIL))
        layout.addWidget(back_button)

        title = QLabel("Cronograma de amortización (sistema alemán)")
        title.setStyleSheet(
            f"font-size: 16px; font-weight: 600; font-family: {theme.HEADING_FONT_FAMILY};"
        )
        # Can get clipped at the app's minimum window width otherwise --
        # word wrap lets it flow to a second line instead.
        title.setWordWrap(True)
        layout.addWidget(title)

        # Tiras de estadísticas -- evoca el isotipo de "gráfico de barras
        # ascendente" del doc de branding como resumen visual, sin depender de
        # una librería de gráficos (no hay ninguna en este proyecto).
        stats_row = QHBoxLayout()
        paid_frame, self._schedule_paid_value = stat_tile("Total pagado (Gs)")
        stats_row.addWidget(paid_frame)
        remaining_frame, self._schedule_remaining_value = stat_tile(
            "Saldo restante (Gs)"
        )
        stats_row.addWidget(remaining_frame)
        layout.addLayout(stats_row)

        self._schedule_table = QTableWidget(0, len(_SCHEDULE_TABLE_HEADERS))
        self._schedule_table.setHorizontalHeaderLabels(_SCHEDULE_TABLE_HEADERS)
        size_columns(self._schedule_table, stretch_column=2)
        # La última columna lleva el botón "Ajustar" vía setCellWidget, y
        # ResizeToContents mide el delegate del ítem, no el widget de la
        # celda -- por eso quedaba a un ancho que recortaba el botón a "ust".
        # Se fija a partir del sizeHint real del mismo botón que se va a
        # insertar, en vez de un número mágico que dependa de la fuente.
        # Una fila ajustada lleva dos botones ("Ajustar" y "Quitar",
        # BR-LOAN-015), así que el ancho se mide sobre los dos y no sobre uno
        # solo -- si no, en esas filas el segundo botón queda recortado.
        probe = QPushButton("Ajustar")
        probe.setStyleSheet(theme.flat_button_style())
        probe_remove = QPushButton("Quitar")
        probe_remove.setStyleSheet(theme.flat_button_style())
        self._schedule_table.horizontalHeader().setSectionResizeMode(
            _SCHEDULE_COL_ADJUST, QHeaderView.ResizeMode.Fixed
        )
        self._schedule_table.setColumnWidth(
            _SCHEDULE_COL_ADJUST,
            probe.sizeHint().width() + probe_remove.sizeHint().width() + 40,
        )
        self._schedule_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        style_table(self._schedule_table)
        layout.addWidget(self._schedule_table, stretch=1)

        return page

    def _on_view_schedule(self) -> None:
        if self._selected_loan_id is None:
            return
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.get_amortization_schedule,
            self._session.access_token,
            self._selected_loan_id,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(self._on_schedule_loaded)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _connect_adjust_button(self, button: QPushButton, installment) -> None:
        """Extracted out of _on_schedule_loaded's loop so the connect() call
        doesn't need a long lambda default-argument list on one line (each
        call gets its own numero/monto locals, so no shared-loop-variable
        closure bug -- same binding trick as the lambda it replaces, just
        via a fresh function scope instead of default arguments)."""
        numero = installment.installment_number
        monto = installment.payment_amount
        button.clicked.connect(
            lambda _checked=False: self._on_adjust_installment(numero, monto)
        )

    def _on_schedule_loaded(self, response) -> None:
        self._schedule_table.setRowCount(0)
        is_active = (
            self._detail_loan is not None and self._detail_loan.status == "ACTIVE"
        )
        can_adjust = is_active and can_edit_installment_amount(self._session.role)
        for installment in response.installments:
            row = self._schedule_table.rowCount()
            self._schedule_table.insertRow(row)
            monto_label = gs(installment.payment_amount)
            if installment.is_adjusted:
                monto_label += " (ajustada)"
            values = (
                str(installment.installment_number),
                fecha(installment.due_date),
                monto_label,
                gs(installment.principal_portion),
                gs(installment.interest_portion),
                gs(installment.remaining_balance),
            )
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if installment.is_adjusted:
                    item.setBackground(QColor(theme.ACCENT).lighter(160))
                self._schedule_table.setItem(row, col, item)

            is_last_installment = (
                self._detail_loan is not None
                and installment.installment_number >= self._detail_loan.term_months
            )
            if can_adjust and not is_last_installment:
                self._schedule_table.setCellWidget(
                    row,
                    _SCHEDULE_COL_ADJUST,
                    self._schedule_actions_widget(installment),
                )

        # BR-LOAN-018: el cronograma no trae el descuento; sale del préstamo
        # abierto, que es el mismo cuyo cronograma se está mostrando.
        # Texto corto (el tile es angosto); el detalle completo está en la
        # ficha y en la Liquidación.
        pagado = gs(response.total_paid)
        loan = self._detail_loan
        if (
            loan is not None
            and loan.id == self._selected_loan_id
            and _es_monto_positivo(loan.total_discount)
        ):
            pagado += f" (desc. {gs(loan.total_discount)})"
        self._schedule_paid_value.setText(pagado)
        self._schedule_remaining_value.setText(gs(response.remaining_balance))
        self._stack.setCurrentIndex(_PAGE_SCHEDULE)

    def _on_adjust_installment(
        self, installment_number: int, current_amount: str
    ) -> None:
        current_whole = str(int(Decimal(current_amount)))
        text, ok = QInputDialog.getText(
            self,
            "Ajustar cuota",
            f"Nuevo monto para la cuota {installment_number} (Gs):",
            text=current_whole,
        )
        if not ok:
            return
        text = text.strip().replace(".", "")
        try:
            monto = Decimal(text)
        except Exception:
            self._toast.show_message("Ingrese un monto numérico válido.")
            return
        if monto <= 0:
            self._toast.show_message("El monto debe ser mayor a cero.")
            return

        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.update_installment_amount,
            self._session.access_token,
            error_translator=_friendly_message,
            loan_id=self._selected_loan_id,
            installment_number=installment_number,
            adjusted_amount=str(monto),
        )
        self._worker.succeeded.connect(lambda _r: self._on_installment_adjusted())
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_installment_adjusted(self) -> None:
        self._toast.show_message("Cuota ajustada.")
        self._on_view_schedule()

    def _schedule_actions_widget(self, installment) -> QWidget:
        """Celda de acciones del cronograma: siempre "Ajustar", y además
        "Quitar" cuando esa cuota tiene un ajuste manual (BR-LOAN-015).

        El botón de quitar aparece solo en las filas ajustadas porque no hay
        nada que quitar en las demás -- misma convención de
        ocultar-en-vez-de-deshabilitar que usa la barra lateral."""
        container = QWidget()
        row_layout = QHBoxLayout(container)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)

        adjust_button = QPushButton("Ajustar")
        adjust_button.setCursor(Qt.CursorShape.PointingHandCursor)
        adjust_button.setStyleSheet(theme.flat_button_style())
        self._connect_adjust_button(adjust_button, installment)
        row_layout.addWidget(adjust_button)

        if installment.is_adjusted:
            remove_button = QPushButton("Quitar")
            remove_button.setCursor(Qt.CursorShape.PointingHandCursor)
            remove_button.setStyleSheet(theme.flat_button_style())
            remove_button.setToolTip(
                "Devuelve la cuota al monto calculado por el cronograma"
            )
            self._connect_remove_button(remove_button, installment)
            row_layout.addWidget(remove_button)

        return container

    def _connect_remove_button(self, button: QPushButton, installment) -> None:
        """Mismo truco de alcance que _connect_adjust_button: el número de
        cuota queda capturado en un scope propio por llamada."""
        numero = installment.installment_number
        button.clicked.connect(
            lambda _checked=False: self._on_remove_adjustment(numero)
        )

    def _on_remove_adjustment(self, installment_number: int) -> None:
        """BR-LOAN-015: devuelve la cuota al monto que calcula el cronograma.

        Pide el motivo (el servidor lo exige) y, como en _on_revert_default,
        sin diálogo previo de confirmación: la acción es reversible -- se puede
        volver a ajustar la cuota -- así que dos ventanas seguidas serían
        ruido. Volver a tipear el monto original **no** equivale a esto: el
        reparto del saldo se recalcula sobre los períodos restantes y la cuota
        quedaría marcada como ajustada igual.
        """
        if self._selected_loan_id is None:
            return
        motivo, ok = QInputDialog.getText(
            self,
            "Quitar ajuste de cuota",
            f"Indique por qué se quita el ajuste de la cuota "
            f"{installment_number} (queda auditado):",
        )
        if not ok:
            return
        motivo = motivo.strip()
        if not motivo:
            self._toast.show_message("Debe indicar el motivo para quitar el ajuste.")
            return

        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client.remove_installment_adjustment,
            self._session.access_token,
            error_translator=_friendly_message,
            loan_id=self._selected_loan_id,
            installment_number=installment_number,
            reason=motivo,
        )
        self._worker.succeeded.connect(lambda _r: self._on_adjustment_removed())
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_adjustment_removed(self) -> None:
        self._toast.show_message("Ajuste quitado: la cuota vuelve al monto calculado.")
        self._on_view_schedule()

    # ---- Documentos (Liquidación / Pagaré / Contrato) ----------------------

    def _start_document_export(self, kind: str, action: str) -> None:
        if self._detail_loan is None:
            return
        self._pending_document = (kind, action)
        self._set_loading(True)
        self._worker = AsyncWorker(
            self._client_service.get_client_by_id,
            self._session.access_token,
            self._detail_loan.client_id,
            error_translator=_friendly_message,
        )
        self._worker.succeeded.connect(self._on_document_client_loaded)
        self._worker.failed.connect(self._on_error)
        self._worker.finished.connect(lambda: self._set_loading(False))
        self._worker.start()

    def _on_document_client_loaded(self, client) -> None:
        kind, _action = self._pending_document
        if kind in ("liquidacion", "cronograma"):
            self._set_loading(True)
            self._worker = AsyncWorker(
                self._client.get_amortization_schedule,
                self._session.access_token,
                self._detail_loan.id,
                error_translator=_friendly_message,
            )
            self._worker.succeeded.connect(
                lambda schedule: self._render_document(client, schedule)
            )
            self._worker.failed.connect(self._on_error)
            self._worker.finished.connect(lambda: self._set_loading(False))
            self._worker.start()
        else:
            self._render_document(client, None)

    def _render_document(self, client, schedule) -> None:
        kind, action = self._pending_document
        loan = self._detail_loan

        if action == "download_docx":
            self._save_document_docx(kind, loan, client, schedule)
            return

        if kind == "ficha_cliente":
            html = documents.ficha_cliente_html(loan, client)
            default_name = f"ficha_cliente_{loan.id[:8]}.pdf"
        elif kind == "liquidacion":
            html = documents.liquidacion_html(loan, client, schedule)
            default_name = f"liquidacion_{loan.id[:8]}.pdf"
        elif kind == "pagare":
            html = documents.pagare_html(loan, client)
            default_name = f"pagare_{loan.id[:8]}.pdf"
        elif kind == "cronograma":
            html = documents.cronograma_html(loan, client, schedule)
            default_name = f"cronograma_{loan.id[:8]}.pdf"
        elif kind == "comprobante":
            html = documents.comprobante_pago_html(loan, client, self._last_payment)
            default_name = f"comprobante_{loan.id[:8]}.pdf"
        else:
            html = documents.contrato_html(loan, client)
            default_name = f"contrato_{loan.id[:8]}.pdf"

        document = QTextDocument()
        document.setHtml(html)

        if action == "download":
            path, _filter = QFileDialog.getSaveFileName(
                self, "Guardar documento", default_name, "PDF (*.pdf)"
            )
            if not path:
                return
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(path)
            aplicar_hoja(printer)
            try:
                document.print_(printer)
            except OSError as exc:
                self._toast.show_message(_friendly_file_error(exc))
                return
            self._toast.show_message("Documento guardado.")
        else:
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            dialog = QPrintDialog(printer, self)
            if dialog.exec() == QPrintDialog.DialogCode.Accepted:
                aplicar_hoja(printer)
                try:
                    document.print_(printer)
                except OSError as exc:
                    self._toast.show_message(_friendly_file_error(exc))

    def _save_document_docx(self, kind: str, loan, client, schedule) -> None:
        if kind == "ficha_cliente":
            docx_document = documents_docx.ficha_cliente_docx(loan, client)
            default_name = f"ficha_cliente_{loan.id[:8]}.docx"
        elif kind == "liquidacion":
            docx_document = documents_docx.liquidacion_docx(loan, client, schedule)
            default_name = f"liquidacion_{loan.id[:8]}.docx"
        elif kind == "pagare":
            docx_document = documents_docx.pagare_docx(loan, client)
            default_name = f"pagare_{loan.id[:8]}.docx"
        elif kind == "cronograma":
            docx_document = documents_docx.cronograma_docx(loan, client, schedule)
            default_name = f"cronograma_{loan.id[:8]}.docx"
        elif kind == "comprobante":
            docx_document = documents_docx.comprobante_pago_docx(
                loan, client, self._last_payment
            )
            default_name = f"comprobante_{loan.id[:8]}.docx"
        else:
            docx_document = documents_docx.contrato_docx(loan, client)
            default_name = f"contrato_{loan.id[:8]}.docx"

        path, _filter = QFileDialog.getSaveFileName(
            self, "Guardar documento", default_name, "Word (*.docx)"
        )
        if not path:
            return
        try:
            docx_document.save(path)
        except OSError as exc:
            self._toast.show_message(_friendly_file_error(exc))
            return
        self._toast.show_message("Documento guardado.")

    # ---- Helpers comunes -----------------------------------------------

    def _set_loading(self, loading: bool) -> None:
        # Toggling only visibility leaves the indeterminate busy-animation
        # timer running while hidden, which can leave a stale animation
        # frame (a light streak) baked into the parent's backing store when
        # the QStackedWidget switches pages right after. Parking the range
        # at (0, 1) while hidden stops that timer.
        if loading:
            self._progress.setRange(0, 0)
        else:
            self._progress.setRange(0, 1)
            self._progress.setValue(0)
        self._progress.setVisible(loading)

    def _on_error(self, message: str) -> None:
        self._toast.show_message(message)
