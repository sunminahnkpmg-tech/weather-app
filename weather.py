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
DOCS_DIR = BASE_DIR / "docs"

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


def metric_rows(slot: dict, prev: dict | None) -> list[dict]:
    """한 시간대의 항목별 값과 이전 기록 대비 변화. (터미널·텔레그램·HTML 공용)

    change: 변화 문구(이전 기록이 없으면 None), color: rich 색(비슷하면 None)
    """
    rows = []
    for key, icon, name, fmt, unit, same, (up, up_c), (down, down_c) in METRICS:
        val = slot[key]
        row = {"key": key, "icon": icon, "name": name, "value": f"{fmt.format(val)}{unit}",
               "prev": None, "change": None, "color": None, "dir": 0}
        if prev is not None and prev.get(key) is not None:
            pv = prev[key]
            diff = val - pv
            diff_unit = "%p" if unit == "%" else unit
            row["prev"] = f"{fmt.format(pv)}{unit}"
            if abs(diff) < same:
                row["change"] = "비슷해요"
            elif diff > 0:
                row.update(change=f"{fmt.format(diff)}{diff_unit} {up}", color=up_c, dir=1)
            else:
                row.update(change=f"{fmt.format(-diff)}{diff_unit} {down}", color=down_c, dir=-1)
        rows.append(row)
    return rows


def slot_lines(slot: dict | None, prev: dict | None, label: str | None) -> list[str]:
    """한 시간대의 예보 + 이전 기록 대비 변화 (rich 마크업)."""
    if slot is None:
        return ["[dim]지난 시간대라 예보가 없어요[/]"]
    lines = []
    for r in metric_rows(slot, prev):
        line = f"{r['icon']} {r['name']} [bold]{r['value']}[/]"
        if r["change"] is not None:
            change = f"[{r['color']}]{r['change']}[/]" if r["color"] else r["change"]
            line += f"  ({label} {r['prev']} → {change})"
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


# ── 모바일 웹 페이지 (docs/index.html) ─────────────────
def daily_temps(today: date, days: int = 7) -> list[dict]:
    """최근 N일(오늘 포함) 저장 파일에서 그날의 최저·최고 기온을 뽑는다.

    그날 날짜의 일별 예보 → 오늘 시간별 예보 → 현재 기온 순으로 사용한다. 파일이 없는 날은 건너뛴다.
    """
    result = []
    for i in range(days - 1, -1, -1):
        day = today - timedelta(days=i)
        data = load_path(file_for(day))
        if not data:
            continue
        iso = day.isoformat()
        fc = next((d for d in data.get("forecast", []) if d["date"] == iso), None)
        temps = [p["temp"] for p in data.get("hourly_today", [])]
        if fc:
            lo, hi = fc["temp_min"], fc["temp_max"]
        elif temps:
            lo, hi = min(temps), max(temps)
        else:
            lo = hi = data["current"]["temp"]
        result.append({"date": iso, "min": lo, "max": hi})
    return result


def trend_svg(points: list[dict]) -> str:
    """최근 기온을 최저~최고 막대로 그린 SVG."""
    if not points:
        return '<p class="muted">기록이 아직 없어요</p>'
    w, h, top, bottom, left = 340, 210, 28, 44, 8
    deg = lambda t: f"{round(t) + 0:d}°"  # -0° 방지
    lo = min(p["min"] for p in points)
    hi = max(p["max"] for p in points)
    if hi - lo < 4:  # 변화가 작아도 막대가 너무 과장되지 않게
        mid = (hi + lo) / 2
        lo, hi = mid - 2, mid + 2
    y = lambda t: top + (hi - t) / (hi - lo) * (h - top - bottom)
    step = (w - left * 2) / len(points)
    parts = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="최근 {len(points)}일 최저·최고 기온">']
    if lo < 0 < hi:
        parts.append(f'<line class="zero" x1="{left}" x2="{w - left}" y1="{y(0):.1f}" y2="{y(0):.1f}"/>'
                     f'<text class="axis" x="{w - left}" y="{y(0) - 4:.1f}" text-anchor="end">0°</text>')
    for i, p in enumerate(points):
        cx = left + step * (i + 0.5)
        y1, y2 = y(p["max"]), y(p["min"])
        bh = max(y2 - y1, 4)
        is_today = i == len(points) - 1
        label = short_date(p["date"])
        day = date.fromisoformat(p["date"])
        single = round(p["min"]) == round(p["max"])  # 측정값이 하나뿐인 옛 기록 등
        tip = f'{p["max"]:.1f}°' if single else f'최저 {p["min"]:.1f}° · 최고 {p["max"]:.1f}°'
        parts.append(
            f'<g class="bar{" today" if is_today else ""}">'
            f'<title>{label} {tip}</title>'
            f'<rect x="{cx - 7:.1f}" y="{y1:.1f}" width="14" height="{bh:.1f}" rx="4"/>'
            f'<text class="hi" x="{cx:.1f}" y="{y1 - 6:.1f}" text-anchor="middle">{deg(p["max"])}</text>'
            + ("" if single else
               f'<text class="lo" x="{cx:.1f}" y="{y1 + bh + 14:.1f}" text-anchor="middle">{deg(p["min"])}</text>')
            + f'<text class="axis" x="{cx:.1f}" y="{h - 20}" text-anchor="middle">{day.month}/{day.day}</text>'
            + f'<text class="axis" x="{cx:.1f}" y="{h - 6}" text-anchor="middle">{WEEKDAYS[day.weekday()]}</text></g>'
        )
    parts.append("</svg>")
    return "".join(parts)


