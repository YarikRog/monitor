import csv
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PLACES_PATH = BASE_DIR / "places.csv"

# Общие слова и распространённые топонимы: требуют географического контекста.
AMBIGUOUS_NAMES = {
    "долина", "стави", "погреби", "круглик", "слобода", "слобідка",
    "слободка", "старе", "червоне", "залізне", "оріхове", "горохове",
    "переселення", "лева",
}

GEO_CONTEXT_MARKERS = (
    "с.", "село", "селище", "місто", "район", "біля", "поблизу",
    "напрям", "у напрямку", "в напрямку", "в районі", "у районі",
)


def norm(value: str) -> str:
    """Normalize Unicode, apostrophes, case and whitespace for matching."""
    value = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    value = value.replace("’", "'").replace("`", "'").replace("ʼ", "'")
    value = re.sub(r"\s+", " ", value)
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

        for row in reader:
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
                    items.add((alias, canonical))

    return tuple(sorted(items, key=lambda item: len(item[0]), reverse=True))



# Forms that also mean Ukrainian people; require an explicit geographical phrase.
UKRAINKA_AMBIGUOUS = {
    "українки", "украинки", "українці", "украинке",
    "українку", "украинку", "українкою", "украинкой",
}
UKRAINKA_PREPOSITIONS = {
    "українки": r"(?:біля|коло|поблизу|до|від|з|із|зі|навколо|довкола)",
    "украинки": r"(?:возле|около|вблизи|до|от|из|с|со)",
    "українці": r"(?:в|у|на|по)",
    "украинке": r"(?:в|на|по)",
    "українку": r"(?:на|в|у|через)",
    "украинку": r"(?:на|в|через)",
    "українкою": r"(?:над|перед|за|під|між)",
    "украинкой": r"(?:над|перед|за|под|между)",
}
UKRAINKA_GEO_PHRASE = re.compile(
    r"(?:міст[оаі]|город[ае]?|н\\.?\\s*п\\.?|район[іе]?|"
    r"напрям(?:ку|ок)?|направлени[июе]|курс(?:ом)?|летить|летит|"
    r"бпла|бплa|шахед(?:и|ів|ов)?|дрон(?:и|ів|ов)?|вибух(?:и|ів)?|взрыв(?:ы|ов)?)",
    re.UNICODE,
)


def ukrainka_is_geographical(text, match, alias):
    """Disambiguate grammatical forms that can refer to people, not the town."""
    before = text[max(0, match.start() - 70):match.start()]
    after = text[match.end():match.end() + 50]
    preposition = UKRAINKA_PREPOSITIONS.get(alias)
    if preposition and re.search(r"(?:^|[^\\w])(?:" + preposition + r")\\s+$", before):
        return True
    # Explicit 'city of ...' is geographic even without a preposition.
    if re.search(r"(?:^|[^\\w])(?:місто|міста|город|города|м\\.)\\s+$", before):
        return True
    # A direction/flight context is meaningful only if close to the name.
    # Do not let unrelated mentions elsewhere in a long article trigger alerts.
    near = before[-35:] + " " + after[:35]
    return bool(UKRAINKA_GEO_PHRASE.search(near) and
                re.search(r"(?:^|[^\\w])(?:напрям(?:ку|ок)?|направлени[июе]|курс(?:ом)?|летить|летит|бпла|шахед|дрон|вибух|взрыв)", near))



def find_places(message: str, places=None):
    """Return unique canonical Ukrainian place names found in a message."""
    text = norm(message)
    if not text:
        return []

    place_entries = load_places() if places is None else places
    found = []

    for alias, canonical in place_entries:
        pattern = rf"(?<![\w]){re.escape(alias)}(?![\w])"
        match = re.search(pattern, text, flags=re.UNICODE)
        if not match:
            continue

        if canonical == "Українка" and alias in UKRAINKA_AMBIGUOUS:
            if not ukrainka_is_geographical(text, match, alias):
                continue

        if alias in AMBIGUOUS_NAMES:
            context = text[max(0, match.start() - 24):min(len(text), match.end() + 24)]
            if not any(marker in context for marker in GEO_CONTEXT_MARKERS):
                continue

        if canonical not in found:
            found.append(canonical)

    return found



# Conservative: a regional label only scopes its own section.
_FOREIGN = set("миколаївщина|николаевщина|одещина|одесщина|харківщина|харьковщина|дніпропетровщина|днепропетровщина|херсонщина|сумщина|чернігівщина|черниговщина|полтавщина|черкащина|житомирщина|вінниччина|кіровоградщина|львівщина|львовщина|рівненщина|тернопільщина|хмельниччина|закарпаття|донеччина|луганщина|буковина|волинь|крим|крым".split("|"))
_LOCAL = set("київщина|киевщина".split("|"))
_REGION_RE = re.compile(r"(?<!\w)(" + "|".join(re.escape(x) for x in sorted(_FOREIGN | _LOCAL, key=len, reverse=True)) + r")\s*[:：]", re.I)


def find_places_with_region_guard(message: str):
    text = norm(message)
    headers = list(_REGION_RE.finditer(text))
    if not headers:
        return find_places(message)
    sections = [(None, text[:headers[0].start()])]
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        sections.append((header.group(1), text[header.end():end]))
    found = []
    for region, section in sections:
        if region in _FOREIGN:
            continue
        for place in find_places(section):
            if place not in found:
                found.append(place)
    return found


def filter_message(message: str):
    places = find_places_with_region_guard(message)
    return {"matched": bool(places), "places": places, "text": message or ""}
