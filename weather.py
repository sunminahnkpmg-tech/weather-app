"""서울 날씨 비교 프로그램.

- OpenWeatherMap에서 서울의 현재 날씨, 시간별 예보, 5~7일 예보를 가져온다.
- 오늘을 출근 / 점심 / 퇴근 후 시간대로 나눠 기온·습도·바람·강수확률을 보여주고,
  가장 최근에 저장된 이전 파일의 같은 시간대와 비교한다. (월요일이면 금요일 등)
- 결과는 매일 data/weather_YYYY-MM-DD.json 으로 저장한다.
- 텔레그램 메시지는 평일(월~금, 한국시간)에만 보낸다.
"""

from __future__ import annotations

import html
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

# ── 설정 ──────────────────────────────────────────────
CITY_NAME = "서울"
LAT, LON = 37.5665, 126.9780
KST = timezone(timedelta(hours=9))

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

CURRENT_URL = "https://api.openweathermap.org/data/2.5/weather"
ONECALL_URL = "https://api.openweathermap.org/data/3.0/onecall"
FORECAST_5D_URL = "https://api.openweathermap.org/data/2.5/forecast"
AIR_URL = "https://api.openweathermap.org/data/2.5/air_pollution"

# 환경부 기준 미세먼지 등급 (상한값 이하, 등급명, 터미널 색)
PM10_GRADES = [(30, "좋음", "blue"), (80, "보통", "green"), (150, "나쁨", "yellow"), (float("inf"), "매우나쁨", "red")]
PM25_GRADES = [(15, "좋음", "blue"), (35, "보통", "green"), (75, "나쁨", "yellow"), (float("inf"), "매우나쁨", "red")]

TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"

WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]

# 시간대: (키, 이름, 이모지, 시작 시, 끝 시) — 한국시간, 양 끝 포함
SLOTS = [
    ("commute", "출근", "🌅", 7, 9),
    ("lunch", "점심", "🍱", 11, 13),
    ("evening", "퇴근 후", "🌙", 18, 23),
]

console = Console()


# ── API 호출 ──────────────────────────────────────────
def load_config() -> None:
    """환경변수를 준비한다.

    - GitHub Actions: Secrets가 환경변수로 들어오고 .env 파일은 없다.
    - 로컬: .env 파일에서 읽는다. 이미 설정된 환경변수는 덮어쓰지 않는다.
    """
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


def get_api_key() -> str:
    key = os.getenv("OPENWEATHER_API_KEY", "").strip()
    if not key or key == "your_api_key_here":
        console.print(
            "[bold red]API 키가 없습니다.[/] OPENWEATHER_API_KEY 환경변수를 설정하세요. "
            "(로컬: .env 파일 / GitHub Actions: 저장소 Secrets)"
        )
        sys.exit(1)
    return key


def _get(url: str, params: dict) -> requests.Response:
    try:
        return requests.get(url, params=params, timeout=10)
    except requests.RequestException as e:
        console.print(f"[bold red]네트워크 오류:[/] {e}")
        sys.exit(1)


def fetch_current(api_key: str) -> dict:
    params = {"lat": LAT, "lon": LON, "appid": api_key, "units": "metric", "lang": "kr"}
    res = _get(CURRENT_URL, params)
    if res.status_code == 401:
        console.print("[bold red]API 키가 유효하지 않습니다.[/] (새 키는 활성화까지 최대 2시간 걸릴 수 있음)")
        sys.exit(1)
    res.raise_for_status()
    d = res.json()
    return {
        "description": d["weather"][0]["description"],
        "temp": d["main"]["temp"],
        "feels_like": d["main"]["feels_like"],
        "temp_min": d["main"]["temp_min"],
        "temp_max": d["main"]["temp_max"],
        "humidity": d["main"]["humidity"],
        "wind_speed": d["wind"]["speed"],
        "wind_deg": d["wind"].get("deg"),
    }


