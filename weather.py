"""서울 날씨 비교 프로그램.

- OpenWeatherMap에서 서울의 현재 날씨와 7일 예보를 가져온다.
- 결과를 data/weather_YYYY-MM-DD.json 으로 저장한다.
- 어제 파일이 있으면 기온/습도/바람을 비교해서 보여준다.
"""

from __future__ import annotations

import html
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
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


def fetch_forecast(api_key: str) -> tuple[list[dict], str]:
    """7일 예보를 가져온다.

    One Call API 3.0(8일 일별 예보)을 먼저 시도하고, 구독이 안 되어 있으면(401)
    무료 5일/3시간 예보를 일별로 묶어서 대신 사용한다.
    """
    params = {
        "lat": LAT, "lon": LON, "appid": api_key, "units": "metric", "lang": "kr",
        "exclude": "current,minutely,hourly,alerts",
    }
    res = _get(ONECALL_URL, params)
    if res.ok:
        days = []
        for d in res.json()["daily"][:7]:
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
        return days, "One Call 3.0 (7일)"

    # 폴백: 무료 5일 / 3시간 간격 예보
    params.pop("exclude")
    res = _get(FORECAST_5D_URL, params)
    res.raise_for_status()
    buckets: dict[str, list[dict]] = defaultdict(list)
    for item in res.json()["list"]:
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
    return days[:7], "무료 5일 예보 (One Call 3.0 미구독)"


# ── 저장 / 불러오기 ───────────────────────────────────
def file_for(date) -> Path:
    return DATA_DIR / f"weather_{date.isoformat()}.json"


def save(data: dict, date) -> Path:
    DATA_DIR.mkdir(exist_ok=True)
    path = file_for(date)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load(date) -> dict | None:
    path = file_for(date)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        console.print(f"[yellow]어제 파일을 읽을 수 없습니다: {path.name}[/]")
        return None


# ── 비교 ──────────────────────────────────────────────
def compare(today: dict, yesterday: dict) -> list[str]:
    t, y = today["current"], yesterday["current"]
    lines = []

    diff = t["temp"] - y["temp"]
    if abs(diff) < 0.5:
        lines.append(f"🌡️  기온: 어제와 비슷해요 ({y['temp']:.1f}°C → {t['temp']:.1f}°C)")
    elif diff > 0:
        lines.append(f"🌡️  기온: 어제보다 [red]{diff:.1f}°C 올랐어요[/] ({y['temp']:.1f}°C → {t['temp']:.1f}°C)")
    else:
        lines.append(f"🌡️  기온: 어제보다 [blue]{-diff:.1f}°C 내렸어요[/] ({y['temp']:.1f}°C → {t['temp']:.1f}°C)")

    diff = t["humidity"] - y["humidity"]
    if abs(diff) < 3:
        lines.append(f"💧 습도: 어제와 비슷해요 ({y['humidity']}% → {t['humidity']}%)")
    elif diff > 0:
        lines.append(f"💧 습도: 어제보다 [cyan]{diff}%p 더 습해요[/] ({y['humidity']}% → {t['humidity']}%)")
    else:
        lines.append(f"💧 습도: 어제보다 [yellow]{-diff}%p 더 건조해요[/] ({y['humidity']}% → {t['humidity']}%)")

    diff = t["wind_speed"] - y["wind_speed"]
    if abs(diff) < 0.5:
        lines.append(f"🌬️  바람: 어제와 비슷해요 ({y['wind_speed']:.1f} → {t['wind_speed']:.1f} m/s)")
    elif diff > 0:
        lines.append(f"🌬️  바람: 어제보다 [magenta]{diff:.1f} m/s 더 세졌어요[/] ({y['wind_speed']:.1f} → {t['wind_speed']:.1f} m/s)")
    else:
        lines.append(f"🌬️  바람: 어제보다 [green]{-diff:.1f} m/s 약해졌어요[/] ({y['wind_speed']:.1f} → {t['wind_speed']:.1f} m/s)")

    # 미세먼지: 어제·오늘 둘 다 값이 있을 때만 비교 (예전 파일엔 없음)
    for key, label, grades, threshold in [
        ("pm10", "미세먼지", PM10_GRADES, 5),
        ("pm2_5", "초미세먼지", PM25_GRADES, 3),
    ]:
        if t.get(key) is None or y.get(key) is None:
            continue
        tv, yv = t[key], y[key]
        tg, yg = pm_grade(tv, grades)[0], pm_grade(yv, grades)[0]
        detail = f"{yv} → {tv}㎍/㎥" + (f", {yg} → {tg}" if tg != yg else f", {tg}")
        diff = tv - yv
        if abs(diff) < threshold:
            lines.append(f"😷 {label}: 어제와 비슷해요 ({detail})")
        elif diff > 0:
            lines.append(f"😷 {label}: 어제보다 [red]{diff}㎍/㎥ 나빠졌어요[/] ({detail})")
        else:
            lines.append(f"😷 {label}: 어제보다 [green]{-diff}㎍/㎥ 좋아졌어요[/] ({detail})")

    return lines


# ── 출력 ──────────────────────────────────────────────
def wind_dir(deg) -> str:
    if deg is None:
        return ""
    dirs = ["북", "북동", "동", "남동", "남", "남서", "서", "북서"]
    return dirs[round(deg / 45) % 8] + "풍"


