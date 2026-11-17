import csv
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PLACES_PATH = BASE_DIR / "places.csv"

# Общие слова и распространённые топонимы. Для них нужно дополнительное
# указание на географический контекст, иначе слишком много ложных совпадений.
AMBIGUOUS_NAMES = {
    "долина",
    "стави",
    "погреби",
    "круглик",
    "слобода",
    "слобідка",
    "слободка",
    "старе",
    "червоне",
    "залізне",
    "оріхове",
    "горохове",
    "переселення",
    "лева",
}

GEO_CONTEXT_MARKERS = (
    "с.",
    "село",
    "селище",
    "місто",
    "район",
    "біля",
    "поблизу",
    "напрям",
    "у напрямку",
    "в напрямку",
    "в районі",
    "у районі",
)


def norm(value: str) -> str:
    """Normalize Unicode, apostrophes, case and whitespace for matching."""
    value = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    value = value.replace("’", "'").replace("`", "'").replace("ʼ", "'")
    value = re.sub(r"\\s+", " ", value)
    return value.strip()


@lru_cache(maxsize=1)
def load_places():
    """Load included place names and aliases once per process."""
    if not PLACES_PATH.exists():
        raise FileNotFoundError(f"Не найден файл географической базы: {PLACES_PATH}")

    items = set()
    with PLACES_PATH.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        required = {"name_uk", "name_ru", "aliases", "status"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError(
                "В places.csv отсутствуют обязательные колонки: "
                + ", ".join(sorted(required))
            )

        for line_number, row in enumerate(reader, start=2):
            if (row.get("status") or "").strip().casefold() != "include":
                continue

            canonical = (row.get("name_uk") or "").strip()
            if not canonical:
                continue

            names = [row.get("name_uk", ""), row.get("name_ru", "")]
            names.extend((row.get("aliases") or "").split(";"))
            for name in names:
                alias = norm(name)
                if alias:
                    items.add((alias, canonical, (row.get("type") or "").strip()))

    return tuple(sorted(items, key=lambda item: len(item[0]), reverse=True))


def find_places(message: str, places=None):
    """Return unique canonical Ukrainian place names found in a message."""
    text = norm(message)
    if not text:
        return []

    place_entries = load_places() if places is None else places
    found = []

    for alias, canonical, _kind in place_entries:
        pattern = rf"(?<![\\w]){re.escape(alias)}(?![\\w])"
        match = re.search(pattern, text, flags=re.UNICODE)
        if not match:
            continue

        # Avoid treating generic words as locations unless the surrounding
        # text explicitly signals a place/area/direction.
        if alias in AMBIGUOUS_NAMES:
            start = max(0, match.start() - 24)
            end = min(len(text), match.end() + 24)
            context = text[start:end]
            if not any(marker in context for marker in GEO_CONTEXT_MARKERS):
                continue

        if canonical not in found:
            found.append(canonical)

    return found


def filter_message(message: str):
    places = find_places(message)
    return {"matched": bool(places), "places": places, "text": message or ""}