def build_html(data: dict, prev: dict | None, label: str | None, trend: list[dict]) -> str:
    """텔레그램 메시지와 같은 내용을 모바일용 HTML 페이지로 만든다."""
    e = html.escape
    cur = data["current"]

    air = ""
    if cur.get("pm10") is not None:
        g10, c10 = pm_grade(cur["pm10"], PM10_GRADES)
        g25, c25 = pm_grade(cur["pm2_5"], PM25_GRADES)
        air = (
            '<div class="air">'
            f'<div><span class="muted">미세먼지</span> <b>{cur["pm10"]}</b> <span class="tag c-{c10}">{g10}</span></div>'
            f'<div><span class="muted">초미세먼지</span> <b>{cur["pm2_5"]}</b> <span class="tag c-{c25}">{g25}</span></div>'
            "</div>"
        )

    slots_html = []
    for key, *_ in SLOTS:
        slot = data["slots"][key]
        prev_slot = prev["slots"].get(key) if prev else None
        body = ['<p class="muted">지난 시간대라 예보가 없어요</p>']
        if slot is not None:
            rows = []
            for r in metric_rows(slot, prev_slot):
                if r["change"] is None:
                    cmp = ""
                else:
                    arrow = {1: "▲", -1: "▼", 0: "="}[r["dir"]]
                    cls = f"c-{r['color']}" if r["color"] else "muted"
                    cmp = (f'<span class="prev">{e(label)} {e(r["prev"])}</span>'
                           f'<span class="chg {cls}">{arrow} {e(r["change"])}</span>')
                rows.append(
                    f'<li><span class="name">{r["icon"]} {r["name"]}</span>'
                    f'<b class="val">{e(r["value"])}</b><span class="cmp">{cmp}</span></li>'
                )
            body = [f'<ul class="metrics">{"".join(rows)}</ul>']
        slots_html.append(f'<section class="card"><h2>{e(slot_title(key, slot))}</h2>{"".join(body)}</section>')

    if prev:
        basis = f"비교 기준: {e(label)} 기록 ({e(prev.get('fetched_at', '?'))})"
    else:
        basis = "비교할 이전 기록이 없어요"

    fc_rows = "".join(
        f'<tr><td>{short_date(d["date"])}</td><td>{e(d["description"])}</td>'
        f'<td class="num"><span class="lo">{d["temp_min"]:.0f}°</span> ~ <span class="hi">{d["temp_max"]:.0f}°</span></td>'
        f'<td class="num">☔ {d["pop"]}%</td></tr>'
        for d in data["forecast"]
    )

    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(CITY_NAME)} 날씨 {short_date(data['date'])}</title>
<style>
:root {{
  --bg:#f4f5f7; --card:#fff; --text:#1d1f23; --muted:#6b7280; --line:#e5e7eb;
  --bar:#7a8ca8; --bar-today:#2f6fd6; --hi:#c2410c; --lo:#2563eb;
  --red:#c2410c; --blue:#2563eb; --cyan:#0e7490; --yellow:#a16207; --magenta:#a21caf; --green:#15803d;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg:#111317; --card:#1b1e24; --text:#e8eaed; --muted:#9aa0a8; --line:#2c3038;
    --bar:#5d6b82; --bar-today:#6ea2ff; --hi:#fb923c; --lo:#7aa7ff;
    --red:#fb923c; --blue:#7aa7ff; --cyan:#22d3ee; --yellow:#facc15; --magenta:#e879f9; --green:#4ade80;
  }}
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text);
  font:15px/1.5 -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Malgun Gothic", "Noto Sans KR", sans-serif; }}
