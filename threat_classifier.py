"""Conservative Ukrainian/Russian monitoring-message classification.

Only confident, single-situation reports are eligible for 120s suppression.
Unknown, multi-event and changed-situation reports are always delivered.
"""
import re
import unicodedata

WINDOW_SECONDS = 120

EVENT_PATTERNS = (
    ("all_clear", r"\\b(?:відбій|отбой|скасування\\s+тривоги|отмена\\s+тревоги)\\b"),
    ("air_alert", r"\\b(?:повітрян\\w*\\s+тривог\\w*|воздушн\\w*\\s+тревог\\w*|тривога|тревога)\\b"),
    ("impact", r"\\b(?:приліт\\w*|прилет\\w*|влучанн\\w*|попадан\\w*|ураженн\\w*|падінн\\w*|падени\\w*|збит\\w*|сбит\\w*)\\b"),
    ("explosion", r"\\b(?:вибух\\w*|взрыв\\w*|детонаці\\w*|детонаци\\w*)\\b"),
    ("air_defense", r"\\b(?:ппо|пво|протиповітрян\\w*|противовоздушн\\w*|зеніт\\w*|зенит\\w*)\\b"),
    ("launch", r"\\b(?:пуск\\w*|запуск\\w*|старт\\w*|зліт\\w*|взлет\\w*|виліт\\w*|вылет\\w*)\\b"),
    ("ballistic", r"\\b(?:балістик\\w*|баллистик\\w*|кинджал\\w*|кінджал\\w*|іскандер\\w*|искандер\\w*|аеробалістич\\w*|аэробаллистич\\w*)\\b"),
    ("cruise_missile", r"\\b(?:крилат\\w*\\s+ракет\\w*|крылат\\w*\\s+ракет\\w*|калібр\\w*|калибр\\w*|х[- ]?101|х[- ]?555|х[- ]?59|х[- ]?69)\\b"),
    ("missile", r"\\b(?:ракет\\w*|ракета|ракетна\\s+небезпека|ракетная\\s+опасность)\\b"),
    ("guided_bomb", r"\\b(?:каб|фаб|керован\\w*\\s+авіабомб\\w*|управляем\\w*\\s+авиабомб\\w*|авіабомб\\w*|авиабомб\\w*)\\b"),
    ("recon_drone", r"\\b(?:розвід\\w*\\s+(?:бпла|дрон\\w*)|развед\\w*\\s+(?:бпла|дрон\\w*)|орлан|суперкам|supercam|zala)\\b"),
    ("fpv_drone", r"\\b(?:fpv|фпв)\\b"),
    ("attack_drone", r"\\b(?:шахед\\w*|shahed\\w*|герань\\w*|ударн\\w*\\s+(?:бпла|дрон\\w*)|камікадзе|камикадзе)\\b"),
    ("drone", r"\\b(?:бпла|бпілотник\\w*|безпілотник\\w*|беспилотник\\w*|дрон\\w*|мопед\\w*)\\b"),
    ("aviation", r"\\b(?:авіаці\\w*|авиаци\\w*|літак\\w*|самол[её]т\\w*|вертол[её]т\\w*|гелікоптер\\w*|миг[- ]?31|міг[- ]?31|ту[- ]?95|ту[- ]?160)\\b"),
    ("artillery", r"\\b(?:артилері\\w*|артиллери\\w*|обстріл\\w*|обстрел\\w*|рсзв|рсзо|град\\w*|смерч\\w*|ураган\\w*|міномет\\w*|миномет\\w*)\\b"),
    ("ground_threat", r"\\b(?:дрг|диверс\\w*|стрілян\\w*|стрельб\\w*|стрілецьк\\w*|стрелков\\w*)\\b"),
)

POSITION_PATTERNS = (
    ("overhead", r"\\b(?:над|прямо\\s+над|безпосередньо\\s+над)\\b"),
    ("approaching", r"\\b(?:на\\s+підльоті|на\\s+подлете|підліта\\w*|подлета\\w*|наближа\\w*|приближа\\w*)\\b"),
    ("departing", r"\\b(?:віддаля\\w*|удаля\\w*|відход\\w*|уход\\w*|минув|мимо|пролетів|пролетел)\\b"),
    ("towards", r"\\b(?:напрям\\w*|направлени\\w*|курс\\w*|руха\\w*\\s+на|движ\\w*\\s+на|летить\\s+на|летит\\s+на)\\b"),
    ("nearby", r"\\b(?:біля|поблизу|поруч|неподалік|около|возле|рядом|поблизости|в\\s+районі|в\\s+районе)\\b"),
    ("located", r"\\b(?:в|у|на|по)\\b"),
)

# New quantity, additional object, change of course/status, or explicit updates:
# always deliver, rather than risk hiding a significant development.
CHANGE_PATTERN = re.compile(
    r"\\b(?:ще|ещ[её]|додатков\\w*|дополнительн\\w*|нов\\w*|інш\\w*|друг\\w*|"
    r"змін\\w*|измен\\w*|розверн\\w*|разверн\\w*|поверн\\w*|"
    r"повторн\\w*|знову|снова|декілька|несколько|груп\\w*|"
    r"два|дві|три|чотири|п'ять|пять|2|3|4|5)\\b", re.UNICODE
)


def classify_alert(message_text):
    """Return a conservative deduplication class or None (deliver without cooldown)."""
    text = unicodedata.normalize("NFKC", message_text or "").casefold().replace("’", "'")
    if not text.strip() or CHANGE_PATTERN.search(text):
        return None

    events = [name for name, pattern in EVENT_PATTERNS if re.search(pattern, text)]
    # Never suppress alarm transitions, impacts, explosions, launches, PПО, etc.
    urgent = {"all_clear", "air_alert", "impact", "explosion", "air_defense", "launch"}
    if urgent.intersection(events):
        return None
    # More than one distinct threat class may mean new information.
    if len(events) != 1:
        # Recognize a simple place-only ping separately, but not descriptive prose.
        if not events and len(re.findall(r"[^\\W_]+", text)) <= 3:
            return "place_ping"
        return None

    positions = [name for name, pattern in POSITION_PATTERNS if re.search(pattern, text)]
    # Conflicting movement cues are ambiguous, never suppress.
    if len(positions) != 1:
        return None
    return events[0] + ":" + positions[0]
