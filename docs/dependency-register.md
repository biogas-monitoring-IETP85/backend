# Dependency & License Register (NFR-019)

| Component | Package / Library | Version / Constraint | License | Purpose |
|---|---|---|---|---|
| Backend | FastAPI | >= 0.115.0 | MIT | Local HTTP REST API & static file serving |
| Backend | Uvicorn | >= 0.32.0 | BSD-3-Clause | ASGI server |
| Backend | Pydantic | >= 2.9.0 | MIT | Request validation & settings |
| Backend | SQLite (`sqlite3`) | Python 3.12 stdlib | Public Domain | Local database persistence |
| Backend Testing | pytest | >= 8.3.0 | MIT | Automated backend/integration verification |
| Backend Testing / Client | httpx | >= 0.28.0 | BSD-3-Clause | FastAPI `TestClient` & optional connectivity check |
| Backend Simulator | requests | >= 2.33.1 | Apache-2.0 | CLI simulator & JSONL replay client |
| Frontend | React (`react`, `react-dom`) | ^19.0.0 | MIT | Component-based dashboard UI |
| Frontend Build | Vite (`vite`, `@vitejs/plugin-react`) | ^6.0.0 / ^4.3.4 | MIT | Dev proxy server (`/api` -> `:8000`) & production bundle (`dist/`) |
| Firmware (Software 1 scope) | PlatformIO + Arduino ESP32 | espressif32 | Apache-2.0 / LGPL-2.1 | Reference ESP32 firmware build & runtime |
| Firmware (Software 1 scope) | OneWire | ^2.3.8 | MIT | 1-Wire bus driver for DS18B20 |
| Firmware (Software 1 scope) | DallasTemperature | ^3.11.0 | MIT | DS18B20 temperature acquisition |
| Firmware (Software 1 scope) | ArduinoJson | ^7.2.0 | MIT | JSON serialization & LittleFS state parsing |
| Firmware (Software 1 scope) | LittleFS | ESP32 Arduino core | BSD-3-Clause | Local flash JSONL buffering |
