"""Normalisation des libellés (commerçants, lignes de relevé) — ADR-038.

Même règle sur le serveur et dans l'app (vecteurs `normalize.json`) : sert aux règles
commerçant → ligne de budget, au rapprochement des relevés et à la recherche.
"""

import re
import unicodedata

_PREFIX = re.compile(
    r"^(?:(?:facture\s+)?carte(?:\s+\w)?\s+du\s+\d{4,8}|cb|carte|paiement(?:\s+par\s+carte)?|prlv(?:\s+sepa)?"
    r"|prelevement(?:\s+sepa)?|vir(?:\s+sepa)?(?:\s+(?:recu|emis|inst))?|virement(?:\s+(?:recu|emis|sepa))?"
    r"|achat(?:\s+cb)?|retrait(?:\s+dab)?)\s+"
)
_DATES = re.compile(r"\b\d{1,2}[/.]\d{1,2}(?:[/.]\d{2,4})?\b")
_NON_LETTERS = re.compile(r"[^a-z ]+")
_MASKED = re.compile(r"\bx{2,}\b")
_SPACES = re.compile(r"\s+")


def normalize_label(text: str) -> str:
    """« CB CARREFOUR MARKET 12/11 4974XXXX1234 » → « carrefour market »."""
    ascii_text = unicodedata.normalize("NFD", text.lower())
    ascii_text = "".join(c for c in ascii_text if unicodedata.category(c) != "Mn")
    previous = None
    # Préfixes cumulés : « PRLV SEPA … », « FACTURE CARTE DU 121126 … ».
    while previous != ascii_text:
        previous = ascii_text
        ascii_text = _PREFIX.sub("", ascii_text.strip())
    ascii_text = _DATES.sub(" ", ascii_text)
    ascii_text = _NON_LETTERS.sub(" ", ascii_text)
    ascii_text = _MASKED.sub(" ", ascii_text)
    return _SPACES.sub(" ", ascii_text).strip()
