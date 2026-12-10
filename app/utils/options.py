import re
import unicodedata

ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)
BENGALI_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
BENGALI_LABELS = {
    "ক": "A",
    "খ": "B",
    "গ": "C",
    "ঘ": "D",
    "ঙ": "E",
    "চ": "F",
    "ছ": "G",
    "জ": "H",
    "ঝ": "I",
    "ঞ": "J",
}
OPTION_LETTERS = set("ABCDEFGHIJ")
LABEL_WORDS = {"শাখা", "সেট", "SECTION", "SEC", "SET"}
TRANSLITERATED_LABELS = {
    "KA": "A",
    "KHA": "B",
    "GA": "C",
    "GHA": "D",
    "NGA": "E",
    "CA": "F",
    "CHA": "F",
    "CHHA": "G",
    "JA": "H",
    "JHA": "I",
    "NYA": "J",
}
ANSWER_WORDS = {"OPTION", "OPT", "ANS", "ANSWER", "উত্তর", "অপশন"}
ANSWER_TRANSLITERATIONS = {"KO": "A", "KHO": "B", "GO": "C", "GHO": "D"}
_PUNCTUATION = r"""[\s()\[\]{}.,:;|\-–—_/'"।]+"""


def normalize_option_label(value, *, for_answer: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    form = "NFKC" if for_answer else "NFC"
    text = unicodedata.normalize(form, value).translate(ZERO_WIDTH)
    text = re.sub(_PUNCTUATION, " ", text)
    skipped = LABEL_WORDS | ANSWER_WORDS if for_answer else LABEL_WORDS
    tokens = [token for token in text.split() if token.upper() not in skipped]
    if len(tokens) != 1:
        return None
    label = tokens[0].rstrip("\u09cd")
    label = BENGALI_LABELS.get(label, label.upper())
    label = TRANSLITERATED_LABELS.get(label, label)
    if for_answer:
        label = ANSWER_TRANSLITERATIONS.get(label, label)
    return label if label in OPTION_LETTERS else None


def _numbered_option(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = (
        unicodedata.normalize("NFKC", value)
        .translate(ZERO_WIDTH)
        .translate(BENGALI_DIGITS)
    )
    text = re.sub(_PUNCTUATION, " ", text).strip()
    if text.isascii() and text.isdigit() and 1 <= int(text) <= 10:
        return chr(64 + int(text))
    return None


def normalize_options(values, *, for_answer: bool = False) -> tuple[list[str], bool]:
    letters: set[str] = set()
    bad = False
    for value in values or []:
        letter = normalize_option_label(value, for_answer=for_answer)
        if for_answer and letter is None:
            letter = _numbered_option(value)
        if letter is None:
            bad = True
        else:
            letters.add(letter)
    return sorted(letters), bad
