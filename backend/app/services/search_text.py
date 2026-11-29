"""Conservative Arabic normalization shared by SQL matching and snippet offsets."""
from sqlalchemy import func, literal_column

MAP_FROM = 'أإآٱى٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹'
MAP_TO = 'ااااي01234567890123456789'
REMOVE = 'ـ' + ''.join(chr(i) for first, last in ((0x0610, 0x061A), (0x064B, 0x065F), (0x0670, 0x0670), (0x06D6, 0x06ED)) for i in range(first, last + 1))
_TRANSLATION = str.maketrans(MAP_FROM, MAP_TO, REMOVE)


def normalize_text(value: str) -> str:
    return value.translate(_TRANSLATION).lower()


def normalized_offsets(value: str) -> tuple[str, list[int]]:
    parts, offsets = [], []
    for position, char in enumerate(value):
        normalized = normalize_text(char)
        parts.append(normalized)
        offsets.extend([position] * len(normalized))
    return ''.join(parts), offsets


def normalized_sql(column):
    # All SQL literals here are fixed application constants, NEVER query input.
    return func.lower(func.translate(func.translate(func.coalesce(column, literal_column("''")), literal_column("'" + MAP_FROM + "'"), literal_column("'" + MAP_TO + "'")), literal_column("'" + REMOVE + "'"), literal_column("''")))


def normalized_vector(column):
    return func.to_tsvector(literal_column("'simple'"), normalized_sql(column))
