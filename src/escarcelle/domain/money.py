"""Montants en centimes entiers (ADR-016) : analyse des saisies libres et affichage."""

import re

# Espaces (dont insécables et fines insécables, séparateurs de milliers en français)
# et symboles monétaires ignorés à l'analyse.
_NOISE = re.compile(r"[\s€$£]|EUR", re.IGNORECASE)  # \s couvre aussi \u00a0 et \u202f
_DIGITS = re.compile(r"^\d+$")


class AmountError(ValueError):
    """Saisie qui ne représente pas un montant."""


def parse_amount(text: str) -> int:
    """Convertit une saisie libre en centimes : « 23,40 », « 1 234.5 € », « 1.234,56 », « -12 ».

    Règles des séparateurs :
    - virgule et point présents : le dernier est le séparateur décimal ;
    - un seul type, présent une fois et suivi de 1 ou 2 chiffres : séparateur décimal ;
    - sinon (suivi de 3 chiffres, ou répété) : séparateur de milliers.
    """
    raw = _NOISE.sub("", text.strip())
    sign = 1
    if raw[:1] in ("-", "−"):
        sign, raw = -1, raw[1:]
    elif raw[:1] == "+":
        raw = raw[1:]
    if not raw:
        raise AmountError(f"montant vide : {text!r}")

    whole, cents = raw, ""
    if "," in raw and "." in raw:
        decimal_sep = "," if raw.rfind(",") > raw.rfind(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        whole, _, cents = raw.replace(thousands_sep, "").rpartition(decimal_sep)
    else:
        for sep in (",", "."):
            if sep in raw:
                parts = raw.split(sep)
                if len(parts) == 2 and 1 <= len(parts[1]) <= 2:
                    whole, cents = parts
                else:
                    whole = raw.replace(sep, "")
    if not whole:
        whole = "0"
    if not _DIGITS.match(whole) or (cents and not _DIGITS.match(cents)) or len(cents) > 2:
        raise AmountError(f"montant illisible : {text!r}")
    return sign * (int(whole) * 100 + int(cents.ljust(2, "0") or "0"))


def format_amount(cents: int, locale: str = "fr", currency: str = "EUR") -> str:
    """Affichage selon la langue : « 1 234,50 € » (fr) ou « €1,234.50 » (en)."""
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get(currency, currency)
    sign = "-" if cents < 0 else ""
    whole, rest = divmod(abs(cents), 100)
    if locale.startswith("fr"):
        grouped = f"{whole:,}".replace(",", "\u202f")  # espace fine insécable
        return f"{sign}{grouped},{rest:02d}\u00a0{symbol}"
    return f"{sign}{symbol}{whole:,}.{rest:02d}"
