import asyncio
import base64
import gzip
import json
import logging
import os
import re
import shutil
import sys
import urllib.request
from collections import deque
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("house_chat")

APP_DIR = Path(__file__).resolve().parent
OPTIONS_PATH = Path(os.environ.get("OPTIONS_PATH", "/data/options.json"))
CONFIG_DIR = OPTIONS_PATH.parent
DRY_RUN = os.environ.get("DRY_RUN") == "1"
SESSION_NAME = "main.db"

TOPIC_MESSAGE = "house_chat/message"
TOPIC_LAST = "house_chat/last"
TOPIC_ALERT = "house_chat/alert"
TOPIC_STATUS = "house_chat/status"

NOT_LETTER = r"(?<![а-яa-z0-9])"
MONTHS = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "июн": 6,
          "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12}
MONTH_RE = re.compile(r"(?<!\d)(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?\s+(январ[яе]|феврал[яе]|марта|апрел[яе]|мая|июн[яе]|"
                      r"июл[яе]|августа|сентябр[яе]|октябр[яе]|ноябр[яе]|декабр[яе])")
NUM_DATE_RE = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?(?!\d)")
TIME_RE = re.compile(r"(?<![а-я])с\s*(\d{1,2})(?:[:.](\d{2}))?\s*(?:ч\.?|час[а-я]*)?\s*(?:до|[-–])\s*"
                     r"(?:(\d{1,2})(?:[:.](\d{2}))?|устранени)")
ENTRANCE_RE = re.compile(r"(?<!\d)((?:\d{1,3}\s*(?:,|и|-)\s*)*\d{1,3})\s*-?\s*(?:й|ой|ом|м|ем)?\s*"
                         r"(?:подъезд|подьезд|под\.|п(?![а-я]))")
ORDINAL_RE = re.compile(r"(перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят)[а-я]*\s+(?:подъезд|подьезд)")
ORDINALS = {"перв": 1, "втор": 2, "трет": 3, "четверт": 4, "пят": 5,
            "шест": 6, "седьм": 7, "восьм": 8, "девят": 9, "десят": 10}
APT_RE = re.compile(r"(?<![а-я])(?:кв\.?|квартир[а-я]*)\s*(?:№\s*)?((?:\d{1,4}\s*(?:[.,]|и)\s*)*\d{1,4})(?!\d)")
APT_BEFORE_RE = re.compile(r"(?<!\d)(\d{1,4})\s*(?:-?\s*я\s*)?(?:кв\.?(?![а-я])|квартир)")


def norm(s: str) -> str:
    return s.lower().replace("ё", "е")


def stems(words: list[str]) -> re.Pattern:
    return re.compile(NOT_LETTER + "(?:" + "|".join(re.escape(norm(w)) for w in words) + ")")


