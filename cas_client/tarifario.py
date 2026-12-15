"""Tarifario de "Préstamos personales": la cuota publicada para cada monto y plazo.

La entidad publica una tabla de cuotas (montos de 500.000 a 50.000.000 Gs, a
6, 10, 12 y 15 meses). Cuando una propuesta cae **exactamente** en un monto y
un plazo de la tabla, la cuota de la tabla manda: el formulario la usa como
"Cuota deseada" y deriva de ella el gasto administrativo.

**La tabla no toca los porcentajes generales.** La tasa sigue siendo la de
BR-LOAN-007 (`tasa_vigente(plazo)`) y el tope de cargos el de BR-LOAN-006; lo
que la tabla fija es la *cuota*, y la diferencia entre esa cuota y la que da el
capital a la tasa del plazo entra como gasto administrativo financiado, por el
mismo camino que "Cuota deseada" (`loan_math.cargo_para_cuota_objetivo`). El
servidor recalcula el cronograma y vuelve a validar el tope al guardar.

Excepción (2026-12-15, aprobada por la dirección de la entidad): en las 7
celdas donde la cuota publicada es **menor** que la que da el capital solo a
la tasa del plazo (6 meses desde 20.000.000 Gs), el préstamo se guarda con una
tasa de excepción menor (`TASAS_EXCEPCION`, espejo manual de
`cas_server/config.LOAN_TARIFF_RATE_EXCEPTIONS`) y el gasto administrativo
completa los últimos guaraníes. La tasa base no cambia. **No se avisa en
pantalla**: el registro es solo interno (AuditLog TARIFARIO_EXCEPCION en el
servidor). `tests/client/test_tarifario.py` fija las celdas y que el espejo
coincida con el servidor.

Fuera de la tabla (otro monto u otro plazo) nada cambia. No se interpola:
un monto intermedio no tiene cuota publicada.

Funciones puras, sin Qt ni gRPC.
"""

from decimal import Decimal

PLAZOS_TARIFARIO: tuple[int, ...] = (6, 10, 12, 15)

# Monto (Gs) -> cuotas a 6, 10, 12 y 15 meses, transcritas tal cual de la
# tabla publicada. Ojo: la de 9.000.000 a 10 meses (1.306.195) rompe la
# progresión de sus vecinas (8M: 1.080.244, 10M: 1.332.146) y probablemente
# sea un error de tipeo en el original por 1.206.195; se conserva tal cual
# hasta que la entidad lo confirme.
_TABLA: dict[int, tuple[int, int, int, int]] = {
    500_000: (121_063, 78_483, 67_958, 57_537),
    1_000_000: (222_328, 144_558, 125_345, 115_075),
    1_500_000: (363_197, 235_456, 203_866, 172_611),
    2_000_000: (484_262, 313_941, 271_822, 230_148),
    2_500_000: (597_483, 387_512, 335_592, 284_226),
    3_000_000: (693_794, 450_487, 390_339, 330_834),
    3_500_000: (790_106, 513_463, 445_086, 377_456),
    4_000_000: (886_418, 576_438, 499_835, 424_099),
    4_500_000: (982_729, 639_414, 554_582, 470_723),
    5_000_000: (1_079_041, 702_389, 609_330, 517_322),
    6_000_000: (1_271_664, 828_341, 718_825, 610_566),
    7_000_000: (1_464_287, 954_292, 828_321, 703_809),
    8_000_000: (1_656_911, 1_080_244, 937_816, 797_052),
    9_000_000: (1_849_533, 1_306_195, 1_047_312, 890_296),
    10_000_000: (2_042_157, 1_332_146, 1_156_808, 983_539),
    15_000_000: (3_005_272, 1_961_902, 1_704_284, 1_449_758),
    20_000_000: (3_968_389, 2_591_657, 2_251_762, 1_915_977),
    25_000_000: (4_931_505, 3_221_414, 2_799_239, 2_382_194),
    30_000_000: (5_894_620, 3_851_169, 3_346_717, 2_848_412),
    35_000_000: (6_801_028, 4_421_706, 3_833_680, 3_252_132),
    40_000_000: (7_756_042, 5_043_002, 4_372_512, 3_709_422),
    45_000_000: (8_711_057, 5_664_297, 4_911_345, 4_166_711),
    50_000_000: (9_666_072, 6_285_593, 5_450_177, 4_624_001),
}


# (capital, plazo) -> tasa anual de excepción. Espejo manual de
# cas_server/config.py's LOAN_TARIFF_RATE_EXCEPTIONS (no hay fuente compartida
# entre los dos procesos); test_tarifario.py compara ambos.
TASAS_EXCEPCION: dict[tuple[int, int], Decimal] = {
    (20_000_000, 6): Decimal("0.3810"),
    (25_000_000, 6): Decimal("0.3671"),
    (30_000_000, 6): Decimal("0.3578"),
    (35_000_000, 6): Decimal("0.3317"),
    (40_000_000, 6): Decimal("0.3268"),
    (45_000_000, 6): Decimal("0.3229"),
    (50_000_000, 6): Decimal("0.3198"),
}


def _capital_entero(capital: Decimal | str | int) -> int | None:
    try:
        capital_dec = Decimal(str(capital))
    except ArithmeticError:
        return None
    if not capital_dec.is_finite() or capital_dec != capital_dec.to_integral_value():
        return None
    return int(capital_dec)


def tasa_excepcion_tarifario(
    capital: Decimal | str | int, plazo_meses: int | None
) -> Decimal | None:
    """La tasa de excepción del tarifario para este capital y plazo exactos,
    o None si la celda usa la tasa normal del plazo."""
    entero = _capital_entero(capital)
    if entero is None or plazo_meses is None:
        return None
    return TASAS_EXCEPCION.get((entero, plazo_meses))


def montos_tarifario() -> tuple[int, ...]:
    """Los montos de la tabla, de menor a mayor."""
    return tuple(sorted(_TABLA))


def cuota_tarifario(capital: Decimal | str | int, plazo_meses: int) -> Decimal | None:
    """La cuota publicada para este capital y plazo, o None si no está en la tabla.

    Solo coincide un monto exacto (en guaraníes enteros) y uno de los cuatro
    plazos publicados; no hay interpolación.
    """
    entero = _capital_entero(capital)
    if entero is None:
        return None
    fila = _TABLA.get(entero)
    if fila is None or plazo_meses not in PLAZOS_TARIFARIO:
        return None
    return Decimal(fila[PLAZOS_TARIFARIO.index(plazo_meses)])
