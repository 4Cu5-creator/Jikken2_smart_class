#!/usr/bin/env python3
"""
Smart Classroom sensor receiver + dashboard.

Arduino UNO R4 WiFi posts JSON to /api/sensor.
Dashboard polls /api/state.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import Flask, jsonify, request, send_from_directory


ROOT_DIR = Path(__file__).resolve().parent.parent
DASHBOARD_FILE = ROOT_DIR / "smart_classroom_dashboard.html"
DATA_DIR = Path(os.environ.get("SMART_CLASSROOM_DATA_DIR", Path.home() / "smart-classroom-server"))
LOG_FILE = DATA_DIR / "sensor_data.jsonl"

JST = timezone(timedelta(hours=9))
MAX_HISTORY = 1000

TARGETS = {"temperature": 22.0, "humidity": 50.0, "light": 450.0}
BANDS = {"temperature": (21.0, 23.0), "humidity": (40.0, 60.0), "light": (300.0, 500.0)}
FALLOFF = {"temperature": 5.0, "humidity": 30.0, "light": 380.0}
WEIGHT = {"temperature": 0.4, "humidity": 0.3, "light": 0.3}

LIGHT_CALIBRATION = {
    "raw_dark": int(os.environ.get("LIGHT_RAW_DARK", "900")),
    "raw_bright": int(os.environ.get("LIGHT_RAW_BRIGHT", "120")),
    "lux_dark": int(os.environ.get("LIGHT_LUX_DARK", "80")),
    "lux_bright": int(os.environ.get("LIGHT_LUX_BRIGHT", "760")),
}

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
AI_EVERY_N_READINGS = int(os.environ.get("AI_EVERY_N_READINGS", "6"))

app = Flask(__name__)
DATA_DIR.mkdir(parents=True, exist_ok=True)


def now_jst() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def read_records(limit: int = 100) -> list[dict[str, Any]]:
    if not LOG_FILE.exists():
        return []

    lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
    records: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def append_record(record: dict[str, Any]) -> None:
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def number(data: dict[str, Any], *keys: str, default: float | None = None) -> float | None:
    for key in keys:
        value = data.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return default


def boolean(data: dict[str, Any], *keys: str, default: bool = False) -> bool:
    for key in keys:
        value = data.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            return value.lower() in {"true", "1", "yes", "on", "detected", "occupied"}
    return default


def light_raw_to_lux(raw: float) -> int:
    c = LIGHT_CALIBRATION
    span = c["raw_bright"] - c["raw_dark"]
    if span == 0:
        return int(raw)
    ratio = min(1.0, max(0.0, (raw - c["raw_dark"]) / span))
    return round(c["lux_dark"] + ratio * (c["lux_bright"] - c["lux_dark"]))


def normalize_record(data: dict[str, Any]) -> dict[str, Any]:
    light_raw = number(data, "light_raw", "lightRaw", "analog_light", "light_adc")
    light = number(data, "light", "lux", "light_lux")
    if light is None and light_raw is not None:
        light = light_raw_to_lux(light_raw)

    normalized = {
        "device": data.get("device") or data.get("device_id") or "unknown",
        "received_at": data.get("received_at") or now_jst(),
        "uptime_ms": data.get("uptime_ms"),
        "motion": boolean(data, "motion", "occupied", "occupancy", "pir", "motion_detected"),
        "temperature": number(data, "temperature", "temp", "temperature_c", default=0.0),
        "humidity": number(data, "humidity", "humid", "humidity_percent", default=0.0),
        "light": light if light is not None else 0.0,
        "light_raw": light_raw,
        "led_brightness": number(data, "led_brightness", "ledBrightness", "brightness"),
    }
    normalized["focus_score"] = focus_score(normalized)
    normalized["controls"] = controls(normalized)
    return normalized


def sub_score(value: float, low: float, high: float, falloff: float) -> float:
    if low <= value <= high:
        return 100.0
    distance = low - value if value < low else value - high
    return min(100.0, max(0.0, 100.0 - (distance / falloff) * 100.0))


def focus_score(record: dict[str, Any]) -> int:
    score = (
        WEIGHT["temperature"]
        * sub_score(float(record["temperature"]), *BANDS["temperature"], FALLOFF["temperature"])
        + WEIGHT["humidity"]
        * sub_score(float(record["humidity"]), *BANDS["humidity"], FALLOFF["humidity"])
        + WEIGHT["light"]
        * sub_score(float(record["light"]), *BANDS["light"], FALLOFF["light"])
    )
    return round(score)


def controls(record: dict[str, Any]) -> dict[str, Any]:
    if not record["motion"]:
        return {
            "mode": "eco_standby",
            "air_conditioner": "standby",
            "humidity_control": "standby",
            "lighting": "standby",
            "lighting_percent": 0,
        }

    temp = float(record["temperature"])
    humid = float(record["humidity"])
    light = max(float(record["light"]), 60.0)

    if temp > TARGETS["temperature"] + 0.4:
        ac = "cooling"
    elif temp < TARGETS["temperature"] - 0.4:
        ac = "heating"
    else:
        ac = "idle"

    if humid > BANDS["humidity"][1]:
        humidity_control = "dehumidifying"
    elif humid < BANDS["humidity"][0]:
        humidity_control = "humidifying"
    else:
        humidity_control = "idle"

    if light < BANDS["light"][0]:
        lighting = "brightening"
    elif light > BANDS["light"][1]:
        lighting = "dimming"
    else:
        lighting = "holding"

    lighting_percent = round(min(100, max(5, (TARGETS["light"] / light) * 55)))

    return {
        "mode": "active",
        "air_conditioner": ac,
        "humidity_control": humidity_control,
        "lighting": lighting,
        "lighting_percent": lighting_percent,
        "target_temperature": TARGETS["temperature"],
        "target_humidity": TARGETS["humidity"],
        "target_light": TARGETS["light"],
    }


def fallback_assessment(record: dict[str, Any]) -> dict[str, Any]:
    ctl = record["controls"]
    if not record["motion"]:
        return {
            "model": "rule-fallback",
            "summary_en": "No motion is detected, so the classroom is in eco standby until someone enters.",
            "summary_ja": "人感センサーが無人を検知しているため、入室があるまで省エネ待機にしています。",
            "actions_en": ["HVAC standby", "Lighting standby", "Continue monitoring PIR motion"],
            "actions_ja": ["空調を待機", "照明を待機", "人感センサーの監視を継続"],
        }

    actions_en = []
    actions_ja = []

    if ctl["air_conditioner"] == "cooling":
        actions_en.append("Cool toward 22 C")
        actions_ja.append("22 Cを目標に冷房")
    elif ctl["air_conditioner"] == "heating":
        actions_en.append("Heat toward 22 C")
        actions_ja.append("22 Cを目標に暖房")
    else:
        actions_en.append("Hold HVAC")
        actions_ja.append("空調は維持")

    if ctl["humidity_control"] == "humidifying":
        actions_en.append("Turn humidifier on")
        actions_ja.append("加湿器をオン")
    elif ctl["humidity_control"] == "dehumidifying":
        actions_en.append("Turn dehumidifier on")
        actions_ja.append("除湿器をオン")
    else:
        actions_en.append("Humidity is in range")
        actions_ja.append("湿度は適正範囲")

    actions_en.append(f"Set lighting output near {ctl['lighting_percent']}%")
    actions_ja.append(f"照明出力を約{ctl['lighting_percent']}%に調整")

    return {
        "model": "rule-fallback",
        "summary_en": (
            f"Focus readiness is {record['focus_score']}/100. "
            f"Temperature is {record['temperature']:.1f} C, humidity is {record['humidity']:.0f}%, "
            f"and light is {record['light']:.0f} lx."
        ),
        "summary_ja": (
            f"集中しやすさは{record['focus_score']}/100です。"
            f"温度は{record['temperature']:.1f} C、湿度は{record['humidity']:.0f}%、"
            f"明るさは{record['light']:.0f} lxです。"
        ),
        "actions_en": actions_en,
        "actions_ja": actions_ja,
    }


def gemini_assessment(record: dict[str, Any]) -> dict[str, Any] | None:
    if not GEMINI_API_KEY:
        return None

    prompt = {
        "instruction": (
            "Return only JSON with summary_en, summary_ja, actions_en, actions_ja. "
            "Keep summaries short. actions_en and actions_ja must be arrays of 2-4 strings."
        ),
        "sensor": record,
        "targets": {"temperature_c": 22, "humidity_percent": "40-60", "light_lux": "300-500"},
    }
    query = urlencode({"key": GEMINI_API_KEY})
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?{query}"
    try:
        body = json.dumps(
            {"contents": [{"parts": [{"text": json.dumps(prompt, ensure_ascii=False)}]}]},
            ensure_ascii=False,
        ).encode("utf-8")
        req = Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=8) as res:
            payload = json.loads(res.read().decode("utf-8"))
        text = payload["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            text = text.strip("`")
            text = text.removeprefix("json").strip()
        ai = json.loads(text)
        ai["model"] = GEMINI_MODEL
        return ai
    except Exception as exc:
        print(f"Gemini assessment failed: {exc}")
        return None


def latest_ai(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return fallback_assessment(
            {
                "motion": False,
                "temperature": 0,
                "humidity": 0,
                "light": 0,
                "focus_score": 0,
                "controls": controls({"motion": False, "temperature": 0, "humidity": 0, "light": 0}),
            }
        )
    latest = records[-1]
    if GEMINI_API_KEY and len(records) % AI_EVERY_N_READINGS == 0:
        ai = gemini_assessment(latest)
        if ai:
            return ai
    return fallback_assessment(latest)


@app.route("/api/sensor", methods=["POST"])
def receive_sensor():
    data = request.get_json(force=True, silent=True)
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    record = normalize_record(data)
    append_record(record)
    print(f"[{record['received_at']}] {json.dumps(record, ensure_ascii=False)}")
    return jsonify({"status": "ok", "received_at": record["received_at"], "focus_score": record["focus_score"]}), 200


@app.route("/api/sensor/recent", methods=["GET"])
def recent_sensor_data():
    limit = min(max(request.args.get("limit", default=100, type=int), 1), MAX_HISTORY)
    records = read_records(limit)
    return jsonify({"count": len(records), "records": records}), 200


@app.route("/api/state", methods=["GET"])
def state():
    records = read_records(100)
    if not records:
        return jsonify({"status": "empty", "history": [], "ai": fallback_assessment({
            "motion": False,
            "temperature": 0,
            "humidity": 0,
            "light": 0,
            "focus_score": 0,
            "controls": controls({"motion": False, "temperature": 0, "humidity": 0, "light": 0}),
        })}), 200

    latest = records[-1]
    history = [
        {
            "ts": r["received_at"],
            "temperature": r["temperature"],
            "humidity": r["humidity"],
            "light": r["light"],
            "motion": r["motion"],
            "focus_score": r["focus_score"],
        }
        for r in records[-24:]
    ]
    return jsonify({
        "status": "ok",
        "device": latest["device"],
        "timestamp": latest["received_at"],
        "temperature": latest["temperature"],
        "humidity": latest["humidity"],
        "light": latest["light"],
        "light_raw": latest["light_raw"],
        "led_brightness": latest["led_brightness"],
        "motion": latest["motion"],
        "occupied": latest["motion"],
        "focus_score": latest["focus_score"],
        "controls": latest["controls"],
        "history": history,
        "ai": latest_ai(records),
    }), 200


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"service": "smart-classroom-server", "status": "ok", "log_file": str(LOG_FILE)}), 200


@app.route("/", methods=["GET"])
def dashboard():
    return send_from_directory(ROOT_DIR, DASHBOARD_FILE.name)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False)