def print_current(cur: dict, fetched_at: str) -> None:
    body = (
        f"[bold]{cur['description']}[/]\n\n"
        f"🌡️  기온   [bold]{cur['temp']:.1f}°C[/]  (체감 {cur['feels_like']:.1f}°C, "
        f"최저 {cur['temp_min']:.1f} / 최고 {cur['temp_max']:.1f})\n"
        f"💧 습도   [bold]{cur['humidity']}%[/]\n"
        f"🌬️  바람   [bold]{cur['wind_speed']:.1f} m/s[/] {wind_dir(cur['wind_deg'])}"
    )
    if cur.get("pop") is not None:
        body += f"\n☔ 강수   [bold]{cur['pop']}%[/] (오늘 강수확률)"
    if cur.get("pm10") is not None:
        g10, c10 = pm_grade(cur["pm10"], PM10_GRADES)
        g25, c25 = pm_grade(cur["pm2_5"], PM25_GRADES)
        body += (
            f"\n😷 미세먼지   [bold]{cur['pm10']}㎍/㎥[/] [{c10}]{g10}[/]"
            f"\n   초미세먼지 [bold]{cur['pm2_5']}㎍/㎥[/] [{c25}]{g25}[/]"
        )
    console.print(Panel(body, title=f"📍 {CITY_NAME} 현재 날씨", subtitle=fetched_at, expand=False))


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
        dt = datetime.fromisoformat(d["date"])
        table.add_row(
            f"{dt.month}/{dt.day}({WEEKDAYS[dt.weekday()]})",
            d["description"],
            f"{d['temp_min']:.1f}°",
            f"{d['temp_max']:.1f}°",
            f"{d['humidity']}%",
            f"{d['wind_speed']:.1f} m/s",
            f"{d['pop']}%",
        )
    console.print(table)


def print_comparison(today: dict, yesterday: dict | None, yesterday_date) -> None:
    if yesterday is None:
        console.print(Panel(
            f"어제({yesterday_date.isoformat()}) 저장된 데이터가 없어 비교할 수 없습니다.\n"
            "내일 다시 실행하면 오늘과 비교해 드릴게요!",
            title="🔄 어제와 비교", border_style="dim", expand=False,
        ))
        return
    body = "\n".join(compare(today, yesterday))
    console.print(Panel(
        body,
        title="🔄 어제와 비교",
        subtitle=f"어제 기록: {yesterday.get('fetched_at', '?')}",
        border_style="green", expand=False,
    ))


# ── 텔레그램 ──────────────────────────────────────────
def short_date(iso: str) -> str:
    dt = datetime.fromisoformat(iso)
    return f"{dt.month}/{dt.day}({WEEKDAYS[dt.weekday()]})"


def build_telegram_message(data: dict, yesterday: dict | None, yesterday_date) -> str:
    """텔레그램용 메시지(HTML)를 만든다."""
    e = html.escape
    cur = data["current"]
    lines = [
        f"<b>📍 {e(CITY_NAME)} 날씨</b>  <i>{e(data['fetched_at'])}</i>",
        "",
        f"<b>{e(cur['description'])}</b>",
        f"🌡️ 기온 <b>{cur['temp']:.1f}°C</b> (체감 {cur['feels_like']:.1f}°C)",
        f"💧 습도 <b>{cur['humidity']}%</b>",
        f"🌬️ 바람 <b>{cur['wind_speed']:.1f} m/s</b> {wind_dir(cur['wind_deg'])}",
    ]
    if cur.get("pop") is not None:
        lines.append(f"☔ 강수확률 <b>{cur['pop']}%</b>")
    if cur.get("pm10") is not None:
        g10, _ = pm_grade(cur["pm10"], PM10_GRADES)
        g25, _ = pm_grade(cur["pm2_5"], PM25_GRADES)
        lines.append(f"😷 미세먼지 <b>{cur['pm10']}㎍/㎥ {g10}</b> · 초미세먼지 <b>{cur['pm2_5']}㎍/㎥ {g25}</b>")
    lines += ["", "<b>🔄 어제와 비교</b>"]
    if yesterday is None:
        lines.append(f"어제({yesterday_date.isoformat()}) 데이터가 없어 비교할 수 없어요.")
    else:
        # 터미널용 rich 마크업을 벗겨서 평문으로 사용
        lines += [e(Text.from_markup(s).plain) for s in compare(data, yesterday)]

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
    today, yesterday_date = now.date(), now.date() - timedelta(days=1)

    with console.status("날씨 정보를 가져오는 중..."):
        current = fetch_current(api_key)
        forecast, source = fetch_forecast(api_key)
        air = fetch_air(api_key)

    # 현재 날씨 API에는 강수확률이 없어서 오늘 날짜 예보의 값을 쓴다
    today_fc = next((d for d in forecast if d["date"] == today.isoformat()), None)
    current["pop"] = today_fc["pop"] if today_fc else None
    current.update(air or {"pm10": None, "pm2_5": None})

    data = {
        "city": CITY_NAME,
        "date": today.isoformat(),
        "fetched_at": now.strftime("%Y-%m-%d %H:%M"),
        "current": current,
        "forecast": forecast,
        "forecast_source": source,
    }

    yesterday = load(yesterday_date)

    console.print()
    print_current(current, data["fetched_at"])
    print_comparison(data, yesterday, yesterday_date)
    print_forecast(forecast, source)

    path = save(data, today)
    console.print(f"\n[dim]💾 저장됨: {path.relative_to(BASE_DIR)}[/]")

    send_telegram(build_telegram_message(data, yesterday, yesterday_date))


if __name__ == "__main__":
    main()