def fetch_air(api_key: str) -> dict | None:
    """현재 미세먼지(PM10)·초미세먼지(PM2.5) 농도. 실패하면 None."""
    params = {"lat": LAT, "lon": LON, "appid": api_key}
    try:
        res = requests.get(AIR_URL, params=params, timeout=10)
        res.raise_for_status()
        comp = res.json()["list"][0]["components"]
        return {"pm10": round(comp["pm10"]), "pm2_5": round(comp["pm2_5"])}
    except (requests.RequestException, KeyError, IndexError, ValueError):
        return None


def pm_grade(value: int, grades) -> tuple[str, str]:
    for limit, name, color in grades:
        if value <= limit:
            return name, color
    return grades[-1][1], grades[-1][2]


def _point(ts: int, temp, humidity, wind_speed, pop, description) -> dict:
    """시간별 예보 한 개를 저장용 형태로 만든다."""
    dt = datetime.fromtimestamp(ts, KST)
    return {
        "time": dt.strftime("%Y-%m-%dT%H:%M"),
        "hour": dt.hour,
        "description": description,
        "temp": temp,
        "humidity": humidity,
        "wind_speed": wind_speed,
        "pop": round((pop or 0) * 100),
    }


def fetch_forecast(api_key: str) -> tuple[list[dict], list[dict], str]:
    """일별 예보와 시간별 예보를 가져온다. (일별, 시간별, 출처)

    One Call API 3.0(1시간 간격 + 8일 일별)을 먼저 시도하고, 구독이 안 되어 있으면(401)
    무료 5일/3시간 예보를 사용한다. 3시간 예보는 한국시간 0·3·6·9·12·15·18·21시라서
    출근=9시, 점심=12시, 퇴근 후=18·21시 값이 들어간다.
    """
    params = {
        "lat": LAT, "lon": LON, "appid": api_key, "units": "metric", "lang": "kr",
        "exclude": "current,minutely,alerts",
    }
    res = _get(ONECALL_URL, params)
    if res.ok:
        body = res.json()
        hourly = [
            _point(h["dt"], h["temp"], h["humidity"], h["wind_speed"], h.get("pop"), h["weather"][0]["description"])
            for h in body.get("hourly", [])
        ]
        days = []
        for d in body["daily"][:7]:
            date = datetime.fromtimestamp(d["dt"], KST).date()
            days.append({
                "date": date.isoformat(),
                "description": d["weather"][0]["description"],
                "temp_min": d["temp"]["min"],
                "temp_max": d["temp"]["max"],
                "humidity": d["humidity"],
                "wind_speed": d["wind_speed"],
                "pop": round(d.get("pop", 0) * 100),
            })
        return days, hourly, "One Call 3.0 (7일)"

    # 폴백: 무료 5일 / 3시간 간격 예보
    params.pop("exclude")
    res = _get(FORECAST_5D_URL, params)
    res.raise_for_status()
    items_all = res.json()["list"]
    hourly = [
        _point(i["dt"], i["main"]["temp"], i["main"]["humidity"], i["wind"]["speed"], i.get("pop"),
               i["weather"][0]["description"])
        for i in items_all
    ]
    buckets: dict[str, list[dict]] = defaultdict(list)
    for item in items_all:
        date = datetime.fromtimestamp(item["dt"], KST).date().isoformat()
        buckets[date].append(item)

    days = []
    for date, items in sorted(buckets.items()):
        # 대표 날씨: 정오에 가장 가까운 시간대
        mid = min(items, key=lambda i: abs(datetime.fromtimestamp(i["dt"], KST).hour - 12))
        days.append({
            "date": date,
            "description": mid["weather"][0]["description"],
            "temp_min": min(i["main"]["temp_min"] for i in items),
            "temp_max": max(i["main"]["temp_max"] for i in items),
            "humidity": round(sum(i["main"]["humidity"] for i in items) / len(items)),
            "wind_speed": round(sum(i["wind"]["speed"] for i in items) / len(items), 2),
            "pop": round(max(i.get("pop", 0) for i in items) * 100),
        })
    return days[:7], hourly, "무료 5일 예보 (One Call 3.0 미구독)"


# ── 저장 / 불러오기 ───────────────────────────────────
def file_for(day: date) -> Path:
    return DATA_DIR / f"weather_{day.isoformat()}.json"


