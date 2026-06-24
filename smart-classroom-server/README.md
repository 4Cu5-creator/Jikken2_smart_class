# Smart Classroom Server

Small Flask server based on the `iot-server` pattern:

- `POST /api/sensor` receives Arduino JSON.
- `GET /api/sensor/recent` returns logged records.
- `GET /api/state` returns dashboard-ready state.
- `GET /` serves `../smart_classroom_dashboard.html`.

## Install

```powershell
cd smart-classroom-server
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run

```powershell
python server.py
```

Default port is `8080`.

Open:

```text
http://localhost:8080/
```

For Sakura Cloud, you can set port 80 if allowed:

```powershell
$env:PORT="80"
python server.py
```

## Arduino Settings

Use these in your UNO R4 WiFi sketch:

```cpp
const char* SERVER_HOST = "YOUR_SERVER_IP";
const int   SERVER_PORT = 8080;      // or 80 on Sakura Cloud
const char* SERVER_PATH = "/api/sensor";
```

Expected JSON from Arduino:

```json
{
  "device": "uno-r4-001",
  "uptime_ms": 12345,
  "motion": true,
  "temperature": 24.2,
  "humidity": 51.8,
  "light_raw": 612,
  "led_brightness": 103
}
```

The server converts `light_raw` into approximate lux using calibration values in `server.py`.

## Test Without Arduino

```powershell
curl.exe -X POST http://localhost:8080/api/sensor `
  -H "Content-Type: application/json" `
  -d "{\"device\":\"uno-r4-001\",\"motion\":true,\"temperature\":24.2,\"humidity\":51.8,\"light_raw\":612,\"led_brightness\":103}"
```

Then check:

```text
http://localhost:8080/api/state
```

## Optional Free AI

The server works without AI by using rule-based bilingual assessment.

For a free API prototype, Gemini Developer API is the easiest option. Set:

```powershell
$env:GEMINI_API_KEY="YOUR_KEY"
$env:GEMINI_MODEL="gemini-3.1-flash-lite"
python server.py
```

The server only calls Gemini every few readings by default so you do not waste quota.