main {{ max-width:480px; margin:0 auto; padding:16px 14px 32px; }}
.card {{ background:var(--card); border-radius:14px; padding:14px 16px; margin-bottom:12px; }}
h1 {{ font-size:18px; margin:0 0 2px; }}
h2 {{ font-size:15px; margin:0 0 8px; }}
.muted {{ color:var(--muted); }}
.now {{ display:flex; align-items:baseline; gap:10px; margin:8px 0 4px; }}
.now .temp {{ font-size:40px; font-weight:700; letter-spacing:-1px; }}
.air {{ display:flex; gap:16px; flex-wrap:wrap; margin-top:8px; font-size:14px; }}
.tag {{ font-size:12px; font-weight:600; }}
.metrics {{ list-style:none; margin:0; padding:0; }}
.metrics li {{ display:grid; grid-template-columns:auto 4.6em 1fr; align-items:baseline; gap:6px;
  padding:6px 0; border-top:1px solid var(--line); font-size:14px; }}
.metrics li:first-child {{ border-top:0; }}
.name {{ white-space:nowrap; min-width:5.2em; }}
.val {{ text-align:right; font-variant-numeric:tabular-nums; }}
.cmp {{ display:flex; flex-direction:column; align-items:flex-end; font-size:12px; line-height:1.35; }}
.prev {{ color:var(--muted); }}
.chg {{ font-weight:600; }}
.basis {{ font-size:12px; color:var(--muted); margin:-4px 4px 12px; }}
.c-red {{ color:var(--red); }} .c-blue {{ color:var(--blue); }} .c-cyan {{ color:var(--cyan); }}
.c-yellow {{ color:var(--yellow); }} .c-magenta {{ color:var(--magenta); }} .c-green {{ color:var(--green); }}
svg {{ width:100%; height:auto; display:block; }}
svg .bar rect {{ fill:var(--bar); }}
svg .bar.today rect {{ fill:var(--bar-today); }}
svg text {{ font-size:11px; fill:var(--text); font-variant-numeric:tabular-nums; }}
svg text.axis {{ fill:var(--muted); font-size:10px; }}
svg .bar.today text.axis {{ fill:var(--text); font-weight:600; }}
svg line.zero {{ stroke:var(--line); stroke-dasharray:3 3; }}
table {{ width:100%; border-collapse:collapse; font-size:14px; }}
td {{ padding:6px 2px; border-top:1px solid var(--line); }}
tr:first-child td {{ border-top:0; }}
td.num {{ text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }}
.hi {{ color:var(--hi); }} .lo {{ color:var(--lo); }}
footer {{ font-size:12px; color:var(--muted); text-align:center; margin-top:8px; }}
</style>
</head>
<body>
<main>
<section class="card">
  <h1>📍 {e(CITY_NAME)} 날씨 {short_date(data['date'])}</h1>
  <div class="muted">{e(data['fetched_at'])} 기준</div>
  <div class="now"><span class="temp">{cur['temp']:.1f}°</span>
    <span>{e(cur['description'])}<br><span class="muted">체감 {cur['feels_like']:.1f}° · 습도 {cur['humidity']}% · 바람 {cur['wind_speed']:.1f} m/s {wind_dir(cur.get('wind_deg'))}</span></span></div>
  {air}
</section>
{"".join(slots_html)}
<p class="basis">{basis}</p>
<section class="card">
  <h2>📈 최근 {len(trend)}일 기온 (최저~최고)</h2>
  {trend_svg(trend)}
</section>
<section class="card">
  <h2>📅 예보</h2>
  <table>{fc_rows}</table>
  <div class="muted" style="font-size:12px;margin-top:6px">출처: {e(data['forecast_source'])}</div>
</section>
<footer>OpenWeatherMap · 매일 아침 자동 업데이트</footer>
</main>
</body>
</html>
"""


def save_html(page: str) -> Path:
    DOCS_DIR.mkdir(exist_ok=True)
    path = DOCS_DIR / "index.html"
    path.write_text(page, encoding="utf-8")
    return path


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

    page = save_html(build_html(data, prev, label, daily_temps(today)))
    console.print(f"[dim]🌐 웹 페이지: {page.relative_to(BASE_DIR)}[/]")

    if today.weekday() >= 5:
        console.print("[dim]📭 주말이라 텔레그램 전송을 건너뜁니다. (월~금에만 전송)[/]")
        return
    send_telegram(build_telegram_message(data, prev, label))


if __name__ == "__main__":
    main()
