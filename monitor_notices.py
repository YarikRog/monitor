"""Private status notices only; no retries or changes to public alert routing."""
import asyncio
import re
from time import monotonic

MAX_POST_AGE_SECONDS = 300


def source_label(value):
    value = " ".join(str(value).split())[:100]
    public_link = re.fullmatch(r"https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)(?:/\d+)?/?", value)
    if public_link and public_link.group(1).lower() != "joinchat":
        return "@" + public_link.group(1)
    if "://" in value or value.startswith("+") or "joinchat" in value.lower():
        return "налаштоване приватне джерело"
    return value or "невідоме джерело"


def elapsed_text(seconds):
    seconds = max(0, int(seconds))
    minutes, remainder = divmod(seconds, 60)
    if not minutes:
        return f"{remainder} с"
    return f"{minutes} хв {remainder} с" if remainder else f"{minutes} хв"


class MonitorNotices:
    def __init__(self, notify, clock=monotonic):
        self.notify = notify
        self.clock = clock
        self.sources = {}
        self.posts = {}
        self.queue = asyncio.Queue(maxsize=128)

    def emit(self, text):
        try:
            self.queue.put_nowait(f"Монітор: {text}")
        except asyncio.QueueFull:
            print("ADMIN STATUS NOTICE queue full", flush=True)

    async def run(self):
        while True:
            text = await self.queue.get()
            try:
                await asyncio.to_thread(self.notify, text)
            except Exception as exc:
                print(f"ADMIN STATUS NOTICE error: {type(exc).__name__}", flush=True)
            finally:
                self.queue.task_done()

    def source_failed(self, source, stage, error, label=None):
        key = (source, stage)
        if key in self.sources:
            return
        self.sources[key] = self.clock()
        label = source_label(label or source)
        what = (f"не вдалося прочитати джерело {label}" if stage == "read" else
                f"не вдалося перевірити або зберегти стан джерела {label} у базі")
        self.emit(f"⚠️ {what} ({type(error).__name__}).")

    def source_ok(self, source, stage):
        started = self.sources.pop((source, stage), None)
        if started is None:
            return
        label = source_label(source)
        elapsed = elapsed_text(self.clock() - started)
        what = "читання відновлено" if stage == "read" else "стан у базі знову доступний"
        self.emit(f"✅ Джерело {label}: {what} після збою тривалістю {elapsed}.")

    def pending(self, key):
        return key in self.posts

    def send_failed(self, key, label, error):
        if key in self.posts:
            return
        if len(self.posts) >= 512:
            self.posts.pop(next(iter(self.posts)))
        self.posts[key] = (label, self.clock())
        self.emit(
            f"⚠️ Допис із {label} прочитано, але підтвердження надсилання "
            f"в канал не отримано ({type(error).__name__})."
        )

    def send_ok(self, key, age_seconds):
        pending = self.posts.pop(key, None)
        if pending is None:
            return
        label, started = pending
        if age_seconds is not None:
            timing = f"через {elapsed_text(age_seconds)} після публікації в джерелі"
        else:
            timing = f"через {elapsed_text(self.clock() - started)} після першої помилки"
        self.emit(f"✅ Допис із {label} успішно надіслано {timing}.")

    def expired(self, key, age_seconds):
        pending = self.posts.pop(key, None)
        if pending is None:
            return
        label, _ = pending
        self.emit(
            f"⏭ Повторне надсилання допису із {label} пропущено: "
            f"з моменту публікації минуло {elapsed_text(age_seconds)}. "
            "Підтвердження попередньої спроби немає."
        )
