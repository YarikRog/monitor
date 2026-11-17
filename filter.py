import csv, json, re, unicodedata
from pathlib import Path

BASE = Path(__file__).parent

def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").casefold().replace("ё", "е")
    s = s.replace("’", "'").replace("`", "'").replace("ʼ", "'")
    s = re.sub(r"\s+", " ", s)
    return s.strip()

# Список названий-омонимов, которые требуют осторожности
AMBIGUOUS_NAMES = {
    "долина", "стави", "погреби", "круглик", "слобода", "старе", 
    "червоне", "залізне", "оріхове", "горохове", "переселення", "лева"
}

def load_places(path=BASE/"places.csv"):
    items = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if row["status"] != "include":
                continue
            names = [row["name_uk"], row["name_ru"]]
            names += [x.strip() for x in row["aliases"].split(";") if x.strip()]
            for name in names:
                if name:
                    items.append((norm(name), row["name_uk"], row["type"]))
    return sorted(set(items), key=lambda x: len(x[0]), reverse=True)

def find_places(message: str, places=None):
    raw_text = message or ""
    text = norm(raw_text)
    found = []
    
    for alias, canonical, kind in (places or load_places()):
        pattern = rf"(?<![\w]){re.escape(alias)}(?![\w])"
        match = re.search(pattern, text, flags=re.UNICODE)
        if match:
            is_ambiguous = alias in AMBIGUOUS_NAMES
            if is_ambiguous:
                start_idx = match.start()
                orig_substr = raw_text[max(0, start_idx-15):min(len(raw_text), start_idx + len(alias) + 15)]
                has_capital = raw_text[start_idx].isupper()
                has_marker = any(marker in norm(orig_substr) for marker in ["с.", "село", "селище", "район", "біля", "напрям"])
                if not (has_capital or has_marker):
                    continue
            
            if canonical not in found:
                found.append(canonical)
    return found

def filter_message(message: str):
    found = find_places(message)
    return {"matched": bool(found), "places": found, "text": message}

if __name__ == "__main__":
    import sys
    msg = " ".join(sys.argv[1:])
    print(json.dumps(filter_message(msg), ensure_ascii=False, indent=2))
