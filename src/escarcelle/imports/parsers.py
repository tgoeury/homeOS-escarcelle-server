"""Lecture des relevés : OFX, QIF, CSV, PDF texte (ADR-011, ADR-042).

Chaque analyseur produit des `RawLine` : date, libellé, montant signé en centimes (débit
négatif, crédit positif) et, si la banque le fournit, son identifiant de transaction.
"""

import csv
import io
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from escarcelle.domain.money import AmountError, parse_amount


@dataclass(frozen=True)
class RawLine:
    day: date
    label: str
    amount: int  # centimes, signé
    bank_ref: str | None = None


class StatementError(ValueError):
    """Fichier illisible ou d'un format non reconnu."""


def _decode(content: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise StatementError("encodage inconnu")


def _date(text: str) -> date | None:
    """« 24/11/2026 », « 24-11-26 », « 2026-11-24 », « 20261124 »."""
    t = text.strip()
    if (m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2}).*", t)) or (
        m := re.fullmatch(r"(\d{4})(\d{2})(\d{2})(?:\d{6})?(?:\.\d+)?(?:\[.*\])?", t)
    ):
        y, mo, d = map(int, m.groups())
    elif m := re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-'](\d{2,4})", t):
        d, mo, y = map(int, m.groups())
        y += 2000 if y < 100 else 0
    else:
        return None
    try:
        return date(y, mo, d)
    except ValueError:
        return None


# « ACHAT CB BORNERY 07.12.26 », « CB PIZZERIA 22/11 » ; pas « 4974XXXX1234 » ni « 12/2026 ».
_LABEL_DATE = re.compile(r"(?<![\d/.])(\d{1,2})[./](\d{1,2})(?:[./](\d{4}|\d{2}))?(?![\d/.])")
CARD_DELAY_DAYS = 10


def purchase_day(label: str, posted: date) -> date | None:
    """Date d'achat d'un paiement par carte, lue dans le libellé de la ligne.

    La banque date la ligne du jour du débit, un à cinq jours après l'achat (week-end,
    jour férié) ; l'opération saisie à la main porte, elle, la date d'achat. La dernière date
    du libellé qui précède le débit de 0 à `CARD_DELAY_DAYS` jours est retenue ; sans année,
    c'est celle du débit (ou la précédente, en janvier).
    """
    for m in reversed(list(_LABEL_DATE.finditer(label))):
        d, mo, y = m.groups()
        year = (int(y) + (2000 if len(y) == 2 else 0)) if y else posted.year
        for candidate_year in (year, year - 1) if not y else (year,):
            try:
                day = date(candidate_year, int(mo), int(d))
            except ValueError:
                continue
            if 0 <= (posted - day).days <= CARD_DELAY_DAYS:
                return day
    return None


def _amount(text: str) -> int:
    try:
        return parse_amount(text)
    except AmountError as exc:
        raise StatementError(f"montant illisible : {text!r}") from exc


# ── OFX ──────────────────────────────────────────────────────────────────────────────────
_OFX_FIELD = re.compile(r"<(\w+)>([^<\r\n]*)")


def parse_ofx(content: bytes) -> list[RawLine]:
    """OFX 1 (SGML, balises non fermées) ou 2 (XML) : les blocs <STMTTRN>."""
    text = _decode(content)
    blocks = re.findall(
        r"<STMTTRN>(.*?)(?:</STMTTRN>|(?=<STMTTRN>)|</BANKTRANLIST>)", text, re.S | re.I
    )
    lines = []
    for block in blocks:
        fields = {k.upper(): v.strip() for k, v in _OFX_FIELD.findall(block)}
        day = _date(fields.get("DTPOSTED", "")[:8])
        if day is None or "TRNAMT" not in fields:
            continue
        label = fields.get("NAME", "") + (
            f" {fields['MEMO']}"
            if fields.get("MEMO") and fields.get("MEMO") != fields.get("NAME")
            else ""
        )
        lines.append(
            RawLine(
                day, label.strip() or "?", _amount(fields["TRNAMT"]), fields.get("FITID") or None
            )
        )
    if not lines and "<OFX>" not in text.upper():
        raise StatementError("fichier OFX sans opérations")
    return lines


# ── QIF ──────────────────────────────────────────────────────────────────────────────────
def parse_qif(content: bytes) -> list[RawLine]:
    """QIF : un enregistrement par bloc terminé par « ^ » ; dates au format français."""
    lines: list[RawLine] = []
    current: dict[str, str] = {}
    for raw in _decode(content).splitlines():
        if not raw:
            continue
        code, value = raw[0], raw[1:].strip()
        if code == "^":
            day = _date(current.get("D", ""))
            if day and "T" in current:
                label = current.get("P", "") + (f" {current['M']}" if current.get("M") else "")
                lines.append(
                    RawLine(
                        day, label.strip() or "?", _amount(current["T"]), current.get("N") or None
                    )
                )
            current = {}
        elif code in "DTPMN":
            current[code] = value
    return lines


# ── CSV ──────────────────────────────────────────────────────────────────────────────────
_HEADERS = {
    "date": (
        "date operation",
        "date d'operation",
        "date de l'operation",
        "date",
        "date comptable",
        "booking date",
    ),
    "label": (
        "libelle",
        "libellé",
        "libelle operation",
        "description",
        "detail",
        "label",
        "intitule",
        "nature de l'operation",
    ),
    "amount": ("montant", "amount", "montant (eur)", "montant eur"),
    "debit": ("debit", "débit", "debit euros", "débit euros", "debit (eur)"),
    "credit": ("credit", "crédit", "credit euros", "crédit euros", "credit (eur)"),
}