def numbers(group: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", group)]


class Rules:
    def __init__(self, rules: dict, opts: dict):
        self.danger = stems(rules["danger_words"])
        self.problem = stems(rules["problem_words"])
        self.ok = stems(rules["ok_words"])
        self.agree = stems(rules["agreement_words"])
        self.outage_words = stems(rules["outage_words"])
        self.cancel_words = stems(rules["cancel_words"])
        self.topics = {name: stems(words) for name, words in rules["topics"].items()}
        mass = rules["mass_issue"]
        self.threshold = int(mass["threshold"])
        self.window = timedelta(minutes=int(mass["window_minutes"]))
        self.cooldown = timedelta(minutes=int(mass["cooldown_minutes"]))
        self.context = timedelta(minutes=int(mass.get("context_minutes", 180)))
        self.danger_window = timedelta(minutes=int(rules.get("danger_window_minutes", 60)))
        self.danger_until: datetime | None = None
        self.announcers = {int(a) for a in opts["announcer_ids"]}
        self.entrance = int(opts["entrance"])
        self.apartment = int(opts["apartment"])
        self.max_entrance = int(opts.get("max_entrance", 10))
        self.tz = ZoneInfo(opts["timezone"])
        self.recent: dict[str, deque] = {}
        self.alerted: dict[str, datetime] = {}
        self.last_topics: tuple[list[str], datetime] | None = None

    def topic_names(self, t: str) -> list[str]:
        return [name for name, rx in self.topics.items() if rx.search(t)]

    def entrances(self, t: str) -> list[int]:
        found = set()
        for m in ENTRANCE_RE.finditer(t):
            found.update(n for n in numbers(m.group(1)) if 1 <= n <= self.max_entrance)
        for m in ORDINAL_RE.finditer(t):
            found.add(ORDINALS[m.group(1)])
        return sorted(found)

    def apartments(self, t: str) -> set[int]:
        found = set()
        for m in APT_RE.finditer(t):
            found.update(numbers(m.group(1)))
        found.update(int(m.group(1)) for m in APT_BEFORE_RE.finditer(t))
        return found

    def analyze(self, text: str, sender: int | None, when: datetime) -> dict:
        t = norm(text)
        labels = []
        entrances = self.entrances(t)
        announcer = sender in self.announcers
        danger_active = self.danger_until is not None and when <= self.danger_until
        if self.danger.search(t):
            labels.append("danger_update" if danger_active else "danger")
            self.danger_until = when + self.danger_window
        elif danger_active:
            labels.append("danger_update")
        if announcer and t.strip():
            labels.append("announcement")
        outage = None
        topics = self.topic_names(t)
        if announcer and topics and self.outage_words.search(t) and not self.cancel_words.search(t):
            labels.append("outage")
            outage = self.parse_outage(t, text, when, topics, entrances)
        if self.entrance in entrances or self.apartment in self.apartments(t):
            labels.append("my_entrance")
        alert = None if announcer else self.track(t, sender, when, entrances, topics)
        return {"labels": labels, "entrances": entrances, "outage": outage, "alert": alert}

    def track(self, t, sender, when, entrances, topics):
        question = "?" in t
        if self.ok.search(t) and not question:
            return None
        problem = bool(self.problem.search(t)) or (question and bool(entrances))
        agree = bool(self.agree.search(t))
        if topics:
            self.last_topics = (topics, when)
            if not entrances or not (problem or agree):
                return None
        elif (entrances and (problem or agree)
              and self.last_topics and when - self.last_topics[1] <= self.context):
            topics = self.last_topics[0]
            self.last_topics = (topics, when)
        else:
            return None
        alert = None
        for topic in topics:
            q = self.recent.setdefault(topic, deque())
            q.append((when, sender, entrances))
            while q and when - q[0][0] > self.window:
                q.popleft()
            senders = {s for _, s, _ in q}
            last = self.alerted.get(topic)
            if len(senders) >= self.threshold and (last is None or when - last > self.cooldown):
                self.alerted[topic] = when
                ents = sorted({e for _, _, es in q for e in es})
                minutes = int(self.window.total_seconds() // 60)
                human = f"{topic.capitalize()}: жалобы от {len(senders)} соседей за {minutes} мин"
                if ents:
                    human += ", подъезды " + ", ".join(map(str, ents))
                alert = {"type": "mass_issue", "topic": topic, "count": len(senders), "entrances": ents,
                         "mine": self.entrance in ents, "time": when.isoformat(), "text": human}
        return alert

    def to_date(self, day: int, month: int, year: int | None, when: datetime) -> date | None:
        if year is not None and year < 100:
            year += 2000
        try:
            d = date(year or when.year, month, day)
        except ValueError:
            return None
        if year is None and d < when.date() - timedelta(days=60):
            d = d.replace(year=d.year + 1)
        return d

    def parse_outage(self, t, original, when, topics, entrances):
        times = TIME_RE.search(t)
        rest = TIME_RE.sub(" ", t)
        dates = []
        for m in MONTH_RE.finditer(rest):
            month = MONTHS[m.group(3)[:3]]
            for day in filter(None, (m.group(1), m.group(2))):
                dates.append(self.to_date(int(day), month, None, when))
        for m in NUM_DATE_RE.finditer(rest):
            year = int(m.group(3)) if m.group(3) else None
            dates.append(self.to_date(int(m.group(1)), int(m.group(2)), year, when))
        dates = sorted(d for d in dates if d)
        if not dates:
            if re.search(r"(?<![а-я])завтра", rest):
                dates = [when.date() + timedelta(days=1)]
            elif re.search(r"(?<![а-я])сегодня", rest) or times:
                dates = [when.date()]
        if dates and (dates[-1] - dates[0]).days > 7:
            dates = dates[:1]

        summary = "Отключение: " + ", ".join(topics)
        if entrances:
            summary += " (подъезды " + ", ".join(map(str, entrances)) + ")"
        info = {"summary": summary, "until_fixed": "устранени" in t, "calendar": None}
        if not dates:
            return info

        first, last = dates[0], dates[-1]
        if times and int(times.group(1)) < 24:
            start = datetime.combine(first, time(int(times.group(1)), int(times.group(2) or 0)))
            if times.group(3) and int(times.group(3)) < 24:
                end = datetime.combine(last, time(int(times.group(3)), int(times.group(4) or 0)))
            else:
                end = datetime.combine(last, time(23, 0))
            if end <= start:
                end = start + timedelta(hours=1)
            all_day = False
            fmt = "%Y-%m-%d %H:%M:%S"
            in_future = end.replace(tzinfo=self.tz) > when
        else:
            start, end = first, last + timedelta(days=1)
            all_day = True
            fmt = "%Y-%m-%d"
            in_future = end > when.date()
        if in_future:
            info["calendar"] = {"summary": summary, "all_day": all_day,
                                "start": start.strftime(fmt), "end": end.strftime(fmt),
                                "description": original[:1000]}
        return info


def load_options() -> dict:
    opts = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
    rules_path = CONFIG_DIR / "rules.json"
    if not rules_path.exists():
        shutil.copy(APP_DIR / "rules.json", rules_path)
        log.info("default rules copied to %s", rules_path)
    opts["rules"] = json.loads(rules_path.read_text(encoding="utf-8"))
    return opts


def mqtt_settings(opts: dict) -> dict:
    host = opts.get("mqtt_host") or os.environ.get("MQTT_HOST") or "core-mosquitto"
    port = int(opts.get("mqtt_port") or os.environ.get("MQTT_PORT") or 1883)
    username = opts.get("mqtt_username") or os.environ.get("MQTT_USERNAME") or None
    password = opts.get("mqtt_password") or os.environ.get("MQTT_PASSWORD") or None
    if not username:
        token = os.environ.get("SUPERVISOR_TOKEN")
        if token:
            try:
                req = urllib.request.Request("http://supervisor/services/mqtt",
                                             headers={"X-Supervisor-Token": token})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.load(resp)["data"]
                return {"host": data["host"], "port": int(data["port"]),
                        "username": data.get("username"), "password": data.get("password")}
            except Exception as e:
                log.warning("supervisor /services/mqtt недоступен: %s — использую настройки из config", e)
    return {"host": host, "port": port, "username": username or None, "password": password or None}


class Publisher:
    def __init__(self, opts: dict):
        self.mqtt = None
        if DRY_RUN:
            return
        import paho.mqtt.client as mqtt
        s = mqtt_settings(opts)
        self.mqtt = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="max_house_chat")
        if s["username"]:
            self.mqtt.username_pw_set(s["username"], s["password"])
        self.mqtt.will_set(TOPIC_STATUS, "offline", qos=1, retain=True)
        self.mqtt.on_connect = self.on_connect
        self.mqtt.connect_async(s["host"], s["port"])
        self.mqtt.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("mqtt connect failed: %s", reason_code)
            return
        log.info("mqtt connected")
        device = {"identifiers": ["max_house_chat"], "name": "Домовой чат MAX", "manufacturer": "PyMax"}
        sensor = {"name": "Последнее сообщение", "unique_id": "max_house_chat_last",
                  "state_topic": TOPIC_LAST, "value_template": "{{ value_json.summary }}",
                  "json_attributes_topic": TOPIC_LAST, "availability_topic": TOPIC_STATUS,
                  "icon": "mdi:forum", "device": device}
        client.publish("homeassistant/sensor/max_house_chat/last/config", json.dumps(sensor, ensure_ascii=False),
                       qos=1, retain=True)
        client.publish(TOPIC_STATUS, "online", qos=1, retain=True)

    def publish(self, topic: str, payload: dict, retain: bool = False) -> None:
        data = json.dumps(payload, ensure_ascii=False)
        if self.mqtt is None:
            print(topic, data, flush=True)
            return
        self.mqtt.publish(topic, data, qos=1, retain=retain)


class SessionExpired(RuntimeError):
    pass


class NoInteractiveLogin:
    async def get_code(self, phone: str) -> str:
        raise SessionExpired("Сессия MAX недействительна: нужен повторный вход по SMS на компьютере")

    async def get_password(self, hint: str | None = None) -> str:
        raise SessionExpired("Сессия MAX недействительна: нужен повторный вход по SMS на компьютере")


def attachment_kinds(message) -> list[str]:
    return [type(a).__name__.replace("Attachment", "").lower() for a in message.attaches]


def user_name(user) -> str:
    if not user or not user.names:
        return "?"
    n = user.names[0]
    return n.name or " ".join(p for p in (n.first_name, n.last_name) if p) or "?"


class Bridge:
    def __init__(self, opts: dict):
        self.opts = opts
        self.chat_id = int(opts["chat_id"])
        self.rules = Rules(opts["rules"], opts)
        self.pub = Publisher(opts)
        self.names: dict[int, str] = {}
        self.calendar_seen: set[tuple] = set()

    async def sender_name(self, client, sender: int | None) -> str:
        if sender is None:
            return "?"
        if sender not in self.names:
            try:
                self.names[sender] = user_name(await client.get_user(sender))
            except Exception:
                log.warning("cannot resolve user %s", sender)
                return str(sender)
        return self.names[sender]

    async def handle(self, message, client) -> None:
        from pymax.types.domain.message import ForwardLink, ReplyLink

        kinds = attachment_kinds(message)
        if kinds and all(k == "control" for k in kinds):
            return
        text = message.text or ""
        forwarded = isinstance(message.link, ForwardLink)
        if forwarded and message.link.message is not None:
            text = (text + "\n" + (message.link.message.text or "")).strip()
        reply_to = reply_text = None
        if isinstance(message.link, ReplyLink) and message.link.message is not None:
            reply_to = str(message.link.message.id)
            reply_text = (message.link.message.text or "")[:300]

        when = datetime.fromtimestamp(message.time / 1000, self.rules.tz)
        result = self.rules.analyze(text, message.sender, when)
        name = await self.sender_name(client, message.sender)
        shown = text or ("[" + ", ".join(kinds) + "]" if kinds else "")
        payload = {
            "id": str(message.id), "time": when.isoformat(), "sender_id": message.sender, "sender": name,
            "text": text, "forwarded": forwarded, "reply_to": reply_to, "reply_text": reply_text, "attachments": kinds,
            "labels": result["labels"], "entrances": result["entrances"], "outage": result["outage"],
            "summary": f"{name}: {shown}"[:250],
        }
        cal = (result["outage"] or {}).get("calendar")
        if cal:
            key = (cal["summary"], cal["start"], cal["end"])
            if key in self.calendar_seen:
                result["outage"]["calendar"] = None
            self.calendar_seen.add(key)

        log.info("message %s labels=%s", message.id, ",".join(result["labels"]) or "-")
        self.pub.publish(TOPIC_MESSAGE, payload)
        self.pub.publish(TOPIC_LAST, payload, retain=True)
        if result["alert"]:
            log.info("mass issue: %s", result["alert"]["text"])
            self.pub.publish(TOPIC_ALERT, result["alert"])

    def build_client(self):
        from pymax import Client, Message

        client = Client(phone=self.opts["phone"], work_dir=str(CONFIG_DIR), session_name=SESSION_NAME,
                        sms_code_provider=NoInteractiveLogin(), password_provider=NoInteractiveLogin())

        @client.on_message()
        async def on_message(message: Message, client: Client) -> None:
            if message.chat_id != self.chat_id:
                return
            try:
                await self.handle(message, client)
            except Exception:
                log.exception("failed to handle message %s", message.id)

        return client

    async def run(self) -> None:
        while True:
            client = self.build_client()
            try:
                await client.start()
            except SessionExpired:
                raise
            except Exception:
                log.exception("max client stopped with error")
            finally:
                await client.close()
            log.info("reconnecting in 30 s")
            await asyncio.sleep(30)


def restore_session(opts: dict) -> bool:
    session = CONFIG_DIR / SESSION_NAME
    encoded = (opts.get("session_b64") or "").strip()
    if session.exists():
        if encoded:
            log.warning("Сессия уже сохранена: поле session_b64 в настройках можно очистить.")
        return True
    if not encoded:
        log.error("Нет сессии MAX. Вставьте её в поле session_b64 или положите main.db в %s.", CONFIG_DIR)
        return False
    data = gzip.decompress(base64.b64decode(encoded))
    fd = os.open(session, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    log.info("Сессия восстановлена из session_b64. Поле в настройках теперь можно очистить.")
    return True


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = load_options()
    if not opts.get("phone") or not int(opts.get("chat_id") or 0):
        log.error("Заполните phone и chat_id в настройках дополнения.")
        return 1
    if not restore_session(opts):
        return 1
    bridge = Bridge(opts)
    try:
        asyncio.run(bridge.run())
    except SessionExpired as e:
        log.error("%s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