def save(data: dict, day: date) -> Path:
    DATA_DIR.mkdir(exist_ok=True)
    path = file_for(day)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_path(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        console.print(f"[yellow]파일을 읽을 수 없습니다: {path.name}[/]")
        return None


def find_previous(today: date) -> tuple[date, dict] | tuple[None, None]:
    """오늘보다 앞선 저장 파일 중 시간대 데이터가 있는 가장 최근 것.

    월요일처럼 어제(일요일) 파일이 없거나, 시간대 데이터가 없는 옛 형식 파일이면
    그보다 이전 파일로 거슬러 올라간다.
    """
    candidates = []
    for path in DATA_DIR.glob("weather_*.json"):
        try:
            day = date.fromisoformat(path.stem.removeprefix("weather_"))
        except ValueError:
            continue
        if day < today:
            candidates.append((day, path))
    for day, path in sorted(candidates, reverse=True):
        data = load_path(path)
        if data and data.get("slots"):
            return day, data
    return None, None


# ── 시간대 ────────────────────────────────────────────
def merge_today_hourly(new_points: list[dict], saved: dict | None, today: date) -> list[dict]:
    """오늘 시간별 예보를 이미 저장된 값과 합친다.

    같은 날 다시 실행하면 지나간 시간은 API 예보에서 빠지므로, 저장돼 있던 값을 유지하고
    같은 시각은 새 예보로 덮어쓴다.
    """
    prefix = today.isoformat()
    merged = {p["time"]: p for p in (saved or {}).get("hourly_today", [])}
    merged.update({p["time"]: p for p in new_points if p["time"].startswith(prefix)})
    return [merged[t] for t in sorted(merged)]


def summarize_slots(points: list[dict]) -> dict:
    """시간별 예보를 시간대별 요약(평균 기온·습도·바람, 최대 강수확률)으로 묶는다."""
    slots = {}
    for key, _, _, start, end in SLOTS:
        pts = [p for p in points if start <= p["hour"] <= end]
        if not pts:
            slots[key] = None
            continue
        n = len(pts)
        slots[key] = {
            "hours": [p["hour"] for p in pts],
            "description": Counter(p["description"] for p in pts).most_common(1)[0][0],
            "temp": round(sum(p["temp"] for p in pts) / n, 1),
            "humidity": round(sum(p["humidity"] for p in pts) / n),
            "wind_speed": round(sum(p["wind_speed"] for p in pts) / n, 1),
            "pop": max(p["pop"] for p in pts),
        }
    return slots


def compare_label(prev_day: date, today: date) -> str:
    if prev_day == today - timedelta(days=1):
        return "어제"
    return f"{prev_day.month}/{prev_day.day}({WEEKDAYS[prev_day.weekday()]})"


# (키, 이모지, 이름, 표시형식, 단위, 비슷한 범위, 올랐을 때, 내렸을 때)
METRICS = [
    ("temp", "🌡️", "기온", "{:.1f}", "°C", 0.5, ("따뜻해요", "red"), ("추워요", "blue")),
    ("humidity", "💧", "습도", "{:.0f}", "%", 3, ("습해요", "cyan"), ("건조해요", "yellow")),
    ("wind_speed", "🌬️", "바람", "{:.1f}", " m/s", 0.5, ("세요", "magenta"), ("약해요", "green")),
    ("pop", "☔", "강수확률", "{:.0f}", "%", 10, ("높아요", "cyan"), ("낮아요", "green")),
]


def slot_lines(slot: dict | None, prev: dict | None, label: str | None) -> list[str]:
    """한 시간대의 예보 + 이전 기록 대비 변화 (rich 마크업)."""
    if slot is None:
        return ["[dim]지난 시간대라 예보가 없어요[/]"]
    lines = []
    for key, icon, name, fmt, unit, same, (up, up_c), (down, down_c) in METRICS:
        val = slot[key]
        line = f"{icon} {name} [bold]{fmt.format(val)}{unit}[/]"
        if prev is not None and prev.get(key) is not None:
            pv = prev[key]
            diff = val - pv
            diff_unit = "%p" if unit == "%" else unit
            if abs(diff) < same:
                change = "비슷해요"
            elif diff > 0:
                change = f"[{up_c}]{fmt.format(diff)}{diff_unit} {up}[/]"
            else:
                change = f"[{down_c}]{fmt.format(-diff)}{diff_unit} {down}[/]"
            line += f"  ({label} {fmt.format(pv)}{unit} → {change})"
        lines.append(line)
    return lines


def slot_title(key: str, slot: dict | None) -> str:
    _, name, emoji, start, end = next(s for s in SLOTS if s[0] == key)
    title = f"{emoji} {name} ({start:02d}~{end:02d}시)"
    if slot is not None:
        title += f" · {slot['description']}"
    return title


# ── 출력 ──────────────────────────────────────────────
def wind_dir(deg) -> str:
    if deg is None:
        return ""
    dirs = ["북", "북동", "동", "남동", "남", "남서", "서", "북서"]
    return dirs[round(deg / 45) % 8] + "풍"


def print_current(cur: dict, fetched_at: str) -> None:
    body = (
        f"[bold]{cur['description']}[/]\n\n"
        f"🌡️  기온   [bold]{cur['temp']:.1f}°C[/]  (체감 {cur['feels_like']:.1f}°C)\n"
        f"💧 습도   [bold]{cur['humidity']}%[/]\n"
        f"🌬️  바람   [bold]{cur['wind_speed']:.1f} m/s[/] {wind_dir(cur['wind_deg'])}"
    )
    if cur.get("pm10") is not None:
        g10, c10 = pm_grade(cur["pm10"], PM10_GRADES)
        g25, c25 = pm_grade(cur["pm2_5"], PM25_GRADES)
        body += (
            f"\n😷 미세먼지   [bold]{cur['pm10']}㎍/㎥[/] [{c10}]{g10}[/]"
            f"\n   초미세먼지 [bold]{cur['pm2_5']}㎍/㎥[/] [{c25}]{g25}[/]"
        )
    console.print(Panel(body, title=f"📍 {CITY_NAME} 현재 날씨", subtitle=fetched_at, expand=False))


def print_slots(data: dict, prev: dict | None, label: str | None) -> None:
    blocks = []
    for key, *_ in SLOTS:
        slot = data["slots"][key]
        prev_slot = prev["slots"].get(key) if prev else None
        blocks.append(f"[bold]{slot_title(key, slot)}[/]\n" + "\n".join(slot_lines(slot, prev_slot, label)))
    if prev:
        subtitle = f"비교 기준: {label} 기록 ({prev.get('fetched_at', '?')})"
    else:
        subtitle = "비교할 이전 기록이 없어요"
    console.print(Panel("\n\n".join(blocks), title="⏰ 오늘 시간대별 예보", subtitle=subtitle, expand=False))


def print_forecast(days: list[dict], source: str) -> None:
    table = Table(title=f"📅 {len(days)}일 예보", caption=f"출처: {source}")
    table.add_column("날짜", justify="center")
    table.add_column("날씨")
    table.add_column("최저", justify="right", style="blue")
    table.add_column("최고", justify="right", style="red")
    table.add_column("습도", justify="right")
    table.add_column("바람", justify="right")
    table.add_column("강수확률", justify="right")
    for d in days:
        table.add_row(
            short_date(d["date"]),
            d["description"],
            f"{d['temp_min']:.1f}°",
            f"{d['temp_max']:.1f}°",
            f"{d['humidity']}%",
            f"{d['wind_speed']:.1f} m/s",
            f"{d['pop']}%",
        )
    console.print(table)


# ── 텔레그램 ──────────────────────────────────────────
def short_date(iso: str) -> str:
    dt = datetime.fromisoformat(iso)
    return f"{dt.month}/{dt.day}({WEEKDAYS[dt.weekday()]})"


def build_telegram_message(data: dict, prev: dict | None, label: str | None) -> str:
    """텔레그램용 메시지(HTML)를 만든다."""
    e = html.escape
    plain = lambda s: e(Text.from_markup(s).plain)  # 터미널용 rich 마크업 제거
    cur = data["current"]
    lines = [
        f"<b>📍 {e(CITY_NAME)} 날씨 {short_date(data['date'])}</b>  <i>{e(data['fetched_at'][-5:])} 기준</i>",
        f"지금 {e(cur['description'])} <b>{cur['temp']:.1f}°C</b> (체감 {cur['feels_like']:.1f}°C)",
    ]
    if cur.get("pm10") is not None:
        g10, _ = pm_grade(cur["pm10"], PM10_GRADES)
        g25, _ = pm_grade(cur["pm2_5"], PM25_GRADES)
        lines.append(f"😷 미세먼지 <b>{cur['pm10']} {g10}</b> · 초미세먼지 <b>{cur['pm2_5']} {g25}</b>")

    for key, *_ in SLOTS:
        slot = data["slots"][key]
        prev_slot = prev["slots"].get(key) if prev else None
        lines += ["", f"<b>{e(slot_title(key, slot))}</b>"]
        lines += [plain(s) for s in slot_lines(slot, prev_slot, label)]

    lines.append("")
    if prev:
        lines.append(f"<i>비교 기준: {e(label)} 기록 ({e(prev.get('fetched_at', '?'))})</i>")
    else:
        lines.append("<i>비교할 이전 기록이 없어요</i>")

    lines += ["", f"<b>📅 예보</b> <i>({e(data['forecast_source'])})</i>"]
    for d in data["forecast"]:
        lines.append(
            f"{short_date(d['date'])} {e(d['description'])} "
            f"{d['temp_min']:.0f}~{d['temp_max']:.0f}° ☔{d['pop']}%"
        )
    return "\n".join(lines)


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    placeholders = {"", "your_bot_token_here", "your_chat_id_here"}
    if token in placeholders or chat_id in placeholders:
        console.print("[yellow]📭 텔레그램 설정이 없어 전송을 건너뜁니다. (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 환경변수)[/]")
        return

    try:
        res = requests.post(
            TELEGRAM_URL.format(token=token),
            data={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        body = res.json()
    except (requests.RequestException, ValueError) as ex:
        # 예외 메시지에 토큰이 포함된 URL이 들어갈 수 있으므로 종류만 출력
        console.print(f"[bold red]📨 텔레그램 전송 실패:[/] 네트워크 오류 ({type(ex).__name__})")
        return

    if body.get("ok"):
        console.print("[green]📨 텔레그램으로 전송했습니다.[/]")
    else:
        console.print(f"[bold red]📨 텔레그램 전송 실패:[/] {body.get('description', res.status_code)}")


# ── main ─────────────────────────────────────────────
def main() -> None:
    load_config()
    api_key = get_api_key()
    now = datetime.now(KST)
    today = now.date()

    with console.status("날씨 정보를 가져오는 중..."):
        current = fetch_current(api_key)
        forecast, hourly, source = fetch_forecast(api_key)
        air = fetch_air(api_key)

    current.update(air or {"pm10": None, "pm2_5": None})

    hourly_today = merge_today_hourly(hourly, load_path(file_for(today)), today)
    data = {
        "city": CITY_NAME,
        "date": today.isoformat(),
        "fetched_at": now.strftime("%Y-%m-%d %H:%M"),
        "current": current,
        "slots": summarize_slots(hourly_today),
        "hourly_today": hourly_today,
        "forecast": forecast,
        "forecast_source": source,
    }

    prev_day, prev = find_previous(today)
    label = compare_label(prev_day, today) if prev_day else None

    console.print()
    print_current(current, data["fetched_at"])
    print_slots(data, prev, label)
    print_forecast(forecast, source)

    path = save(data, today)
    console.print(f"\n[dim]💾 저장됨: {path.relative_to(BASE_DIR)}[/]")

    if today.weekday() >= 5:
        console.print("[dim]📭 주말이라 텔레그램 전송을 건너뜁니다. (월~금에만 전송)[/]")
        return
    send_telegram(build_telegram_message(data, prev, label))


if __name__ == "__main__":
    main()