def _norm_header(text: str) -> str:
    import unicodedata

    t = unicodedata.normalize("NFD", text.strip().lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn").strip(' "')


def _column(headers: list[str], kind: str) -> int | None:
    names = [_norm_header(x) for x in _HEADERS[kind]]
    for exact in (True, False):
        for i, h in enumerate(headers):
            if (h in names) if exact else any(h.startswith(n) for n in names):
                return i
    return None


def _cell(row: list[str], i: int | None) -> str:
    return row[i].strip() if i is not None and i < len(row) else ""


def parse_csv(content: bytes) -> list[RawLine]:
    """CSV des banques : séparateur, encodage, ligne d'en-tête et colonnes détectés.

    Montant unique signé, ou colonnes Débit / Crédit. Les lignes d'en-tête (solde, compte…)
    qui précèdent le tableau sont ignorées.
    """
    text = _decode(content)
    sample = "\n".join(text.splitlines()[:30])
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        delimiter = ";"
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    header_at = next(
        (
            i
            for i, row in enumerate(rows[:40])
            if _column([_norm_header(c) for c in row], "date") is not None
            and _column([_norm_header(c) for c in row], "label") is not None
        ),
        None,
    )
    if header_at is None:
        raise StatementError("en-tête du tableau introuvable (colonnes date et libellé)")
    headers = [_norm_header(c) for c in rows[header_at]]
    c_date, c_label = _column(headers, "date"), _column(headers, "label")
    c_amount, c_debit, c_credit = (
        _column(headers, "amount"),
        _column(headers, "debit"),
        _column(headers, "credit"),
    )
    if c_amount is None and c_debit is None and c_credit is None:
        raise StatementError("colonne de montant introuvable")
    lines = []
    for row in rows[header_at + 1 :]:
        if len(row) <= max(x for x in (c_date, c_label) if x is not None):
            continue
        day = _date(row[c_date])  # type: ignore[index]
        if day is None:
            continue

        if c_amount is not None and _cell(row, c_amount):
            amount = _amount(_cell(row, c_amount))
        else:
            debit, credit = _cell(row, c_debit), _cell(row, c_credit)
            amount = -abs(_amount(debit)) if debit else abs(_amount(credit)) if credit else 0
        if amount:
            lines.append(RawLine(day, " ".join(_cell(row, c_label).split()), amount))
    return lines


# ── PDF ──────────────────────────────────────────────────────────────────────────────────
_NUM = r"\d{1,3}(?:[ .\u00a0\u202f]\d{3})*,\d{2}"
_PDF_LINE = re.compile(
    r"^(?P<date>\d{2}[/.]\d{2}(?:[/.]\d{2,4})?)\s+(?:\d{2}[/.]\d{2}(?:[/.]\d{2,4})?\s+)?"
    rf"(?P<label>.+?)\s+(?P<amount>-?{_NUM})(?:\s+(?P<amount2>{_NUM}))?\s*$"
)
_CREDIT_HINTS = (
    "vir recu",
    "virement recu",
    "vir sepa recu",
    "remise",
    "rembt",
    "remboursement",
    "salaire",
    "avoir",
    "virement de",
    "vir inst recu",
)


def parse_pdf_generic(content: bytes, year_hint: int | None = None) -> list[RawLine]:
    """Analyseur PDF générique, en attendant un analyseur propre à la banque (question O-8).

    Repère les lignes « date … libellé … montant » du texte du PDF. Le sens (débit / crédit)
    se lit dans la colonne quand la ligne a deux montants, sinon il est déduit du libellé :
    à vérifier à la revue.
    """
    import pdfplumber

    lines: list[RawLine] = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    year = year_hint or date.today().year
    for raw in text.splitlines():
        m = _PDF_LINE.match(raw.strip())
        if not m:
            continue
        d = m.group("date")
        day = _date(d if d.count("/") + d.count(".") == 2 else f"{d}/{year}")
        if day is None:
            continue
        label = m.group("label").strip()
        amount = _amount(m.group("amount"))
        if m.group("amount2"):  # deux colonnes : débit puis crédit, la vide manque
            amount = -abs(amount)
        elif amount > 0 and not any(h in label.lower() for h in _CREDIT_HINTS):
            amount = -amount
        lines.append(RawLine(day, label, amount))
    return lines


PARSERS: dict[str, Callable[[bytes], list[RawLine]]] = {
    "ofx": parse_ofx,
    "qif": parse_qif,
    "csv": parse_csv,
    "pdf": parse_pdf_generic,
}


def detect(filename: str, content: bytes) -> str:
    head = content[:2048].lstrip()
    if head.startswith(b"%PDF"):
        return "pdf"
    upper = head.upper()
    if b"OFXHEADER" in upper or b"<OFX>" in upper or b"<?OFX" in upper:
        return "ofx"
    if head.startswith(b"!Type:") or head.startswith(b"!TYPE:"):
        return "qif"
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext in PARSERS:
        return ext
    return "csv"


def parse(filename: str, content: bytes) -> tuple[str, list[RawLine]]:
    fmt = detect(filename, content)
    try:
        return fmt, PARSERS[fmt](content)
    except StatementError:
        raise
    except Exception as exc:  # fichier corrompu : message lisible plutôt qu'une erreur 500
        raise StatementError(f"fichier {fmt.upper()} illisible : {exc}") from exc
