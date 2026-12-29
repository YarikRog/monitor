"""Forward every error printed to the log to the admin's private chat."""
import queue
import re
import sys
import threading
import time

from admin_notifications import notify_admin

REPEAT_SECONDS = 600
_ERROR = re.compile(r"error|failed|flood ?wait|traceback|unavailable|disabled:", re.IGNORECASE)
# Expected while a deploy briefly runs two copies; our own notices must not loop.
_IGNORE = re.compile(
    r"^ADMIN |AuthKeyDuplicated|two different IP|\bConflict\b|\b409\b|^Subscriber bot disabled",
    re.IGNORECASE)
_TOKEN = re.compile(r"\d{6,}:[A-Za-z0-9_-]{30,}")

_queue = queue.Queue(maxsize=100)
_last_sent = {}


def report(line):
    line = _TOKEN.sub("[token]", line.strip())[:500]
    if not _ERROR.search(line) or _IGNORE.search(line):
        return
    # The same error with another message ID counts as a repeat.
    key = re.sub(r"\d+", "#", line)
    now = time.monotonic()
    if now - _last_sent.get(key, -REPEAT_SECONDS) < REPEAT_SECONDS:
        return
    _last_sent[key] = now
    try:
        _queue.put_nowait(f"⚠️ Помилка {time.strftime('%H:%M:%S', time.gmtime())} UTC\n{line}")
    except queue.Full:
        pass


def _worker():
    while True:
        text = _queue.get()
        # Keep trying: the network may be the very thing that failed.
        for _ in range(20):
            if notify_admin(text):
                break
            time.sleep(30)


class _Tee:
    def __init__(self, stream):
        self.stream = stream
        self.local = threading.local()

    def write(self, data):
        written = self.stream.write(data)
        *lines, self.local.rest = (getattr(self.local, "rest", "") + data).split("\n")
        for line in lines:
            report(line)
        return written

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _crashed(kind, value, trace):
    sys.__excepthook__(kind, value, trace)
    notify_admin(_TOKEN.sub("[token]", f"🔴 Бот впав: {kind.__name__}: {value}")[:500])


def install():
    sys.stdout = _Tee(sys.stdout)
    sys.stderr = _Tee(sys.stderr)
    sys.excepthook = _crashed
    threading.Thread(target=_worker, daemon=True).start()
