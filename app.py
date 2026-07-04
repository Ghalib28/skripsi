# app.py — IMS Seismograph
# Update:
#   - Frontend live waveform dan waveform data memakai SeisplotJS
#   - Tambah endpoint JSON archive: /api/archive/json
#   - Simpan data utama: CSV per jam di data/archive/YYYY/MM/DD/
#   - Export opsional: CSV dan MiniSEED
#   - Endpoint PNG lama tetap disediakan untuk kompatibilitas

from flask import Flask, jsonify, request, Response, send_file, send_from_directory
import threading
import time
import os
import csv
import json
import glob
import io
import math
import subprocess
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime
from collections import deque
#from sensor import auto_sync_rtc

import numpy as np

# ── MQTT (opsional, untuk publish notifikasi/event ke broker) ─────────────────
try:
    import paho.mqtt.client as mqtt
    MQTT_OK = True
except ImportError:
    mqtt = None
    MQTT_OK = False
    print("[WARN] paho-mqtt tidak tersedia — publish MQTT dinonaktifkan")


# ── ObsPy (opsional, hanya untuk export MiniSEED) ─────────────────────────────
try:
    from obspy import Stream, Trace, UTCDateTime
    from obspy.core import Stats
    OBSPY_OK = True
except ImportError:
    OBSPY_OK = False
    print("[WARN] obspy tidak tersedia — export MiniSEED dinonaktifkan")

# ── Hardware ───────────────────────────────────────────────────────────────────
HARDWARE_MODE = False
LCD_READY = False
_hardware_errs = []

def _stub(*args, **kwargs):
    return None

try:
    import sensor as _sensor_mod

    if hasattr(_sensor_mod, "get_acceleration_g"):
        get_acceleration_g = _sensor_mod.get_acceleration_g
    elif hasattr(_sensor_mod, "get_acceleration"):
        def get_acceleration_g():
            x, y, z = _sensor_mod.get_acceleration()
            g_si = 9.80665
            return x / g_si, y / g_si, z / g_si
    else:
        raise ImportError("sensor.py tidak punya get_acceleration_g() maupun get_acceleration()")

    get_raw = _sensor_mod.get_raw
    get_time = _sensor_mod.get_time
except Exception as e:
    _hardware_errs.append(f"sensor: {e}")
    get_acceleration_g = None
    get_raw = None
    get_time = None

try:
    import detector as _detector_mod
    cek_trigger = _detector_mod.cek_trigger
    cek_trigger_detail = getattr(_detector_mod, "cek_trigger_detail", None)
    hitung_pga = _detector_mod.hitung_pga
    hw_hitung_mmi = _detector_mod.hitung_mmi
    hw_get_mmi_label = _detector_mod.get_mmi_label
    reset_detector_state = getattr(_detector_mod, "reset_state", None)

    if hasattr(_detector_mod, "set_config"):
        set_config = _detector_mod.set_config
    else:
        raise ImportError("detector.py tidak punya set_config()")

    if hasattr(_detector_mod, "get_config"):
        get_config = _detector_mod.get_config
    else:
        raise ImportError("detector.py tidak punya get_config()")
except Exception as e:
    _hardware_errs.append(f"detector: {e}")

    _sim_config = {
        "wsta": 0.5,
        "wlta": 5.0,
        "thres_on": 3.0,
        "thres_off": 1.5,
    }

    def set_config(**kw):
        for k, v in kw.items():
            if v is not None and k in _sim_config:
                _sim_config[k] = float(v)

    def get_config():
        return dict(_sim_config)

    cek_trigger_detail = None
    reset_detector_state = None

    def cek_trigger(*args, **kwargs):
        return False, 0.0, None

    def hitung_pga(*args, **kwargs):
        return 0.0

    def hw_hitung_mmi(*args, **kwargs):
        return 0

    def hw_get_mmi_label(*args, **kwargs):
        return "Tidak diketahui"

lcd_normal = lcd_gempa = lcd_message = lcd_init_screen = lcd_standby = lcd_off = _stub
try:
    from lcd_display import (
        lcd_normal,
        lcd_gempa,
        lcd_message,
        lcd_init_screen,
        lcd_standby,
        lcd_off,
    )
    LCD_READY = True
except Exception as e:
    _hardware_errs.append(f"lcd: {e}")

HARDWARE_MODE = (get_acceleration_g is not None and get_raw is not None and get_time is not None and "detector" not in " ".join(_hardware_errs))

if _hardware_errs:
    print("[WARN] Komponen hardware bermasalah:")
    for _msg in _hardware_errs:
        print(f"       - {_msg}")
    if not HARDWARE_MODE:
        print("[WARN] Mode berjalan sebagai SIMULASI karena sensor/detector belum siap.")
# ── Konfigurasi ────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder="static", static_url_path="/static")

SAMPLING_MS = 10
SAMPLING_RATE = 100
GEMPA_DURASI = 10  # detik jeda tanpa trigger untuk mengakhiri status event
EVENT_NOTIFY_DURATION_SEC = 10  # durasi notifikasi LCD + web setelah trigger awal
EVENT_KEEPALIVE_NOTIFY_SEC = 10  # kirim ulang notifikasi saat trigger tetap aktif

NETWORK = "IMS"
STATION = "RASP1"
LOCATION = "00"
SENSOR_LATITUDE = -6.200000
SENSOR_LONGITUDE = 106.816666

FOLDER_ARCHIVE = "data/archive"
FOLDER_EVENT = "data/events"
CONFIG_PATH = "data/config.json"

MQTT_CONFIG_PATH = "data/mqtt_config.json"

# ── Telegram (opsional, notifikasi event gempa) ───────────────────────────────
TELEGRAM_ENABLED = True
TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID = ""
TELEGRAM_TIMEOUT_SEC = 8

G_SI = 9.80665
DT = 1.0 / SAMPLING_RATE
VEL_HP_CUTOFF_HZ = 0.075
VEL_DAMPING = 0.995

# ── State global ───────────────────────────────────────────────────────────────
data_realtime = deque(maxlen=6000)  # ~60 detik buffer untuk live plot

gempa_list = []
is_gempa = False
gempa_info = {}
web_gempa_info = {}
t_start_global = datetime.now()
_stop_event = threading.Event()
sensor_thread = None
sistem_running = False
_offset_z_g = 1.0  # kalibrasi Z (default 1g)

_csv_file = None
_csv_writer = None
_csv_jam_aktif = ""
_csv_path_aktif = ""




# MQTT globals
_mqtt_client = None
_mqtt_connected = False
_mqtt_last_error = ""
_mqtt_lock = threading.Lock()

# LCD runtime state
_lcd_alarm_until_ts = 0.0
_last_lcd_normal_ts = 0.0
_lcd_event_snapshot = {}

# Telegram runtime state
_telegram_last_error = ""


def _compute_stalta_detail_from_buffer(data, cfg=None):
    """
    Hitung detail STA, LTA, dan rasio STA/LTA dari buffer yang sama.
    Rasio final STA / LTA.
    """
    cfg = cfg or get_config()
    nsta = max(1, int(float(cfg.get("wsta", 0.5)) * SAMPLING_RATE))
    nlta = max(1, int(float(cfg.get("wlta", 5.0)) * SAMPLING_RATE))

    arr = np.abs(np.asarray(list(data or []), dtype=float))
    if arr.size < nlta:
        return {
            "sta": 0.0,
            "lta": 0.0,
            "stalta": 0.0,
        }

    arr = arr[-nlta:]
    sta_val = float(np.mean(arr[-nsta:]))
    lta_val = float(np.mean(arr))
    ratio = float(sta_val / lta_val) if lta_val != 0.0 else 0.0

    return {
        "sta": sta_val,
        "lta": lta_val,
        "stalta": ratio,
    }


def _current_stalta_detail():
    """
    Ambil STA, LTA, dan STA/LTA dari sumber buffer yang sama supaya nilainya konsisten.
    """
    try:
        if HARDWARE_MODE and "_detector_mod" in globals():
            if hasattr(_detector_mod, "get_stalta_detail"):
                detail = _detector_mod.get_stalta_detail()
                if isinstance(detail, dict):
                    return {
                        "sta": float(detail.get("sta", 0.0)),
                        "lta": float(detail.get("lta", 0.0)),
                        "stalta": float(detail.get("stalta", 0.0)),
                    }

            if hasattr(_detector_mod, "hitung_stalta_detail") and hasattr(_detector_mod, "data_buffer_z"):
                detail = _detector_mod.hitung_stalta_detail(list(_detector_mod.data_buffer_z))
                if isinstance(detail, dict):
                    return {
                        "sta": float(detail.get("sta", 0.0)),
                        "lta": float(detail.get("lta", 0.0)),
                        "stalta": float(detail.get("stalta", 0.0)),
                    }

            if hasattr(_detector_mod, "data_buffer_z"):
                return _compute_stalta_detail_from_buffer(list(_detector_mod.data_buffer_z), get_config())
    except Exception as exc:
        print(f"[STA/LTA] Detail error: {exc}")

    return {
        "sta": 0.0,
        "lta": 0.0,
        "stalta": 0.0,
    }


def _default_mqtt_config():
    return {
        "enabled": False,
        "host": "localhost",
        "port": "",
        "username": "",
        "password": "",
        "client_id": f"ims-rpi-{os.getpid()}",
        "base_topic": "ims",
        "keepalive": 30,
        "qos_live": 0,
        "qos_alert": 1,
        "live_interval_sec": 1.0,
        "update_interval_sec": 1.0,
        "status_interval_sec": 30.0,
        "retain_status": True,
    }


def _load_mqtt_config():
    cfg = _default_mqtt_config()
    try:
        if os.path.exists(MQTT_CONFIG_PATH):
            with open(MQTT_CONFIG_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
    except Exception as exc:
        print(f"[MQTT] Gagal baca config: {exc}")
    return cfg


def _save_mqtt_config(cfg: dict):
    os.makedirs("data", exist_ok=True)
    with open(MQTT_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def _mqtt_cfg_view():
    cfg = _load_mqtt_config()
    safe = dict(cfg)
    if safe.get("password"):
        safe["password"] = "***"
    safe["connected"] = _mqtt_connected
    safe["available"] = MQTT_OK
    safe["last_error"] = _mqtt_last_error
    return safe


def _telegram_cfg_view():
    token = str(TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = str(TELEGRAM_CHAT_ID or "").strip()
    configured = bool(token and chat_id)
    return {
        "enabled": bool(TELEGRAM_ENABLED),
        "available": True,
        "configured": configured,
        "connected": bool(TELEGRAM_ENABLED and configured),
        "last_error": _telegram_last_error,
    }


def _telegram_send_message(text: str) -> bool:
    global _telegram_last_error

    if not TELEGRAM_ENABLED:
        _telegram_last_error = "Telegram dinonaktifkan"
        return False

    token = str(TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = str(TELEGRAM_CHAT_ID or "").strip()

    if not token or not chat_id:
        _telegram_last_error = "Bot token / chat id belum diisi"
        print("[TELEGRAM] Bot token / chat id belum diisi")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
    }

    data = urllib.parse.urlencode(payload).encode("utf-8")

    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=TELEGRAM_TIMEOUT_SEC) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            ok = ('"ok":true' in body) or ('"ok": true' in body)
            if ok:
                _telegram_last_error = ""
                print("[TELEGRAM] Notifikasi terkirim")
                return True
            _telegram_last_error = body[:200]
            print(f"[TELEGRAM] Response tidak sukses: {body[:200]}")
            return False
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="ignore")
        except Exception:
            detail = str(exc)
        _telegram_last_error = detail
        print(f"[TELEGRAM] HTTPError: {detail}")
        return False
    except Exception as exc:
        _telegram_last_error = str(exc)
        print(f"[TELEGRAM] Gagal kirim pesan: {exc}")
        return False


def _build_telegram_warning(gempa: dict) -> str:
    waktu = gempa.get("waktu", "-")
    pga = gempa.get("pga", gempa.get("pga_g", "-"))
    pgv = gempa.get("pgv", gempa.get("pgv_cm_s", "-"))
    mmi = gempa.get("mmi", "-")
    location = gempa.get("location") if isinstance(gempa.get("location"), dict) else {}
    lat = gempa.get("latitude", location.get("latitude", SENSOR_LATITUDE))
    lon = gempa.get("longitude", location.get("longitude", SENSOR_LONGITUDE))

    try:
        pga = f"{float(pga):.6f}"
    except Exception:
        pga = str(pga)

    try:
        pgv = f"{float(pgv):.6f}"
    except Exception:
        pgv = str(pgv)

    try:
        lat_txt = f"{float(lat):.6f}"
    except Exception:
        lat_txt = str(lat)

    try:
        lon_txt = f"{float(lon):.6f}"
    except Exception:
        lon_txt = str(lon)

    return (
        "⚠ Warning Gempa Terdeteksi\n"
        f"Waktu: {waktu}\n"
        f"PGA: {pga} g\n"
        f"PGV: {pgv} cm/s\n"
        f"MMI: {mmi}\n"
        f"Latitude: {lat_txt}\n"
        f"Longitude: {lon_txt}"
    )


def _mqtt_enabled():
    cfg = _load_mqtt_config()
    return bool(cfg.get("enabled")) and MQTT_OK


def _mqtt_topic(suffix: str) -> str:
    cfg = _load_mqtt_config()
    base = str(cfg.get("base_topic") or "ims").strip("/")
    suffix = str(suffix or "").strip("/")
    return f"{base}/{suffix}" if suffix else base


def _mqtt_status_payload(state="online"):
    location = _get_sensor_location()
    return {
        "station": f"{NETWORK}.{STATION}.{LOCATION}",
        "location": location,
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "sensor": "ADXL345 2g 100Hz",
        "hardware": HARDWARE_MODE,
        "sampling_rate_hz": SAMPLING_RATE,
        "status": state,
        "app_running": sistem_running,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _mqtt_build_payload(
    waktu,
    event,
    pga_g,
    mmi,
    mmi_label,
    stalta,
    x_g,
    y_g,
    z_g,
    event_id=None,
    vx_cm_s=None,
    vy_cm_s=None,
    vz_cm_s=None,
    pgv_cm_s=None,
    mmi_pga=None,
    mmi_pgv=None,
    sta_value=None,
    lta_value=None,
):
    if isinstance(waktu, datetime):
        ts = waktu.strftime("%Y-%m-%d %H:%M:%S")
    else:
        ts = str(waktu)
    cfg = get_config()
    location = _get_sensor_location()

    pga_val = round(float(pga_g), 6)
    payload = {
        "timestamp": ts,
        "waktu": ts,
        "event": event,
        "event_id": event_id,
        "data_event_kejadian": {
            "kejadian": str(event),
            "event_id": event_id,
            "waktu": ts,
            "location": location,
            "latitude": location["latitude"],
            "longitude": location["longitude"],
        },
        "station": f"{NETWORK}.{STATION}.{LOCATION}",
        "location": location,
        "latitude": location["latitude"],
        "longitude": location["longitude"],
        "sensor": "ADXL345 2g 100Hz",
        "hardware": HARDWARE_MODE,
        "sampling_rate_hz": SAMPLING_RATE,
        "x_g": round(float(x_g), 6),
        "y_g": round(float(y_g), 6),
        "z_g": round(float(z_g), 6),
        "pga": pga_val,
        "pga_g": pga_val,
        "mmi": int(mmi),
        "mmi_label": str(mmi_label),
        "mmi_pga": int(mmi_pga) if mmi_pga is not None else None,
        "mmi_pgv": int(mmi_pgv) if mmi_pgv is not None else None,
        "stalta": round(float(stalta), 4),
        "sta_value": round(float(sta_value), 6) if sta_value is not None else None,
        "lta_value": round(float(lta_value), 6) if lta_value is not None else None,
        "sta": round(float(sta_value), 6) if sta_value is not None else None,
        "lta": round(float(lta_value), 6) if lta_value is not None else None,
        "threshold_on": float(cfg.get("thres_on", 0)),
        "threshold_off": float(cfg.get("thres_off", 0)),
    }
    if vx_cm_s is not None:
        payload["vx_cm_s"] = round(float(vx_cm_s), 6)
    if vy_cm_s is not None:
        payload["vy_cm_s"] = round(float(vy_cm_s), 6)
    if vz_cm_s is not None:
        payload["vz_cm_s"] = round(float(vz_cm_s), 6)
    if pgv_cm_s is not None:
        pgv_val = round(float(pgv_cm_s), 6)
        payload["pgv"] = pgv_val
        payload["pgv_cm_s"] = pgv_val
        payload["data_event_kejadian"]["pgv"] = pgv_val
    payload["data_event_kejadian"]["pga"] = pga_val
    return payload


def _mqtt_on_connect(client, userdata, flags, rc, properties=None):  # noqa: ARG001
    global _mqtt_connected, _mqtt_last_error
    _mqtt_connected = (rc == 0)
    if rc == 0:
        _mqtt_last_error = ""
        print("[MQTT] Connected")
        try:
            client.publish(
                _mqtt_topic("status"),
                json.dumps(_mqtt_status_payload("online"), ensure_ascii=False),
                qos=_load_mqtt_config().get("qos_alert", 1),
                retain=bool(_load_mqtt_config().get("retain_status", True)),
            )
        except Exception as exc:
            _mqtt_last_error = str(exc)
            print(f"[MQTT] Publish status gagal: {exc}")
    else:
        _mqtt_last_error = f"connect rc={rc}"
        print(f"[MQTT] Connect gagal rc={rc}")


def _mqtt_on_disconnect(client, userdata, rc, properties=None):  # noqa: ARG001
    global _mqtt_connected, _mqtt_last_error
    _mqtt_connected = False
    if rc != 0:
        _mqtt_last_error = f"disconnect rc={rc}"
        print(f"[MQTT] Disconnect rc={rc}")
    else:
        print("[MQTT] Disconnected")


def _mqtt_ensure_client():
    global _mqtt_client, _mqtt_last_error

    if not _mqtt_enabled():
        return None

    with _mqtt_lock:
        if _mqtt_client is not None:
            return _mqtt_client

        cfg = _load_mqtt_config()
        try:
            if hasattr(mqtt, "CallbackAPIVersion"):
                client = mqtt.Client(
                    callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
                    client_id=cfg.get("client_id") or f"ims-rpi-{os.getpid()}",
                )
            else:
                client = mqtt.Client(client_id=cfg.get("client_id") or f"ims-rpi-{os.getpid()}")
        except Exception:
            client = mqtt.Client(client_id=cfg.get("client_id") or f"ims-rpi-{os.getpid()}")

        if cfg.get("username"):
            client.username_pw_set(cfg.get("username"), cfg.get("password", ""))

        try:
            client.reconnect_delay_set(min_delay=1, max_delay=30)
        except Exception:
            pass

        try:
            client.will_set(
                _mqtt_topic("status"),
                json.dumps(_mqtt_status_payload("offline"), ensure_ascii=False),
                qos=int(cfg.get("qos_alert", 1)),
                retain=bool(cfg.get("retain_status", True)),
            )
        except Exception:
            pass

        client.on_connect = _mqtt_on_connect
        client.on_disconnect = _mqtt_on_disconnect

        client.username_pw_set(cfg.get("username"), cfg.get("password", ""))

        client.tls_set()
        client.tls_insecure_set(False)

        try:
            client.connect_async(
                cfg.get("host", "localhost"),
                int(cfg.get("port", 1883)),
                int(cfg.get("keepalive", 30)),
            )
            client.loop_start()
            _mqtt_client = client
            print(f"[MQTT] Connecting to {cfg.get('host')}:{cfg.get('port')}")
        except Exception as exc:
            _mqtt_last_error = str(exc)
            print(f"[MQTT] Gagal start client: {exc}")
            _mqtt_client = None

        return _mqtt_client


def _mqtt_publish_json(topic_suffix: str, payload: dict, qos=None, retain=False):
    global _mqtt_last_error

    if not _mqtt_enabled():
        return False

    client = _mqtt_ensure_client()
    if client is None:
        return False

    if not _mqtt_connected:
        return False

    cfg = _load_mqtt_config()
    topic = _mqtt_topic(topic_suffix)
    qos = int(cfg.get("qos_alert", 1) if qos is None else qos)

    try:
        info = client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=qos, retain=retain)
        if hasattr(info, "rc") and info.rc != mqtt.MQTT_ERR_SUCCESS:
            _mqtt_last_error = f"publish rc={info.rc}"
            print(f"[MQTT] Publish gagal rc={info.rc} topic={topic}")
            return False
        return True
    except Exception as exc:
        _mqtt_last_error = str(exc)
        print(f"[MQTT] Publish error topic={topic}: {exc}")
        return False


def _mqtt_publish_status(state="online"):
    cfg = _load_mqtt_config()
    return _mqtt_publish_json(
        "status",
        _mqtt_status_payload(state),
        qos=int(cfg.get("qos_alert", 1)),
        retain=bool(cfg.get("retain_status", True)),
    )


def _mqtt_shutdown():
    global _mqtt_client, _mqtt_connected
    if _mqtt_client is None:
        return
    try:
        if _mqtt_connected:
            _mqtt_publish_status("offline")
            time.sleep(0.2)
        _mqtt_client.loop_stop()
        _mqtt_client.disconnect()
    except Exception as exc:
        print(f"[MQTT] Shutdown error: {exc}")
    finally:
        _mqtt_client = None
        _mqtt_connected = False

# ── Utility umum ───────────────────────────────────────────────────────────────
def _safe_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return float(default)


def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return int(default)


def _set_sensor_location(latitude=None, longitude=None):
    global SENSOR_LATITUDE, SENSOR_LONGITUDE
    if latitude is not None:
        SENSOR_LATITUDE = float(latitude)
    if longitude is not None:
        SENSOR_LONGITUDE = float(longitude)


def _get_sensor_location():
    return {
        "latitude": round(float(SENSOR_LATITUDE), 6),
        "longitude": round(float(SENSOR_LONGITUDE), 6),
    }


def _runtime_config_view():
    cfg = dict(get_config())
    cfg.update(_get_sensor_location())
    return cfg


def buat_folder():
    os.makedirs(FOLDER_ARCHIVE, exist_ok=True)
    os.makedirs(FOLDER_EVENT, exist_ok=True)
    os.makedirs("data", exist_ok=True)


def _csv_path(dt: datetime) -> str:
    """data/archive/YYYY/MM/DD/IMS_RASP1_YYYYMMDD_HH.csv"""
    folder = os.path.join(
        FOLDER_ARCHIVE,
        dt.strftime("%Y"),
        dt.strftime("%m"),
        dt.strftime("%d"),
    )
    os.makedirs(folder, exist_ok=True)
    fname = f"IMS_RASP1_{dt.strftime('%Y%m%d_%H')}.csv"
    return os.path.join(folder, fname)


def _archive_csv_path(dt: datetime, hour: str) -> str:
    folder = os.path.join(
        FOLDER_ARCHIVE,
        dt.strftime("%Y"),
        dt.strftime("%m"),
        dt.strftime("%d"),
    )
    return os.path.join(folder, f"IMS_RASP1_{dt.strftime('%Y%m%d')}_{hour}.csv")


def _buka_csv(path: str):
    global _csv_file, _csv_writer
    if _csv_file:
        try:
            _csv_file.flush()
            _csv_file.close()
        except Exception:
            pass
    is_baru = not os.path.exists(path)
    _csv_file = open(path, "a", newline="", encoding="utf-8")
    _csv_writer = csv.writer(_csv_file)
    if is_baru:
        _csv_writer.writerow(["tanggal", "waktu", "X_g", "Y_g", "Z_g", "stalta", "pga_g", "mmi", "VX_cm_s", "VY_cm_s", "VZ_cm_s", "PGV_cm_s"])
    print(f"[CSV] File aktif: {path}")
    return _csv_writer


def _tutup_csv():
    global _csv_file, _csv_writer
    if _csv_file:
        try:
            _csv_file.flush()
            _csv_file.close()
        except Exception:
            pass
        _csv_file = None
        _csv_writer = None



def _simpan_event(
    waktu: datetime,
    pga_g: float,
    mmi: int,
    mmi_lbl: str,
    pgv_cm_s: float | None = None,
    mmi_pga: int | None = None,
    mmi_pgv: int | None = None,
    sta_value: float | None = None,
    lta_value: float | None = None,
    stalta: float | None = None,
    event_type: str | None = None,
    session_id: str | None = None,
    alert_id: str | None = None,
):
    location = _get_sensor_location()
    event = {
        "waktu": waktu.strftime("%Y-%m-%d %H:%M:%S"),
        "pga_g": round(float(pga_g), 6),
        "mmi": int(mmi),
        "mmi_label": mmi_lbl,
        "location": location,
        "latitude": location["latitude"],
        "longitude": location["longitude"],
    }
    if event_type:
        event["event_type"] = str(event_type)
    if session_id:
        event["session_id"] = str(session_id)
    if alert_id:
        event["alert_id"] = str(alert_id)
        event["event_id"] = str(alert_id)
    elif session_id:
        event["event_id"] = str(session_id)

    if pgv_cm_s is not None:
        event["pgv_cm_s"] = round(float(pgv_cm_s), 6)
    if mmi_pga is not None:
        event["mmi_pga"] = int(mmi_pga)
    if mmi_pgv is not None:
        event["mmi_pgv"] = int(mmi_pgv)
    if sta_value is not None:
        event["sta_value"] = round(float(sta_value), 6)
        event["sta"] = round(float(sta_value), 6)
    if lta_value is not None:
        event["lta_value"] = round(float(lta_value), 6)
        event["lta"] = round(float(lta_value), 6)
    if stalta is not None:
        event["stalta"] = round(float(stalta), 4)

    gempa_list.append(event)
    folder = os.path.join(FOLDER_EVENT, waktu.strftime("%Y"), waktu.strftime("%m"))
    os.makedirs(folder, exist_ok=True)

    fname_parts = [waktu.strftime("%Y%m%d_%H%M%S_%f")]
    if alert_id:
        fname_parts.append(str(alert_id).replace(":", "-"))
    elif session_id:
        fname_parts.append(str(session_id).replace(":", "-"))
    fname = os.path.join(folder, "_".join(fname_parts) + ".json")

    with open(fname, "w", encoding="utf-8") as f:
        json.dump(event, f, indent=2)

    print(
        f"[GEMPA] {event['waktu']} "
        f"TYPE={event.get('event_type', 'trigger_on')} "
        f"PGA={float(pga_g):.6f}g "
        f"PGV={float(pgv_cm_s or 0):.6f}cm/s "
        f"MMI={int(mmi)} (PGA={int(mmi_pga or 0)}, PGV={int(mmi_pgv or 0)})"
    )




def _label_mmi(mmi: int) -> str:
    labels = {
        0: "Tidak terasa",
        1: "Tidak terasa",
        2: "Lemah",
        3: "Lemah",
        4: "Ringan",
        5: "Biasa/Sedang",
        6: "Kuat",
        7: "Sangat Kuat",
        8: "Parah",
        9: "Sangat Parah",
        10: "Ekstrem",
    }
    return labels.get(int(mmi), "Tidak diketahui")


# PGA pada gambar memakai satuan %g, sedangkan aplikasi menyimpan PGA dalam g.
# Karena itu dipakai ambang batas dalam g:
#   <0.0017, 0.0017-0.014, 0.014-0.039, 0.039-0.092, 0.092-0.18,
#   0.18-0.34, 0.34-0.65, 0.65-1.24, >1.24
_MMI_PGA_TABLE_G = [
    (1.24, 10),
    (0.65, 9),
    (0.34, 8),
    (0.18, 7),
    (0.092, 6),
    (0.039, 5),
    (0.014, 4),
    (0.0017, 2),
    (0.0, 1),
]

# PGV pada gambar memakai cm/s.
_MMI_PGV_TABLE_CM_S = [
    (118.0, 10),
    (60.0, 9),
    (31.0, 8),
    (16.0, 7),
    (8.1, 6),
    (3.4, 5),
    (1.1, 4),
    (0.1, 2),
    (0.0, 1),
]


def _lookup_mmi(value: float, table) -> int:
    v = max(float(value or 0.0), 0.0)
    for batas, mmi in table:
        if v >= batas:
            return int(mmi)
    return 1


def _hitung_mmi_from_pga(pga_g: float) -> int:
    return _lookup_mmi(pga_g, _MMI_PGA_TABLE_G)


def _hitung_mmi_from_pgv(pgv_cm_s: float) -> int:
    return _lookup_mmi(pgv_cm_s, _MMI_PGV_TABLE_CM_S)


def _hitung_mmi_dual_detail(pga_g: float, pgv_cm_s: float | None = None):
    mmi_pga = _hitung_mmi_from_pga(pga_g)
    mmi_pgv = _hitung_mmi_from_pgv(0.0 if pgv_cm_s is None else pgv_cm_s)
    mmi = max(int(mmi_pga), int(mmi_pgv))
    return mmi_pga, mmi_pgv, mmi


def _hitung_mmi(pga_g: float, pgv_cm_s: float | None = None) -> int:
    return _hitung_mmi_dual_detail(pga_g, pgv_cm_s)[2]


def hitung_mmi_local(pga_g: float, pgv_cm_s: float | None = None) -> int:
    if HARDWARE_MODE:
        try:
            return int(hw_hitung_mmi(pga_g, pgv_cm_s))
        except TypeError:
            pass
        except Exception:
            pass
    return _hitung_mmi(pga_g, pgv_cm_s)


def get_mmi_label_local(mmi: int) -> str:
    if HARDWARE_MODE:
        try:
            return hw_get_mmi_label(mmi)
        except Exception:
            pass
    return _label_mmi(mmi)


def _compute_pga_g(x_g: float, y_g: float, z_rel_g: float) -> float:
    """
    Magnitudo percepatan sintetis 3-sumbu per sampel dalam satuan g
    sesuai teori Liu:
        a(ti) = sqrt(ax^2 + ay^2 + az^2)
    """
    xg = float(x_g)
    yg = float(y_g)
    zg = float(z_rel_g)
    return float(np.sqrt((xg ** 2) + (yg ** 2) + (zg ** 2)))


def simulasi_data():
    simulasi_data.t += 0.01
    x = float(np.sin(simulasi_data.t * 2.3) * 0.002 + np.random.normal(0, 0.0005))
    y = float(np.cos(simulasi_data.t * 1.7) * 0.002 + np.random.normal(0, 0.0005))
    z = float(1.0 + np.sin(simulasi_data.t * 0.8) * 0.001 + np.random.normal(0, 0.0003))
    return x, y, z


simulasi_data.t = 0.0


def _baseline_removed_axis(arr):
    arr = np.asarray(arr, dtype=float)
    if arr.size == 0:
        return arr
    return arr - float(np.median(arr))


def _highpass_integrate_to_velocity_cm_s(acc_dyn_g, sample_rate=SAMPLING_RATE, cutoff_hz=VEL_HP_CUTOFF_HZ):
    arr = np.asarray(acc_dyn_g, dtype=float)
    if arr.size == 0:
        return np.array([], dtype=np.float32)

    acc = arr * G_SI
    dt = 1.0 / float(sample_rate)
    rc = 1.0 / (2.0 * np.pi * max(float(cutoff_hz), 1e-6))
    alpha = rc / (rc + dt)

    hp = np.zeros_like(acc)
    prev_x = float(acc[0])
    prev_y = 0.0
    for i, x in enumerate(acc):
        if i == 0:
            hp[i] = 0.0
            continue
        prev_y = alpha * (prev_y + float(x) - prev_x)
        hp[i] = prev_y
        prev_x = float(x)

    vel = np.cumsum(hp) * dt * 100.0  # cm/s
    if vel.size > 1:
        vel = vel - np.linspace(float(vel[0]), float(vel[-1]), vel.size)
    return vel.astype(np.float32)


def _compute_velocity_components_cm_s(x_vals_g, y_vals_g, z_vals_g, sample_rate=SAMPLING_RATE):
    x_dyn = _baseline_removed_axis(x_vals_g)
    y_dyn = _baseline_removed_axis(y_vals_g)
    z_dyn = _baseline_removed_axis(z_vals_g)

    vx = _highpass_integrate_to_velocity_cm_s(x_dyn, sample_rate=sample_rate)
    vy = _highpass_integrate_to_velocity_cm_s(y_dyn, sample_rate=sample_rate)
    vz = _highpass_integrate_to_velocity_cm_s(z_dyn, sample_rate=sample_rate)
    pgv = np.sqrt((vx ** 2) + (vy ** 2) + (vz ** 2)).astype(np.float32)
    return vx, vy, vz, pgv


def _attach_velocity_rows(rows, sample_rate=SAMPLING_RATE):
    rows = [dict(r) for r in (rows or [])]
    if not rows:
        return rows

    has_velocity = any(
        ("VX_cm_s" in r) or ("vx" in r) or ("VY_cm_s" in r) or ("vy" in r) or ("VZ_cm_s" in r) or ("vz" in r)
        for r in rows
    )
    if has_velocity:
        for r in rows:
            vx = _safe_float(r.get("VX_cm_s", r.get("vx", 0)))
            vy = _safe_float(r.get("VY_cm_s", r.get("vy", 0)))
            vz = _safe_float(r.get("VZ_cm_s", r.get("vz", 0)))
            r["vx"] = round(float(vx), 6)
            r["vy"] = round(float(vy), 6)
            r["vz"] = round(float(vz), 6)
            r["pgv"] = round(float(r.get("PGV_cm_s", r.get("pgv", np.sqrt((vx ** 2) + (vy ** 2) + (vz ** 2))))), 6)
        return rows

    x_vals = np.array([_safe_float(r.get("X_g", r.get("x", 0))) for r in rows], dtype=float)
    y_vals = np.array([_safe_float(r.get("Y_g", r.get("y", 0))) for r in rows], dtype=float)
    z_vals = np.array([_safe_float(r.get("Z_g", r.get("z", 0))) for r in rows], dtype=float)

    vx, vy, vz, pgv = _compute_velocity_components_cm_s(x_vals, y_vals, z_vals, sample_rate=sample_rate)
    for i, r in enumerate(rows):
        r["vx"] = round(float(vx[i]), 6)
        r["vy"] = round(float(vy[i]), 6)
        r["vz"] = round(float(vz[i]), 6)
        r["pgv"] = round(float(pgv[i]), 6)
    return rows


class LiveVelocityEstimator:
    def __init__(self, sample_rate=SAMPLING_RATE, damping=VEL_DAMPING):
        self.sample_rate = float(sample_rate)
        self.dt = 1.0 / self.sample_rate
        self.damping = float(damping)
        self.alpha = 0.015
        self.baseline = {"x": 0.0, "y": 0.0, "z": 0.0}
        self.velocity = {"x": 0.0, "y": 0.0, "z": 0.0}

    def reset(self):
        for key in self.baseline:
            self.baseline[key] = 0.0
            self.velocity[key] = 0.0

    def update(self, x_g, y_g, z_dyn_g):
        for key, val in {"x": x_g, "y": y_g, "z": z_dyn_g}.items():
            val = float(val)
            self.baseline[key] = ((1.0 - self.alpha) * self.baseline[key]) + (self.alpha * val)
            dyn_mps2 = (val - self.baseline[key]) * G_SI
            self.velocity[key] = (self.velocity[key] + (dyn_mps2 * self.dt * 100.0)) * self.damping

        vx = float(self.velocity["x"])
        vy = float(self.velocity["y"])
        vz = float(self.velocity["z"])
        pgv = float(np.sqrt((vx ** 2) + (vy ** 2) + (vz ** 2)))
        return vx, vy, vz, pgv


def _render_seismo_png(times, x_data, y_data, z_data, title="", dpi=100, figsize=(11, 5.5)):
    """
    Endpoint kompatibilitas lama (PNG), tidak dipakai frontend baru.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker as ticker
    from matplotlib.gridspec import GridSpec

    colors = {"X": "#4f8ef7", "Y": "#2dd4bf", "Z": "#f43f5e"}
    bg, ax_bg, grid = "#0d1117", "#161b22", "#21262d"
    tick, label = "#6e7681", "#8b949e"

    n = len(times)
    if not n:
        fig, ax = plt.subplots(figsize=(10, 3), facecolor=bg)
        ax.text(0.5, 0.5, "Tidak ada data", ha="center", va="center", color=tick, fontsize=12, transform=ax.transAxes)
        ax.axis("off")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=dpi, bbox_inches="tight", facecolor=bg)
        plt.close(fig)
        buf.seek(0)
        return buf.read()

    idx = np.arange(n)
    fig = plt.figure(figsize=figsize, facecolor=bg, dpi=dpi)
    fig.subplots_adjust(hspace=0.06, left=0.07, right=0.985, top=0.93, bottom=0.10)
    gs = GridSpec(3, 1, figure=fig, hspace=0.06)

    datasets = [
        ("X", x_data, colors["X"]),
        ("Y", y_data, colors["Y"]),
        ("Z", z_data, colors["Z"]),
    ]

    for i, (lbl, data, col) in enumerate(datasets):
        ax = fig.add_subplot(gs[i])
        ax.set_facecolor(ax_bg)
        arr = np.array(data, dtype=float)

        ax.fill_between(idx, arr, 0, where=(arr >= 0), color=col, alpha=0.18)
        ax.fill_between(idx, arr, 0, where=(arr < 0), color=col, alpha=0.18)
        ax.plot(idx, arr, color=col, linewidth=0.85, antialiased=True)
        ax.axhline(0, color=grid, linewidth=0.6)

        ax.set_xlim(0, max(n - 1, 1))
        ax.tick_params(axis="both", colors=tick, labelsize=7.5, length=3, width=0.5)
        ax.yaxis.set_major_formatter(ticker.FormatStrFormatter("%.5f"))
        ax.yaxis.set_major_locator(ticker.MaxNLocator(nbins=3))
        for sp in ax.spines.values():
            sp.set_edgecolor(grid)
            sp.set_linewidth(0.5)
        ax.grid(axis="y", color=grid, linewidth=0.35, linestyle="--", alpha=0.7)

        ax.set_ylabel(f"{lbl} (g)", color=col, fontsize=8.5, fontweight="semibold", labelpad=4)

        ch = {"X": "HHX", "Y": "HHY", "Z": "HHZ"}[lbl]
        ax.text(
            0.997,
            0.88,
            f"{NETWORK}.{STATION}.{LOCATION}.{ch}",
            transform=ax.transAxes,
            ha="right",
            va="top",
            color=col,
            fontsize=7.5,
            fontfamily="monospace",
            alpha=0.85,
        )

        pga = float(np.abs(arr).max()) if len(arr) else 0
        ax.text(
            0.003,
            0.88,
            f"PGA={pga:.5f}g",
            transform=ax.transAxes,
            ha="left",
            va="top",
            color=col,
            fontsize=7,
            fontfamily="monospace",
            alpha=0.80,
        )

        if i < 2:
            ax.set_xticklabels([])
        else:
            n_ticks = min(9, n)
            tick_pos = np.linspace(0, n - 1, n_ticks, dtype=int)
            tick_lbl = [times[j] if j < len(times) else "" for j in tick_pos]
            ax.set_xticks(tick_pos)
            ax.set_xticklabels(tick_lbl, fontsize=7.5, color=tick, fontfamily="monospace", rotation=0)

    fig.suptitle(title, color=label, fontsize=8.5, fontfamily="monospace", y=0.975)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, bbox_inches="tight", facecolor=bg)
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def _read_archive_rows(fpath: str):
    rows = []
    with open(fpath, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)
    return rows


def _segment_bounds(total_rows: int, t_start: float, t_end: float):
    si = max(0, int(max(0, t_start) * SAMPLING_RATE))
    if t_end is None:
        ei = total_rows
    else:
        ei = min(total_rows, int(max(0, t_end) * SAMPLING_RATE))
    if ei < si:
        ei = si
    return si, ei


def _stats(vals):
    arr = np.array([v for v in vals if v is not None], dtype=float)
    if arr.size == 0:
        return {}
    return {
        "min": round(float(arr.min()), 6),
        "max": round(float(arr.max()), 6),
        "avg": round(float(arr.mean()), 6),
        "std": round(float(arr.std()), 6),
        "npts": int(arr.size),
    }


# ── Sensor thread ──────────────────────────────────────────────────────────────

def _build_runtime_event_snapshot(
    waktu,
    event_id,
    pga_g,
    pgv_cm_s,
    mmi,
    mmi_lbl,
    stalta_val,
    sta_val,
    lta_val,
    alert_id=None,
    event_type=None,
):
    event_location = _get_sensor_location()
    snap = {
        "event_id": event_id,
        "waktu": waktu.strftime("%Y-%m-%d %H:%M:%S"),
        "location": event_location,
        "latitude": event_location["latitude"],
        "longitude": event_location["longitude"],
        "pga": float(pga_g),
        "pgv": float(pgv_cm_s),
        "mmi": int(mmi),
        "mmi_label": mmi_lbl,
        "sta_value": float(sta_val),
        "lta_value": float(lta_val),
        "stalta": float(stalta_val),
    }
    snap["mmi_pga"] = int(_hitung_mmi_from_pga(float(pga_g)))
    snap["mmi_pgv"] = int(_hitung_mmi_from_pgv(float(pgv_cm_s)))
    if alert_id:
        snap["alert_id"] = str(alert_id)
    if event_type:
        snap["event_type"] = str(event_type)
    return snap


def _activate_alert_window(snapshot: dict):
    global _lcd_alarm_until_ts, _lcd_event_snapshot
    _lcd_alarm_until_ts = time.time() + float(EVENT_NOTIFY_DURATION_SEC)
    _lcd_event_snapshot = dict(snapshot or {})


def loop_sensor(stop_event: threading.Event):
    global is_gempa, gempa_info, web_gempa_info
    global _csv_file, _csv_writer, _csv_jam_aktif, _csv_path_aktif
    global _offset_z_g, _lcd_alarm_until_ts, _last_lcd_normal_ts, _lcd_event_snapshot

    writer = None
    _csv_jam_aktif = ""
    waktu_gempa_terakhir = None
    flush_counter = 0
    current_event_id = None
    last_live_publish_ts = 0.0
    last_update_publish_ts = 0.0
    last_status_publish_ts = 0.0
    last_event_notify_ts = 0.0
    local_alert_counter = 0
    prev_trigger_state = False
    velocity_estimator = LiveVelocityEstimator(sample_rate=SAMPLING_RATE)
    _lcd_alarm_until_ts = 0.0
    _lcd_event_snapshot = {}

    # ── [TEST #2] Log sensor berkala ──────────────────────────────────────────
    # Cetak data X/Y/Z setiap 5 detik agar tidak membanjiri terminal,
    # sekaligus membuktikan sensor membaca data secara terus-menerus.
    _sensor_log_counter = 0
    _SENSOR_LOG_EVERY   = SAMPLING_RATE * 5   # setiap 500 sampel = ~5 detik

    print("[SENSOR] Loop dimulai")

    while not stop_event.is_set():
        try:
            t0 = time.time()
            waktu = get_time() if HARDWARE_MODE else datetime.now()

            # Baca sensor
            if HARDWARE_MODE:
                x_g, y_g, z_g = get_acceleration_g()
                raw_x, raw_y, raw_z = get_raw()  # noqa: F841
            else:
                x_g, y_g, z_g = simulasi_data()
                raw_x = raw_y = 0
                raw_z = x_g / 0.0038283 if x_g else 0

            z_rel = z_g - _offset_z_g  # Z relatif ~0 saat diam
            vx_cm_s, vy_cm_s, vz_cm_s, pgv_cm_s = velocity_estimator.update(x_g, y_g, z_rel)

            # Deteksi
            pga_g = hitung_pga(x_g, y_g, z_rel, offset_z=0.0)
            mmi_pga, mmi_pgv, mmi = _hitung_mmi_dual_detail(pga_g, pgv_cm_s)
            mmi_lbl = get_mmi_label_local(mmi)

            rising_edge = False
            falling_edge = False

            if HARDWARE_MODE:
                if callable(cek_trigger_detail):
                    trig = cek_trigger_detail(x_g * G_SI, y_g * G_SI, z_rel * G_SI, waktu)
                    triggered = bool(trig.get("triggered", False))
                    stalta_val = float(trig.get("stalta", 0.0))
                    rising_edge = bool(trig.get("rising_edge", False))
                    falling_edge = bool(trig.get("falling_edge", False))
                    sta_val = float(trig.get("sta", 0.0))
                    lta_val = float(trig.get("lta", 0.0))
                else:
                    triggered, stalta_val, _ = cek_trigger(x_g * G_SI, y_g * G_SI, z_rel * G_SI, waktu)
                    stalta_detail = _current_stalta_detail()
                    sta_val = float(stalta_detail.get("sta", 0.0))
                    lta_val = float(stalta_detail.get("lta", 0.0))
                    stalta_val = float(stalta_detail.get("stalta", stalta_val))
                    rising_edge = bool(triggered and not prev_trigger_state)
                    falling_edge = bool((not triggered) and prev_trigger_state)
            else:
                cfg = get_config()
                stalta_val = abs(z_rel) * 100
                triggered = stalta_val > cfg["thres_on"]
                sta_val = 0.0
                lta_val = 0.0
                rising_edge = bool(triggered and not prev_trigger_state)
                falling_edge = bool((not triggered) and prev_trigger_state)

            prev_trigger_state = bool(triggered)

            # Update LCD:
            # - tampilkan alarm gempa hanya selama EVENT_NOTIFY_DURATION_SEC detik
            # - setelah itu kembali ke tampilan normal walau event backend masih aktif
            now_ts = time.time()
            lcd_alarm_active = bool(_lcd_event_snapshot) and (now_ts < _lcd_alarm_until_ts)
            if HARDWARE_MODE and sistem_running:
                if lcd_alarm_active:
                    if (now_ts - _last_lcd_normal_ts) >= 0.8:
                        try:
                            waktu_lcd = get_time()
                            lcd_gempa(
                                waktu_lcd,
                                float(_lcd_event_snapshot.get("pga", gempa_info.get("pga", pga_g))),
                                int(_lcd_event_snapshot.get("mmi", gempa_info.get("mmi", mmi))),
                            )
                            _last_lcd_normal_ts = now_ts
                        except Exception as exc:
                            print(f"[LCD] gempa update error: {exc}")
                else:
                    if (now_ts - _last_lcd_normal_ts) >= 1.0:
                        try:
                            waktu_lcd = get_time()
                            lcd_normal(waktu_lcd)
                            _last_lcd_normal_ts = now_ts
                        except Exception as exc:
                            print(f"[LCD] normal error: {exc}")

            # Buffer realtime
            data_point = {
                "tanggal": waktu.strftime("%Y-%m-%d"),
                "waktu": waktu.strftime("%H:%M:%S.") + f"{waktu.microsecond // 10000:02d}",
                "x": round(float(x_g), 6),
                "y": round(float(y_g), 6),
                "z": round(float(z_g), 6),
                "vx": round(float(vx_cm_s), 6),
                "vy": round(float(vy_cm_s), 6),
                "vz": round(float(vz_cm_s), 6),
                "pgv": round(float(pgv_cm_s), 6),
                "mmi_pga": int(mmi_pga),
                "mmi_pgv": int(mmi_pgv),
                "sta_value": round(float(sta_val), 6),
                "lta_value": round(float(lta_val), 6),
                "sta": round(float(sta_val), 6),
                "lta": round(float(lta_val), 6),
                "stalta": round(float(stalta_val), 4),
                "pga": round(float(pga_g), 6),
                "mmi": int(mmi),
                "mmi_label": mmi_lbl,
                "raw_x": int(raw_x),
                "raw_y": int(raw_y),
                "raw_z": int(raw_z),
            }
            data_realtime.append(data_point)

            # ── [TEST #2] Log sensor berkala (setiap ~5 detik) ───────────────
            # Membuktikan sensor membaca X/Y/Z secara terus-menerus.
            # Tidak dicetak setiap sampel (100 Hz) agar terminal tidak banjir.
            _sensor_log_counter += 1
            if _sensor_log_counter >= _SENSOR_LOG_EVERY:
                _sensor_log_counter = 0
                print(
                    f"[TEST #2][ADXL345] {waktu.strftime('%H:%M:%S')} | "
                    f"X={x_g:+.4f}g  Y={y_g:+.4f}g  Z={z_g:+.4f}g | "
                    f"PGA={pga_g:.4f}g  STA/LTA={stalta_val:.3f}  MMI={mmi}"
                )
                # [TEST #3] LCD — konfirmasi tampilan normal masih berjalan
                if HARDWARE_MODE and not triggered:
                    print(
                        f"[TEST #3][LCD] Tampilan normal: "
                        f"{waktu.strftime('%d/%m/%Y')} | {waktu.strftime('%H:%M:%S')} NORMAL"
                    )
                # [TEST #5] RTC — konfirmasi waktu RTC masih terbaca tiap 5 detik
                if HARDWARE_MODE:
                    try:
                        rtc_check = get_time()
                        sys_check  = datetime.now()
                        drift = abs((sys_check - rtc_check).total_seconds())
                        print(
                            f"[TEST #5][RTC]    Waktu RTC: {rtc_check.strftime('%H:%M:%S')} | "
                            f"Selisih drift: {drift:.1f}s"
                        )
                    except Exception as rtc_exc:
                        print(f"[TEST #5][RTC]    Error baca RTC: {rtc_exc}")

            now_ts = time.time()
            mqtt_cfg = _load_mqtt_config()

            # Publish live 1 detik sekali (ringkas)
            if _mqtt_enabled() and (now_ts - last_live_publish_ts) >= float(mqtt_cfg.get("live_interval_sec", 1.0)):
                live_payload = _mqtt_build_payload(
                    waktu=waktu,
                    event="live",
                    pga_g=pga_g,
                    mmi=mmi,
                    mmi_label=mmi_lbl,
                    stalta=stalta_val,
                    x_g=x_g,
                    y_g=y_g,
                    z_g=z_g,
                    event_id=current_event_id,
                    vx_cm_s=vx_cm_s,
                    vy_cm_s=vy_cm_s,
                    vz_cm_s=vz_cm_s,
                    pgv_cm_s=pgv_cm_s,
                    mmi_pga=mmi_pga,
                    mmi_pgv=mmi_pgv,
                    sta_value=sta_val,
                    lta_value=lta_val,
                )
                live_payload["raw_x"] = int(raw_x)
                live_payload["raw_y"] = int(raw_y)
                live_payload["raw_z"] = int(raw_z)
                _mqtt_publish_json("live", live_payload, qos=int(mqtt_cfg.get("qos_live", 0)), retain=False)
                last_live_publish_ts = now_ts

            # Trigger gempa
            if triggered:
                waktu_gempa_terakhir = waktu
                session_started = False

                if not is_gempa:
                    current_event_id = waktu.strftime("%Y%m%d-%H%M%S")
                    local_alert_counter = 0
                    is_gempa = True
                    session_started = True
                    # ── [TEST #2][TEST #3] Log trigger ON ─────────────────────
                    print("=" * 56)
                    print(f"[TEST #2][TRIGGER ON]  Getaran terdeteksi!")
                    print(f"  Waktu         : {waktu.strftime('%Y-%m-%d %H:%M:%S')}")
                    print(f"  STA/LTA       : {stalta_val:.4f}  (threshold={get_config()['thres_on']})")
                    print(f"  STA           : {sta_val:.6f}   LTA: {lta_val:.6f}")
                    print(f"  PGA saat ini  : {pga_g:.6f} g")
                    print(f"  PGV saat ini  : {pgv_cm_s:.6f} cm/s")
                    print(f"  MMI           : {mmi} ({mmi_lbl})")
                    print(f"  Event ID      : {current_event_id}")
                    print(f"[TEST #3][LCD]  Menampilkan: PGA:{pga_g:.4f}g | MMI:{mmi}")
                    print("=" * 56)

                # Update state event aktif (maksimum disimpan per sesi)
                if not gempa_info or session_started:
                    gempa_info = _build_runtime_event_snapshot(
                        waktu=waktu,
                        event_id=current_event_id,
                        pga_g=pga_g,
                        pgv_cm_s=pgv_cm_s,
                        mmi=mmi,
                        mmi_lbl=mmi_lbl,
                        stalta_val=stalta_val,
                        sta_val=sta_val,
                        lta_val=lta_val,
                    )
                else:
                    gempa_info["pga"] = float(max(gempa_info.get("pga", 0.0), pga_g))
                    gempa_info["pgv"] = float(max(gempa_info.get("pgv", 0.0), pgv_cm_s))
                    gempa_info["mmi_pga"] = int(_hitung_mmi_from_pga(gempa_info["pga"]))
                    gempa_info["mmi_pgv"] = int(_hitung_mmi_from_pgv(gempa_info["pgv"]))
                    gempa_info["mmi"] = int(_hitung_mmi(gempa_info["pga"], gempa_info["pgv"]))
                    gempa_info["mmi_label"] = get_mmi_label_local(gempa_info["mmi"])
                    gempa_info["sta_value"] = float(sta_val)
                    gempa_info["lta_value"] = float(lta_val)
                    gempa_info["stalta"] = float(stalta_val)
                    gempa_info["waktu"] = waktu.strftime("%Y-%m-%d %H:%M:%S")
                    loc = _get_sensor_location()
                    gempa_info["location"] = loc
                    gempa_info["latitude"] = loc["latitude"]
                    gempa_info["longitude"] = loc["longitude"]

                web_gempa_info = dict(gempa_info)

                notify_reason = None
                if session_started:
                    notify_reason = "trigger_on"
                elif rising_edge:
                    notify_reason = "trigger_retrigger"
                elif (now_ts - last_event_notify_ts) >= float(EVENT_KEEPALIVE_NOTIFY_SEC):
                    notify_reason = "trigger_keepalive"

                if notify_reason:
                    local_alert_counter += 1
                    alert_id = current_event_id if local_alert_counter == 1 else f"{current_event_id}-{local_alert_counter:03d}"

                    alert_snapshot = _build_runtime_event_snapshot(
                        waktu=waktu,
                        event_id=current_event_id,
                        pga_g=gempa_info.get("pga", pga_g),
                        pgv_cm_s=gempa_info.get("pgv", pgv_cm_s),
                        mmi=gempa_info.get("mmi", mmi),
                        mmi_lbl=gempa_info.get("mmi_label", mmi_lbl),
                        stalta_val=gempa_info.get("stalta", stalta_val),
                        sta_val=gempa_info.get("sta_value", sta_val),
                        lta_val=gempa_info.get("lta_value", lta_val),
                        alert_id=alert_id,
                        event_type=notify_reason,
                    )

                    _activate_alert_window(alert_snapshot)
                    web_gempa_info.update(alert_snapshot)

                    _simpan_event(
                        waktu,
                        gempa_info.get("pga", pga_g),
                        gempa_info.get("mmi", mmi),
                        gempa_info.get("mmi_label", mmi_lbl),
                        pgv_cm_s=gempa_info.get("pgv", pgv_cm_s),
                        mmi_pga=gempa_info.get("mmi_pga", mmi_pga),
                        mmi_pgv=gempa_info.get("mmi_pgv", mmi_pgv),
                        sta_value=gempa_info.get("sta_value", sta_val),
                        lta_value=gempa_info.get("lta_value", lta_val),
                        stalta=gempa_info.get("stalta", stalta_val),
                        event_type=notify_reason,
                        session_id=current_event_id,
                        alert_id=alert_id,
                    )

                    topic_suffix = {
                        "trigger_on": "event/start",
                        "trigger_retrigger": "event/retrigger",
                        "trigger_keepalive": "event/keepalive",
                    }.get(notify_reason, "event/start")

                    alert_payload = _mqtt_build_payload(
                        waktu=waktu,
                        event=notify_reason,
                        pga_g=gempa_info.get("pga", pga_g),
                        mmi=gempa_info.get("mmi", mmi),
                        mmi_label=gempa_info.get("mmi_label", mmi_lbl),
                        stalta=gempa_info.get("stalta", stalta_val),
                        x_g=x_g,
                        y_g=y_g,
                        z_g=z_g,
                        event_id=current_event_id,
                        vx_cm_s=vx_cm_s,
                        vy_cm_s=vy_cm_s,
                        vz_cm_s=vz_cm_s,
                        pgv_cm_s=gempa_info.get("pgv", pgv_cm_s),
                        mmi_pga=gempa_info.get("mmi_pga", mmi_pga),
                        mmi_pgv=gempa_info.get("mmi_pgv", mmi_pgv),
                        sta_value=gempa_info.get("sta_value", sta_val),
                        lta_value=gempa_info.get("lta_value", lta_val),
                    )
                    alert_payload["alert_id"] = alert_id
                    alert_payload["session_id"] = current_event_id
                    alert_payload["notify_reason"] = notify_reason
                    alert_payload["raw_x"] = int(raw_x)
                    alert_payload["raw_y"] = int(raw_y)
                    alert_payload["raw_z"] = int(raw_z)
                    _mqtt_publish_json(topic_suffix, alert_payload, qos=int(mqtt_cfg.get("qos_alert", 1)), retain=False)

                    # ── [QoS] Log waktu kirim dari Raspberry Pi ───────────────
                    # t_kirim ini harus cocok dengan field "waktu"/"timestamp"
                    # di payload yang dibaca oleh ESP32 untuk hitung latency.
                    print(
                        f"[QoS][MQTT KIRIM] topic=ims/{topic_suffix} | "
                        f"t_kirim={waktu.strftime('%Y-%m-%d %H:%M:%S')} | "
                        f"event_id={current_event_id} | MMI={gempa_info.get('mmi', mmi)} | "
                        f"PGA={gempa_info.get('pga', pga_g):.6f}g"
                    )
                    print("[QoS]             Catat waktu ini lalu bandingkan dengan")
                    print("[QoS]             t_terima yang muncul di Serial Monitor ESP32.")

                    try:
                        telegram_text = _build_telegram_warning(alert_snapshot)
                        _telegram_send_message(telegram_text)
                    except Exception as exc:
                        print(f"[TELEGRAM] Error kirim warning: {exc}")

                    last_event_notify_ts = now_ts
                    last_update_publish_ts = now_ts

                    if HARDWARE_MODE:
                        try:
                            lcd_gempa(
                                waktu,
                                float(alert_snapshot.get("pga", pga_g)),
                                int(alert_snapshot.get("mmi", mmi)),
                            )
                            _last_lcd_normal_ts = time.time()
                        except Exception as exc:
                            print(f"[LCD] gempa error: {exc}")

            elif falling_edge and is_gempa:
                web_gempa_info["last_falling_edge"] = waktu.strftime("%Y-%m-%d %H:%M:%S")

            # Akhiri event jika trigger hilang cukup lama
            if is_gempa and waktu_gempa_terakhir is not None:
                jeda = (waktu - waktu_gempa_terakhir).total_seconds()
                if jeda >= GEMPA_DURASI:
                    end_payload = _mqtt_build_payload(
                        waktu=waktu,
                        event="trigger_off",
                        pga_g=gempa_info.get("pga", pga_g),
                        mmi=gempa_info.get("mmi", mmi),
                        mmi_label=gempa_info.get("mmi_label", mmi_lbl),
                        stalta=stalta_val,
                        x_g=x_g,
                        y_g=y_g,
                        z_g=z_g,
                        event_id=current_event_id,
                        vx_cm_s=vx_cm_s,
                        vy_cm_s=vy_cm_s,
                        vz_cm_s=vz_cm_s,
                        pgv_cm_s=gempa_info.get("pgv", pgv_cm_s),
                        mmi_pga=gempa_info.get("mmi_pga"),
                        mmi_pgv=gempa_info.get("mmi_pgv"),
                        sta_value=gempa_info.get("sta_value"),
                        lta_value=gempa_info.get("lta_value"),
                    )
                    end_payload["session_id"] = current_event_id
                    end_payload["raw_x"] = int(raw_x)
                    end_payload["raw_y"] = int(raw_y)
                    end_payload["raw_z"] = int(raw_z)
                    if _mqtt_enabled():
                        _mqtt_publish_json("event/end", end_payload, qos=int(mqtt_cfg.get("qos_alert", 1)), retain=False)

                    is_gempa = False
                    gempa_info = {}
                    web_gempa_info = {}
                    current_event_id = None
                    local_alert_counter = 0
                    last_event_notify_ts = 0.0
                    # ── [TEST #2] Log trigger OFF ──────────────────────────────
                    print("=" * 56)
                    print(f"[TEST #2][TRIGGER OFF] Getaran reda — event selesai.")
                    print(f"  Waktu selesai : {waktu.strftime('%Y-%m-%d %H:%M:%S')}")
                    print(f"  STA/LTA akhir : {stalta_val:.4f}")
                    print(f"[TEST #3][LCD]  Kembali ke tampilan: tanggal & waktu NORMAL")
                    print("=" * 56)

            # Publish update berkala selama event masih aktif
            if is_gempa and current_event_id and _mqtt_enabled():
                if (now_ts - last_update_publish_ts) >= float(mqtt_cfg.get("update_interval_sec", 1.0)):
                    update_payload = _mqtt_build_payload(
                        waktu=waktu,
                        event="update",
                        pga_g=gempa_info.get("pga", pga_g),
                        mmi=gempa_info.get("mmi", mmi),
                        mmi_label=gempa_info.get("mmi_label", mmi_lbl),
                        stalta=stalta_val,
                        x_g=x_g,
                        y_g=y_g,
                        z_g=z_g,
                        event_id=current_event_id,
                        vx_cm_s=vx_cm_s,
                        vy_cm_s=vy_cm_s,
                        vz_cm_s=vz_cm_s,
                        pgv_cm_s=gempa_info.get("pgv", pgv_cm_s),
                        mmi_pga=gempa_info.get("mmi_pga"),
                        mmi_pgv=gempa_info.get("mmi_pgv"),
                        sta_value=gempa_info.get("sta_value"),
                        lta_value=gempa_info.get("lta_value"),
                    )
                    update_payload["session_id"] = current_event_id
                    update_payload["raw_x"] = int(raw_x)
                    update_payload["raw_y"] = int(raw_y)
                    update_payload["raw_z"] = int(raw_z)
                    _mqtt_publish_json("event/update", update_payload, qos=int(mqtt_cfg.get("qos_alert", 1)), retain=False)
                    last_update_publish_ts = now_ts

            # Publish status berkala
            if _mqtt_enabled() and (now_ts - last_status_publish_ts) >= float(mqtt_cfg.get("status_interval_sec", 30.0)):
                _mqtt_publish_status("online")
                last_status_publish_ts = now_ts

            # Simpan CSV per jam
            jam_skrg = waktu.strftime("%H")
            if jam_skrg != _csv_jam_aktif or writer is None:
                _csv_jam_aktif = jam_skrg
                _csv_path_aktif = _csv_path(waktu)
                writer = _buka_csv(_csv_path_aktif)

            writer.writerow(
                [
                    waktu.strftime("%Y-%m-%d"),
                    waktu.strftime("%H:%M:%S.") + f"{waktu.microsecond // 10000:02d}",
                    round(float(x_g), 6),
                    round(float(y_g), 6),
                    round(float(z_g), 6),
                    round(float(stalta_val), 4),
                    round(float(pga_g), 6),
                    int(mmi),
                    round(float(vx_cm_s), 6),
                    round(float(vy_cm_s), 6),
                    round(float(vz_cm_s), 6),
                    round(float(pgv_cm_s), 6),
                ]
            )

            flush_counter += 1
            if flush_counter >= 1000:
                if _csv_file:
                    _csv_file.flush()
                flush_counter = 0

            elapsed = time.time() - t0
            sleep_t = (SAMPLING_MS / 1000) - elapsed
            if sleep_t > 0:
                time.sleep(sleep_t)

        except Exception as exc:
            print(f"[ERROR sensor] {exc}")
            time.sleep(0.1)

    _tutup_csv()
    print("[SENSOR] Loop dihentikan")



@app.route("/")
@app.route("/<path:path>")
def index(path=""):  # noqa: ARG001
    return send_from_directory("static", "index.html")


@app.route("/api/status")
def api_status():
    alert_active = bool(_lcd_event_snapshot) and (time.time() < _lcd_alarm_until_ts)
    return jsonify(
        {
            "status": "running" if sistem_running else "stopped",
            "is_gempa": is_gempa,
            "gempa": web_gempa_info if is_gempa else {},
            "alert_active": alert_active,
            "alert": _lcd_event_snapshot if alert_active else {},
            "hardware": HARDWARE_MODE,
            "uptime": str(datetime.now() - t_start_global).split(".")[0],
            "total_events": len(gempa_list),
            "obspy": OBSPY_OK,
            "file_aktif": os.path.basename(_csv_path_aktif) if _csv_path_aktif else "—",
            "station": f"{NETWORK}.{STATION}.{LOCATION}",
            "location": _get_sensor_location(),
            "config": _runtime_config_view(),
        }
    )


@app.route("/api/realtime")
def api_realtime():
    last = _safe_int(request.args.get("last", 0), 0)
    snap = list(data_realtime)
    if last > 0:
        snap = snap[-last:]
    alert_active = bool(_lcd_event_snapshot) and (time.time() < _lcd_alarm_until_ts)
    return jsonify(
        {
            "data": snap,
            "is_gempa": is_gempa,
            "gempa": web_gempa_info if is_gempa else {},
            "alert_active": alert_active,
            "alert": _lcd_event_snapshot if alert_active else {},
            "uptime": str(datetime.now() - t_start_global).split(".")[0],
        }
    )


@app.route("/api/live_plot")
def api_live_plot():
    snap = list(data_realtime)
    times = [d["waktu"] for d in snap]
    x_data = [d["x"] for d in snap]
    y_data = [d["y"] for d in snap]
    z_data = [d["z"] for d in snap]

    last = snap[-1] if snap else {}
    title = (
        f"Live · {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} · "
        f"PGA={last.get('pga', 0):.6f}g · "
        f"MMI={last.get('mmi', '—')} ({last.get('mmi_label', '')}) · "
        f"STA/LTA={last.get('stalta', 0):.3f}"
    )

    png = _render_seismo_png(times, x_data, y_data, z_data, title=title, dpi=95, figsize=(11, 5))
    return Response(png, mimetype="image/png", headers={"Cache-Control": "no-store, no-cache"})


@app.route("/api/archive/dates")
def api_archive_dates():
    pattern = os.path.join(FOLDER_ARCHIVE, "*", "*", "*", "*.csv")
    files = glob.glob(pattern, recursive=False)
    dates = set()
    for fpath in files:
        bn = os.path.basename(fpath)
        try:
            part = bn.split("_")[2]  # YYYYMMDD
            dates.add(f"{part[:4]}-{part[4:6]}-{part[6:8]}")
        except Exception:
            pass
    return jsonify(sorted(dates, reverse=True))


@app.route("/api/archive/hours")
def api_archive_hours():
    date_str = request.args.get("date", "")
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return jsonify([])

    folder = os.path.join(FOLDER_ARCHIVE, dt.strftime("%Y"), dt.strftime("%m"), dt.strftime("%d"))
    pattern = os.path.join(folder, f"IMS_RASP1_{dt.strftime('%Y%m%d')}_*.csv")
    files = sorted(glob.glob(pattern))
    hours = []
    for fpath in files:
        try:
            hh = os.path.basename(fpath).split("_")[3].replace(".csv", "")
            size = os.path.getsize(fpath)
            hours.append({"hour": hh, "size": f"{size / 1024:.1f} KB", "nama": os.path.basename(fpath)})
        except Exception:
            pass
    return jsonify(hours)


@app.route("/api/archive/plot")
def api_archive_plot():
    """
    Endpoint lama PNG untuk kompatibilitas.
    Query: ?date=YYYY-MM-DD&hour=HH&t_start=<detik>&t_end=<detik>
    """
    date_str = request.args.get("date", "")
    hour = request.args.get("hour", "00").zfill(2)
    t_start = request.args.get("t_start", None)
    t_end = request.args.get("t_end", None)

    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return Response(b"", mimetype="image/png", status=400)

    fpath = _archive_csv_path(dt, hour)
    if not os.path.exists(fpath):
        return Response(b"", mimetype="image/png", status=404)

    try:
        rows = _read_archive_rows(fpath)
    except Exception:
        return Response(b"", mimetype="image/png", status=500)

    if not rows:
        return Response(b"", mimetype="image/png", status=204)

    times = [r.get("waktu", "") for r in rows]
    x_all = [_safe_float(r.get("X_g", 0)) for r in rows]
    y_all = [_safe_float(r.get("Y_g", 0)) for r in rows]
    z_all = [_safe_float(r.get("Z_g", 0)) for r in rows]
    n = len(rows)

    if t_start is not None and t_end is not None:
        try:
            ts = float(t_start)
            te = float(t_end)
            si, ei = _segment_bounds(n, ts, te)
            times = times[si:ei]
            x_all = x_all[si:ei]
            y_all = y_all[si:ei]
            z_all = z_all[si:ei]
            seg_str = f"Segmen {ts:.0f}s–{te:.0f}s · Full 100 Hz"
        except Exception:
            seg_str = "Segmen tidak valid"
        title = f"{date_str} {hour}:00 · {NETWORK}.{STATION} · {seg_str}"
        dpi, decimate = 100, 1
    else:
        factor = max(1, n // 1500)
        times = times[::factor]
        x_all = x_all[::factor]
        y_all = y_all[::factor]
        z_all = z_all[::factor]
        dur_min = n / SAMPLING_RATE / 60
        title = (
            f"{date_str} {hour}:00 · {NETWORK}.{STATION} · "
            f"Durasi {dur_min:.1f} menit · {n:,} sampel · Overview (decimated)"
        )
        dpi, decimate = 95, factor

    png = _render_seismo_png(times, x_all, y_all, z_all, title=title, dpi=dpi, figsize=(11, 5.5))
    return Response(
        png,
        mimetype="image/png",
        headers={
            "Cache-Control": "no-store",
            "X-Total-Samples": str(n),
            "X-Duration-Sec": str(round(n / SAMPLING_RATE)),
            "X-Decimate": str(decimate),
        },
    )


@app.route("/api/archive/json")
def api_archive_json():
    """
    Endpoint utama frontend baru untuk SeisplotJS.
    Query:
      ?date=YYYY-MM-DD&hour=HH&t_start=<detik>&t_end=<detik>&max_points=<n>
    """
    date_str = request.args.get("date", "")
    hour = request.args.get("hour", "00").zfill(2)
    t_start = _safe_float(request.args.get("t_start", 0), 0)
    t_end_raw = request.args.get("t_end", None)
    t_end = None if t_end_raw in (None, "", "null") else _safe_float(t_end_raw, None)
    max_points = max(100, _safe_int(request.args.get("max_points", 2500), 2500))

    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return jsonify({"error": "Format tanggal salah"}), 400

    fpath = _archive_csv_path(dt, hour)
    if not os.path.exists(fpath):
        return jsonify({"error": "File tidak ditemukan"}), 404

    try:
        rows = _read_archive_rows(fpath)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    n = len(rows)
    si, ei = _segment_bounds(n, t_start, t_end)
    seg = _attach_velocity_rows(rows[si:ei], sample_rate=SAMPLING_RATE)

    factor = max(1, len(seg) // max_points) if seg else 1
    result_rows = []
    for i, r in enumerate(seg[::factor]):
        abs_idx = si + (i * factor)
        result_rows.append(
            {
                "i": abs_idx + 1,
                "tanggal": r.get("tanggal", date_str),
                "waktu": r.get("waktu", "00:00:00.00"),
                "t": r.get("waktu", "00:00:00.00"),
                "x": _safe_float(r.get("X_g", r.get("x", 0))),
                "y": _safe_float(r.get("Y_g", r.get("y", 0))),
                "z": _safe_float(r.get("Z_g", r.get("z", 0))),
                "vx": _safe_float(r.get("vx", r.get("VX_cm_s", 0))),
                "vy": _safe_float(r.get("vy", r.get("VY_cm_s", 0))),
                "vz": _safe_float(r.get("vz", r.get("VZ_cm_s", 0))),
                "pgv": _safe_float(r.get("pgv", r.get("PGV_cm_s", 0))),
                "stalta": _safe_float(r.get("stalta", 0)),
                "pga": _safe_float(r.get("pga_g", r.get("pga", 0))),
                "mmi_pga": _safe_int(r.get("mmi_pga", _hitung_mmi_from_pga(_safe_float(r.get("pga_g", r.get("pga", 0)))))),
                "mmi_pgv": _safe_int(r.get("mmi_pgv", _hitung_mmi_from_pgv(_safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
                "mmi": _safe_int(r.get("mmi", _hitung_mmi(_safe_float(r.get("pga_g", r.get("pga", 0))), _safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
            }
        )

    dur_sec = round(n / SAMPLING_RATE) if n else 0
    return jsonify(
        {
            "rows": result_rows,
            "sample_rate": SAMPLING_RATE,
            "total_segment": len(seg),
            "total_file_samples": n,
            "decimate": factor,
            "t_start": t_start,
            "t_end": (ei / SAMPLING_RATE) if seg else t_start,
            "duration_sec": dur_sec,
            "date": date_str,
            "hour": hour,
        }
    )




def _parse_clock_to_seconds(value: str | None):
    """
    Ubah string HH, HH:MM, atau HH:MM:SS(.ff) menjadi detik dari awal hari.
    Return None bila format tidak valid.
    """
    if value is None:
        return None
    txt = str(value).strip()
    if not txt:
        return None
    try:
        parts = txt.split(":")
        if len(parts) == 1:
            hh = int(parts[0])
            mm = 0
            ss = 0.0
        elif len(parts) == 2:
            hh = int(parts[0])
            mm = int(parts[1])
            ss = 0.0
        else:
            hh = int(parts[0])
            mm = int(parts[1])
            ss = float(parts[2])
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0.0 <= ss < 60.0):
            return None
        return (hh * 3600) + (mm * 60) + ss
    except Exception:
        return None


def _row_clock_to_seconds(row) -> float:
    waktu = str((row or {}).get("waktu", "00:00:00")).strip()
    sec = _parse_clock_to_seconds(waktu)
    return float(sec if sec is not None else 0.0)


def _collect_archive_rows_by_time_range(date_str: str, start_time: str, end_time: str):
    """
    Ambil gabungan baris archive untuk satu tanggal dan rentang waktu dinamis.
    Contoh:
      date=2026-05-09, start_time=05:15, end_time=08:45
    """
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        raise ValueError("Format tanggal salah")

    start_sec = _parse_clock_to_seconds(start_time)
    end_sec = _parse_clock_to_seconds(end_time)

    if start_sec is None or end_sec is None:
        raise ValueError("Format jam salah. Gunakan HH:MM atau HH:MM:SS")

    if float(end_sec) <= float(start_sec):
        raise ValueError("Jam selesai harus lebih besar dari jam mulai pada tanggal yang sama")

    start_hour = int(float(start_sec) // 3600)
    end_hour = int(math.ceil(float(end_sec) / 3600.0) - 1)
    start_hour = max(0, min(23, start_hour))
    end_hour = max(0, min(23, end_hour))

    combined = []
    files_used = []

    for hh in range(start_hour, end_hour + 1):
        fpath = _archive_csv_path(dt, f"{hh:02d}")
        if not os.path.exists(fpath):
            continue
        rows = _read_archive_rows(fpath)
        for row in rows:
            row = dict(row)
            row["__source_file"] = os.path.basename(fpath)
            row["__source_hour"] = f"{hh:02d}"
            combined.append(row)
        files_used.append(os.path.basename(fpath))

    if not combined:
        return [], [], float(start_sec), float(end_sec)

    filtered = []
    for row in combined:
        row_sec = _row_clock_to_seconds(row)
        if float(start_sec) <= row_sec <= float(end_sec):
            filtered.append(row)

    return filtered, files_used, float(start_sec), float(end_sec)


def _range_row_summary(rows, files_used, date_str, start_sec, end_sec):
    rows = rows or []
    rtc_start = rows[0].get("waktu", "—") if rows else "—"
    rtc_end = rows[-1].get("waktu", "—") if rows else "—"
    hours_used = sorted({str(r.get("__source_hour", "")).zfill(2) for r in rows if str(r.get("__source_hour", "")).strip() != ""})
    pga_vals = [_safe_float(r.get("pga_g", r.get("pga", 0))) for r in rows]
    pgv_vals = [_safe_float(r.get("pgv", r.get("PGV_cm_s", 0))) for r in rows]
    mmi_vals = [_safe_int(r.get("mmi", _hitung_mmi(_safe_float(r.get("pga_g", r.get("pga", 0))), _safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))) for r in rows]
    mmi_pga_vals = [_safe_int(r.get("mmi_pga", _hitung_mmi_from_pga(_safe_float(r.get("pga_g", r.get("pga", 0)))))) for r in rows]
    mmi_pgv_vals = [_safe_int(r.get("mmi_pgv", _hitung_mmi_from_pgv(_safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))) for r in rows]

    return {
        "date": date_str,
        "selected_start_time": f"{int(start_sec // 3600):02d}:{int((start_sec % 3600) // 60):02d}:{int(start_sec % 60):02d}",
        "selected_end_time": f"{int(end_sec // 3600):02d}:{int((end_sec % 3600) // 60):02d}:{int(end_sec % 60):02d}",
        "selected_duration_sec": round(float(end_sec - start_sec), 3),
        "rtc_start": rtc_start,
        "rtc_end": rtc_end,
        "sample_rate_hz": SAMPLING_RATE,
        "samples": len(rows),
        "data_duration_sec": round(float(len(rows) / SAMPLING_RATE), 3) if rows else 0.0,
        "files_used": files_used,
        "file_count": len(files_used),
        "hours_used": hours_used,
        "peak_pga_g": round(max(pga_vals), 6) if pga_vals else 0.0,
        "peak_pgv_cm_s": round(max(pgv_vals), 6) if pgv_vals else 0.0,
        "peak_mmi": max(mmi_vals) if mmi_vals else 0,
        "peak_mmi_pga": max(mmi_pga_vals) if mmi_pga_vals else 0,
        "peak_mmi_pgv": max(mmi_pgv_vals) if mmi_pgv_vals else 0,
    }


@app.route("/api/archive/range/json")
def api_archive_range_json():
    """
    Endpoint utama rentang dinamis satu tanggal.
    Query:
      ?date=YYYY-MM-DD&start_time=05:15&end_time=08:45&max_points=<n>
    """
    date_str = request.args.get("date", "")
    start_time = request.args.get("start_time", "00:00")
    end_time = request.args.get("end_time", "01:00")
    max_points = max(100, _safe_int(request.args.get("max_points", 6000), 6000))

    try:
        rows, files_used, start_sec, end_sec = _collect_archive_rows_by_time_range(date_str, start_time, end_time)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not rows:
        return jsonify({"error": "Data tidak ditemukan pada rentang waktu tersebut"}), 404

    seg = _attach_velocity_rows(rows, sample_rate=SAMPLING_RATE)
    factor = max(1, len(seg) // max_points) if seg else 1

    result_rows = []
    for i, r in enumerate(seg[::factor]):
        result_rows.append(
            {
                "i": i + 1,
                "tanggal": r.get("tanggal", date_str),
                "waktu": r.get("waktu", "00:00:00.00"),
                "t": r.get("waktu", "00:00:00.00"),
                "x": _safe_float(r.get("X_g", r.get("x", 0))),
                "y": _safe_float(r.get("Y_g", r.get("y", 0))),
                "z": _safe_float(r.get("Z_g", r.get("z", 0))),
                "vx": _safe_float(r.get("vx", r.get("VX_cm_s", 0))),
                "vy": _safe_float(r.get("vy", r.get("VY_cm_s", 0))),
                "vz": _safe_float(r.get("vz", r.get("VZ_cm_s", 0))),
                "pgv": _safe_float(r.get("pgv", r.get("PGV_cm_s", 0))),
                "stalta": _safe_float(r.get("stalta", 0)),
                "pga": _safe_float(r.get("pga_g", r.get("pga", 0))),
                "mmi_pga": _safe_int(r.get("mmi_pga", _hitung_mmi_from_pga(_safe_float(r.get("pga_g", r.get("pga", 0)))))),
                "mmi_pgv": _safe_int(r.get("mmi_pgv", _hitung_mmi_from_pgv(_safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
                "mmi": _safe_int(r.get("mmi", _hitung_mmi(_safe_float(r.get("pga_g", r.get("pga", 0))), _safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
            }
        )

    return jsonify(
        {
            "rows": result_rows,
            "sample_rate": SAMPLING_RATE,
            "total_segment": len(seg),
            "decimate": factor,
            "date": date_str,
            "start_time": start_time,
            "end_time": end_time,
            "summary": _range_row_summary(seg, files_used, date_str, start_sec, end_sec),
        }
    )


@app.route("/api/archive/range/table")
def api_archive_range_table():
    """
    Statistik dan tabel untuk rentang dinamis satu tanggal.
    Query:
      ?date=YYYY-MM-DD&start_time=05:15&end_time=08:45&max_rows=<n>
    """
    date_str = request.args.get("date", "")
    start_time = request.args.get("start_time", "00:00")
    end_time = request.args.get("end_time", "01:00")
    max_rows = max(100, _safe_int(request.args.get("max_rows", 6000), 6000))

    try:
        rows, files_used, start_sec, end_sec = _collect_archive_rows_by_time_range(date_str, start_time, end_time)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not rows:
        return jsonify({"error": "Data tidak ditemukan pada rentang waktu tersebut"}), 404

    seg = _attach_velocity_rows(rows, sample_rate=SAMPLING_RATE)
    shown = min(len(seg), max_rows)

    xv = [_safe_float(r.get("X_g", r.get("x", 0))) for r in seg]
    yv = [_safe_float(r.get("Y_g", r.get("y", 0))) for r in seg]
    zv = [_safe_float(r.get("Z_g", r.get("z", 0))) for r in seg]
    vxv = [_safe_float(r.get("vx", r.get("VX_cm_s", 0))) for r in seg]
    vyv = [_safe_float(r.get("vy", r.get("VY_cm_s", 0))) for r in seg]
    vzv = [_safe_float(r.get("vz", r.get("VZ_cm_s", 0))) for r in seg]
    pgvv = [_safe_float(r.get("pgv", r.get("PGV_cm_s", 0))) for r in seg]

    result_rows = []
    for i, r in enumerate(seg[:shown]):
        result_rows.append(
            {
                "i": i + 1,
                "tanggal": r.get("tanggal", date_str),
                "t": r.get("waktu", "—"),
                "waktu": r.get("waktu", "—"),
                "x": _safe_float(r.get("X_g", r.get("x", 0))),
                "y": _safe_float(r.get("Y_g", r.get("y", 0))),
                "z": _safe_float(r.get("Z_g", r.get("z", 0))),
                "vx": _safe_float(r.get("vx", r.get("VX_cm_s", 0))),
                "vy": _safe_float(r.get("vy", r.get("VY_cm_s", 0))),
                "vz": _safe_float(r.get("vz", r.get("VZ_cm_s", 0))),
                "pgv": _safe_float(r.get("pgv", r.get("PGV_cm_s", 0))),
                "raw_x": _safe_int(r.get("raw_x", r.get("RAW_X", 0)), 0) if str(r.get("raw_x", r.get("RAW_X", ""))).strip() != "" else None,
                "raw_y": _safe_int(r.get("raw_y", r.get("RAW_Y", 0)), 0) if str(r.get("raw_y", r.get("RAW_Y", ""))).strip() != "" else None,
                "raw_z": _safe_int(r.get("raw_z", r.get("RAW_Z", 0)), 0) if str(r.get("raw_z", r.get("RAW_Z", ""))).strip() != "" else None,
                "stalta": _safe_float(r.get("stalta", 0)),
                "pga": _safe_float(r.get("pga_g", r.get("pga", 0))),
                "mmi_pga": _safe_int(r.get("mmi_pga", _hitung_mmi_from_pga(_safe_float(r.get("pga_g", r.get("pga", 0)))))),
                "mmi_pgv": _safe_int(r.get("mmi_pgv", _hitung_mmi_from_pgv(_safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
                "mmi": _safe_int(r.get("mmi", _hitung_mmi(_safe_float(r.get("pga_g", r.get("pga", 0))), _safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
            }
        )

    return jsonify(
        {
            "rows": result_rows,
            "stats": {"X_g": _stats(xv), "Y_g": _stats(yv), "Z_g": _stats(zv)},
            "stats_velocity": {"VX_cm_s": _stats(vxv), "VY_cm_s": _stats(vyv), "VZ_cm_s": _stats(vzv), "PGV_cm_s": _stats(pgvv)},
            "total_segment": len(seg),
            "shown": shown,
            "summary": _range_row_summary(seg, files_used, date_str, start_sec, end_sec),
        }
    )


@app.route("/api/archive/range/spectrogram")
def api_archive_range_spectrogram():
    """
    Gambar spektrum / spektrogram 3-sumbu dari rentang dinamis satu tanggal.
    Query:
      ?date=YYYY-MM-DD&start_time=05:15&end_time=08:45&mode=acc|vel
    """
    date_str = request.args.get("date", "")
    start_time = request.args.get("start_time", "00:00")
    end_time = request.args.get("end_time", "01:00")
    mode = str(request.args.get("mode", "acc") or "acc").lower().strip()

    try:
        rows, _files_used, start_sec, end_sec = _collect_archive_rows_by_time_range(date_str, start_time, end_time)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not rows:
        return jsonify({"error": "Data tidak ditemukan pada rentang waktu tersebut"}), 404

    try:
        seg = _attach_velocity_rows(rows, sample_rate=SAMPLING_RATE)
        if not seg:
            return jsonify({"error": "Segmen kosong"}), 404

        if mode == "vel":
            x_arr = np.array([_safe_float(r.get("vx", r.get("VX_cm_s", 0))) for r in seg], dtype=float)
            y_arr = np.array([_safe_float(r.get("vy", r.get("VY_cm_s", 0))) for r in seg], dtype=float)
            z_arr = np.array([_safe_float(r.get("vz", r.get("VZ_cm_s", 0))) for r in seg], dtype=float)
            unit = "cm/s"
            title_mode = "Velocity"
        else:
            x_arr = _baseline_removed_axis([_safe_float(r.get("X_g", r.get("x", 0))) for r in seg])
            y_arr = _baseline_removed_axis([_safe_float(r.get("Y_g", r.get("y", 0))) for r in seg])
            z_arr = _baseline_removed_axis([_safe_float(r.get("Z_g", r.get("z", 0))) for r in seg])
            unit = "g"
            title_mode = "Acceleration"

        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        channels = [("X / HHX", x_arr, "#4f8ef7"), ("Y / HHY", y_arr, "#2dd4bf"), ("Z / HHZ", z_arr, "#f43f5e")]
        fig, axes = plt.subplots(3, 2, figsize=(14, 9), dpi=110, constrained_layout=True)
        fig.suptitle(
            f"{title_mode} Spectrum + Spectrogram · {date_str} · {start_time}–{end_time}",
            fontsize=12,
            fontweight="bold",
        )

        for row_idx, (label, data, color) in enumerate(channels):
            ax_spec = axes[row_idx][0]
            ax_sgram = axes[row_idx][1]
            arr = np.asarray(data, dtype=float)
            if arr.size < 8:
                arr = np.pad(arr, (0, max(0, 8 - arr.size)))

            freq = np.fft.rfftfreq(arr.size, d=1.0 / SAMPLING_RATE)
            amp = np.abs(np.fft.rfft(arr))
            ax_spec.plot(freq, amp, color=color, linewidth=1.0)
            ax_spec.set_xlim(0, min(25, SAMPLING_RATE / 2))
            ax_spec.set_title(f"{label} · Spectrum", fontsize=10, color="#334155")
            ax_spec.set_ylabel(unit, fontsize=9)
            ax_spec.grid(alpha=0.25, linestyle="--")

            nfft = min(256, max(64, 2 ** int(np.floor(np.log2(max(64, min(arr.size, 256)))))))
            noverlap = int(nfft * 0.75)
            ax_sgram.specgram(arr, NFFT=nfft, Fs=SAMPLING_RATE, noverlap=noverlap, cmap="viridis")
            ax_sgram.set_ylim(0, min(25, SAMPLING_RATE / 2))
            ax_sgram.set_title(f"{label} · Spectrogram", fontsize=10, color="#334155")
            ax_sgram.set_ylabel("Hz", fontsize=9)

        axes[-1][0].set_xlabel("Hz", fontsize=9)
        axes[-1][1].set_xlabel("Time (s)", fontsize=9)

        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
        plt.close(fig)
        buf.seek(0)
        return Response(buf.read(), mimetype="image/png", headers={"Cache-Control": "no-store, no-cache"})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

@app.route("/api/archive/table")
def api_archive_table():
    """
    Query:
      ?date=YYYY-MM-DD&hour=HH&t_start=<detik>&t_end=<detik>&max_rows=<n>
    Kembalikan JSON data mentah segmen, default maks 6000 baris.
    """
    date_str = request.args.get("date", "")
    hour = request.args.get("hour", "00").zfill(2)
    t_start = _safe_float(request.args.get("t_start", 0), 0)
    t_end = _safe_float(request.args.get("t_end", 60), 60)
    max_rows = max(100, _safe_int(request.args.get("max_rows", 6000), 6000))

    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return jsonify({"error": "Format tanggal salah"}), 400

    fpath = _archive_csv_path(dt, hour)
    if not os.path.exists(fpath):
        return jsonify({"error": "File tidak ditemukan"}), 404

    try:
        rows = _read_archive_rows(fpath)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    n = len(rows)
    si, ei = _segment_bounds(n, t_start, t_end)
    seg = _attach_velocity_rows(rows[si:ei], sample_rate=SAMPLING_RATE)
    shown = min(len(seg), max_rows)

    xv = [_safe_float(r.get("X_g", r.get("x", 0))) for r in seg]
    yv = [_safe_float(r.get("Y_g", r.get("y", 0))) for r in seg]
    zv = [_safe_float(r.get("Z_g", r.get("z", 0))) for r in seg]
    vxv = [_safe_float(r.get("vx", r.get("VX_cm_s", 0))) for r in seg]
    vyv = [_safe_float(r.get("vy", r.get("VY_cm_s", 0))) for r in seg]
    vzv = [_safe_float(r.get("vz", r.get("VZ_cm_s", 0))) for r in seg]
    pgvv = [_safe_float(r.get("pgv", r.get("PGV_cm_s", 0))) for r in seg]

    result_rows = []
    for i, r in enumerate(seg[:shown]):
        result_rows.append(
            {
                "i": si + i + 1,
                "tanggal": r.get("tanggal", date_str),
                "t": r.get("waktu", "—"),
                "waktu": r.get("waktu", "—"),
                "x": _safe_float(r.get("X_g", r.get("x", 0))),
                "y": _safe_float(r.get("Y_g", r.get("y", 0))),
                "z": _safe_float(r.get("Z_g", r.get("z", 0))),
                "vx": _safe_float(r.get("vx", r.get("VX_cm_s", 0))),
                "vy": _safe_float(r.get("vy", r.get("VY_cm_s", 0))),
                "vz": _safe_float(r.get("vz", r.get("VZ_cm_s", 0))),
                "pgv": _safe_float(r.get("pgv", r.get("PGV_cm_s", 0))),
                "raw_x": _safe_int(r.get("raw_x", r.get("RAW_X", 0)), 0) if str(r.get("raw_x", r.get("RAW_X", ""))).strip() != "" else None,
                "raw_y": _safe_int(r.get("raw_y", r.get("RAW_Y", 0)), 0) if str(r.get("raw_y", r.get("RAW_Y", ""))).strip() != "" else None,
                "raw_z": _safe_int(r.get("raw_z", r.get("RAW_Z", 0)), 0) if str(r.get("raw_z", r.get("RAW_Z", ""))).strip() != "" else None,
                "stalta": _safe_float(r.get("stalta", 0)),
                "pga": _safe_float(r.get("pga_g", r.get("pga", 0))),
                "mmi_pga": _safe_int(r.get("mmi_pga", _hitung_mmi_from_pga(_safe_float(r.get("pga_g", r.get("pga", 0)))))),
                "mmi_pgv": _safe_int(r.get("mmi_pgv", _hitung_mmi_from_pgv(_safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
                "mmi": _safe_int(r.get("mmi", _hitung_mmi(_safe_float(r.get("pga_g", r.get("pga", 0))), _safe_float(r.get("pgv", r.get("PGV_cm_s", 0)))))),
            }
        )

    return jsonify(
        {
            "rows": result_rows,
            "stats": {"X_g": _stats(xv), "Y_g": _stats(yv), "Z_g": _stats(zv)},
            "stats_velocity": {"VX_cm_s": _stats(vxv), "VY_cm_s": _stats(vyv), "VZ_cm_s": _stats(vzv), "PGV_cm_s": _stats(pgvv)},
            "total_segment": len(seg),
            "shown": shown,
            "t_start": t_start,
            "t_end": t_end,
        }
    )


@app.route("/api/archive/spectrogram")
def api_archive_spectrogram():
    """
    Gambar spektrum / spektrogram 3-sumbu dari segmen archive.
    Query:
      ?date=YYYY-MM-DD&hour=HH&t_start=<detik>&t_end=<detik>&mode=acc|vel
    """
    date_str = request.args.get("date", "")
    hour = request.args.get("hour", "00").zfill(2)
    t_start = _safe_float(request.args.get("t_start", 0), 0)
    t_end = _safe_float(request.args.get("t_end", 60), 60)
    mode = str(request.args.get("mode", "acc") or "acc").lower().strip()

    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return jsonify({"error": "Format tanggal salah"}), 400

    fpath = _archive_csv_path(dt, hour)
    if not os.path.exists(fpath):
        return jsonify({"error": "File tidak ditemukan"}), 404

    try:
        rows = _read_archive_rows(fpath)
        n = len(rows)
        si, ei = _segment_bounds(n, t_start, t_end)
        seg = _attach_velocity_rows(rows[si:ei], sample_rate=SAMPLING_RATE)
        if not seg:
            return jsonify({"error": "Segmen kosong"}), 404

        if mode == "vel":
            x_arr = np.array([_safe_float(r.get("vx", r.get("VX_cm_s", 0))) for r in seg], dtype=float)
            y_arr = np.array([_safe_float(r.get("vy", r.get("VY_cm_s", 0))) for r in seg], dtype=float)
            z_arr = np.array([_safe_float(r.get("vz", r.get("VZ_cm_s", 0))) for r in seg], dtype=float)
            unit = "cm/s"
            title_mode = "Velocity"
        else:
            x_arr = _baseline_removed_axis([_safe_float(r.get("X_g", r.get("x", 0))) for r in seg])
            y_arr = _baseline_removed_axis([_safe_float(r.get("Y_g", r.get("y", 0))) for r in seg])
            z_arr = _baseline_removed_axis([_safe_float(r.get("Z_g", r.get("z", 0))) for r in seg])
            unit = "g"
            title_mode = "Acceleration"

        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        channels = [("X / HHX", x_arr, "#4f8ef7"), ("Y / HHY", y_arr, "#2dd4bf"), ("Z / HHZ", z_arr, "#f43f5e")]
        fig, axes = plt.subplots(3, 2, figsize=(14, 9), dpi=110, constrained_layout=True)
        fig.suptitle(
            f"{title_mode} Spectrum + Spectrogram · {date_str} {hour}:00 · {int(t_start)}s–{int(t_end)}s",
            fontsize=12,
            fontweight="bold",
        )

        for row_idx, (label, data, color) in enumerate(channels):
            ax_spec = axes[row_idx][0]
            ax_sgram = axes[row_idx][1]
            arr = np.asarray(data, dtype=float)
            if arr.size < 8:
                arr = np.pad(arr, (0, max(0, 8 - arr.size)))

            freq = np.fft.rfftfreq(arr.size, d=1.0 / SAMPLING_RATE)
            amp = np.abs(np.fft.rfft(arr))
            ax_spec.plot(freq, amp, color=color, linewidth=1.0)
            ax_spec.set_xlim(0, min(25, SAMPLING_RATE / 2))
            ax_spec.set_title(f"{label} · Spectrum", fontsize=10, color="#334155")
            ax_spec.set_ylabel(unit, fontsize=9)
            ax_spec.grid(alpha=0.25, linestyle="--")

            nfft = min(256, max(64, 2 ** int(np.floor(np.log2(max(64, min(arr.size, 256)))))))
            noverlap = int(nfft * 0.75)
            ax_sgram.specgram(arr, NFFT=nfft, Fs=SAMPLING_RATE, noverlap=noverlap, cmap="viridis")
            ax_sgram.set_ylim(0, min(25, SAMPLING_RATE / 2))
            ax_sgram.set_title(f"{label} · Spectrogram", fontsize=10, color="#334155")
            ax_sgram.set_ylabel("Hz", fontsize=9)

        axes[-1][0].set_xlabel("Hz", fontsize=9)
        axes[-1][1].set_xlabel("Time (s)", fontsize=9)

        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
        plt.close(fig)
        buf.seek(0)
        return Response(buf.read(), mimetype="image/png", headers={"Cache-Control": "no-store, no-cache"})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def _range_export_filename(ext: str, date_str: str, start_time: str, end_time: str) -> str:
    date_compact = str(date_str or "archive").replace("-", "")
    start_compact = "".join(ch for ch in str(start_time or "0000") if ch.isdigit())[:6].ljust(4, "0")
    end_compact = "".join(ch for ch in str(end_time or "0000") if ch.isdigit())[:6].ljust(4, "0")
    return f"IMS_RASP1_{date_compact}_{start_compact}-{end_compact}.{ext}"


_RANGE_EXPORT_FIELDS = [
    "tanggal",
    "waktu",
    "station",
    "latitude",
    "longitude",
    "X_g",
    "Y_g",
    "Z_g",
    "stalta",
    "pga_g",
    "mmi",
    "mmi_pga",
    "mmi_pgv",
    "VX_cm_s",
    "VY_cm_s",
    "VZ_cm_s",
    "PGV_cm_s",
    "raw_x",
    "raw_y",
    "raw_z",
    "source_file",
    "source_hour",
]


def _range_rows_for_export(rows, date_str: str):
    """
    Normalisasi baris archive agar export rentang berisi data lengkap.
    Data asli archive dipertahankan, velocity/PGV dihitung bila file lama belum memilikinya.
    """
    seg = _attach_velocity_rows(rows, sample_rate=SAMPLING_RATE)
    loc = _get_sensor_location()
    out = []

    for r in seg:
        x_g = _safe_float(r.get("X_g", r.get("x", 0)))
        y_g = _safe_float(r.get("Y_g", r.get("y", 0)))
        z_g = _safe_float(r.get("Z_g", r.get("z", 0)))
        pga_g = _safe_float(r.get("pga_g", r.get("pga", _compute_pga_g(x_g, y_g, z_g))))
        pgv_cm_s = _safe_float(r.get("PGV_cm_s", r.get("pgv", 0)))
        mmi_pga = _safe_int(r.get("mmi_pga", _hitung_mmi_from_pga(pga_g)))
        mmi_pgv = _safe_int(r.get("mmi_pgv", _hitung_mmi_from_pgv(pgv_cm_s)))
        mmi = _safe_int(r.get("mmi", _hitung_mmi(pga_g, pgv_cm_s)))

        out.append(
            {
                "tanggal": r.get("tanggal", date_str),
                "waktu": r.get("waktu", "00:00:00.00"),
                "station": f"{NETWORK}.{STATION}.{LOCATION}",
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "X_g": round(float(x_g), 6),
                "Y_g": round(float(y_g), 6),
                "Z_g": round(float(z_g), 6),
                "stalta": round(_safe_float(r.get("stalta", 0)), 4),
                "pga_g": round(float(pga_g), 6),
                "mmi": int(mmi),
                "mmi_pga": int(mmi_pga),
                "mmi_pgv": int(mmi_pgv),
                "VX_cm_s": round(_safe_float(r.get("VX_cm_s", r.get("vx", 0))), 6),
                "VY_cm_s": round(_safe_float(r.get("VY_cm_s", r.get("vy", 0))), 6),
                "VZ_cm_s": round(_safe_float(r.get("VZ_cm_s", r.get("vz", 0))), 6),
                "PGV_cm_s": round(float(pgv_cm_s), 6),
                "raw_x": r.get("raw_x", r.get("RAW_X", "")),
                "raw_y": r.get("raw_y", r.get("RAW_Y", "")),
                "raw_z": r.get("raw_z", r.get("RAW_Z", "")),
                "source_file": r.get("__source_file", ""),
                "source_hour": r.get("__source_hour", ""),
            }
        )

    return out


def _row_datetime_for_mseed(row, fallback_date: str):
    tanggal = str((row or {}).get("tanggal") or fallback_date or "").strip()
    waktu = str((row or {}).get("waktu") or (row or {}).get("t") or "00:00:00").strip()
    merged = f"{tanggal} {waktu}".strip()

    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(merged, fmt)
        except Exception:
            pass

    try:
        base = datetime.strptime(str(fallback_date or "1970-01-01"), "%Y-%m-%d")
    except Exception:
        base = datetime.now()

    sec = _parse_clock_to_seconds(waktu)
    if sec is None:
        return base
    return base.replace(
        hour=int(sec // 3600),
        minute=int((sec % 3600) // 60),
        second=int(sec % 60),
        microsecond=int(round((sec - int(sec)) * 1_000_000)),
    )


def _build_mseed_stream_from_rows(rows, fallback_date: str):
    if not rows:
        raise ValueError("Data archive kosong")

    seg = _attach_velocity_rows(rows, sample_rate=SAMPLING_RATE)
    if not seg:
        raise ValueError("Data archive kosong")

    start_dt = _row_datetime_for_mseed(seg[0], fallback_date)
    start_utc = UTCDateTime(start_dt)

    x_acc = np.asarray([_safe_float(r.get("X_g", r.get("x", 0))) for r in seg], dtype=np.float32) * G_SI
    y_acc = np.asarray([_safe_float(r.get("Y_g", r.get("y", 0))) for r in seg], dtype=np.float32) * G_SI
    z_acc = np.asarray([_safe_float(r.get("Z_g", r.get("z", 0))) for r in seg], dtype=np.float32) * G_SI
    vx = np.asarray([_safe_float(r.get("VX_cm_s", r.get("vx", 0))) for r in seg], dtype=np.float32)
    vy = np.asarray([_safe_float(r.get("VY_cm_s", r.get("vy", 0))) for r in seg], dtype=np.float32)
    vz = np.asarray([_safe_float(r.get("VZ_cm_s", r.get("vz", 0))) for r in seg], dtype=np.float32)

    def _tr(channel_code, data_array):
        header = {
            "network": NETWORK,
            "station": STATION,
            "location": LOCATION,
            "channel": channel_code,
            "sampling_rate": float(SAMPLING_RATE),
            "starttime": start_utc,
            "npts": int(len(data_array)),
        }
        return Trace(data=np.asarray(data_array, dtype=np.float32), header=header)

    traces = [_tr("HHX", x_acc), _tr("HHY", y_acc), _tr("HHZ", z_acc)]

    if np.any(np.isfinite(vx)) or np.any(np.isfinite(vy)) or np.any(np.isfinite(vz)):
        traces.extend([_tr("HVX", vx), _tr("HVY", vy), _tr("HVZ", vz)])

    return Stream(traces)


@app.route("/api/export/range/csv")
def api_export_range_csv():
    """
    Export CSV dinamis berdasarkan tanggal, jam awal, dan jam akhir.
    Tidak memakai decimation, sehingga seluruh baris archive dalam rentang terpilih ikut diexport.
    Query:
      ?date=YYYY-MM-DD&start_time=HH:MM[:SS]&end_time=HH:MM[:SS]
    """
    date_str = request.args.get("date", "")
    start_time = request.args.get("start_time", "00:00")
    end_time = request.args.get("end_time", "01:00")

    try:
        rows, files_used, start_sec, end_sec = _collect_archive_rows_by_time_range(date_str, start_time, end_time)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not rows:
        return jsonify({"error": "Data archive tidak ditemukan pada rentang waktu tersebut"}), 404

    export_rows = _range_rows_for_export(rows, date_str)
    sio = io.StringIO(newline="")
    writer = csv.DictWriter(sio, fieldnames=_RANGE_EXPORT_FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(export_rows)

    summary = _range_row_summary(_attach_velocity_rows(rows, sample_rate=SAMPLING_RATE), files_used, date_str, start_sec, end_sec)
    sio.write("\n")
    sio.write("# Ringkasan export\n")
    for key, value in summary.items():
        sio.write(f"# {key}: {value}\n")

    fname = _range_export_filename("csv", date_str, start_time, end_time)
    return Response(
        sio.getvalue().encode("utf-8-sig"),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store, no-cache",
        },
    )


@app.route("/api/export/range/mseed")
def api_export_range_mseed():
    """
    Export MiniSEED dinamis berdasarkan tanggal, jam awal, dan jam akhir.
    """
    if not OBSPY_OK:
        return jsonify({"error": "obspy tidak tersedia di server"}), 503

    date_str = request.args.get("date", "")
    start_time = request.args.get("start_time", "00:00")
    end_time = request.args.get("end_time", "01:00")

    try:
        rows, _files_used, _start_sec, _end_sec = _collect_archive_rows_by_time_range(date_str, start_time, end_time)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not rows:
        return jsonify({"error": "Data archive tidak ditemukan pada rentang waktu tersebut"}), 404

    try:
        st = _build_mseed_stream_from_rows(rows, date_str)
        buf = io.BytesIO()
        st.write(buf, format="MSEED")
        buf.seek(0)

        fname = _range_export_filename("mseed", date_str, start_time, end_time)
        return Response(
            buf.read(),
            mimetype="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-store, no-cache",
            },
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/export/csv")
def api_export_csv():
    date_str = request.args.get("date", "")
    hour = request.args.get("hour", "00").zfill(2)
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return jsonify({"error": "Format tanggal salah"}), 400

    fpath = _archive_csv_path(dt, hour)
    if not os.path.exists(fpath):
        return jsonify({"error": "File tidak ditemukan"}), 404

    return send_file(
        fpath,
        as_attachment=True,
        download_name=os.path.basename(fpath),
        mimetype="text/csv",
    )


@app.route("/api/export/mseed")
def api_export_mseed():
    if not OBSPY_OK:
        return jsonify({"error": "obspy tidak tersedia di server"}), 503

    date_str = request.args.get("date", "")
    hour = request.args.get("hour", "00").zfill(2)
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except Exception:
        return jsonify({"error": "Format tanggal salah"}), 400

    fpath = _archive_csv_path(dt, hour)
    if not os.path.exists(fpath):
        return jsonify({"error": "File tidak ditemukan"}), 404

    try:
        rows = _read_archive_rows(fpath)
        if not rows:
            return jsonify({"error": "File kosong"}), 204

        st = _build_mseed_stream_from_rows(rows, date_str)
        buf = io.BytesIO()
        st.write(buf, format="MSEED")
        buf.seek(0)

        fname = f"IMS_RASP1_{dt.strftime('%Y%m%d')}_{hour}.mseed"
        return Response(
            buf.read(),
            mimetype="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-store, no-cache",
            },
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def _event_with_location(event: dict) -> dict:
    """
    Pastikan data event lama dan baru selalu memiliki kolom location,
    latitude, dan longitude untuk tampilan Event List, Telegram, dan integrasi lain.
    Event lama yang belum menyimpan koordinat akan diberi fallback koordinat konfigurasi aktif.
    """
    item = dict(event or {})
    loc = item.get("location") if isinstance(item.get("location"), dict) else {}
    lat = item.get("latitude", loc.get("latitude", SENSOR_LATITUDE))
    lon = item.get("longitude", loc.get("longitude", SENSOR_LONGITUDE))

    try:
        lat = round(float(lat), 6)
    except Exception:
        lat = round(float(SENSOR_LATITUDE), 6)

    try:
        lon = round(float(lon), 6)
    except Exception:
        lon = round(float(SENSOR_LONGITUDE), 6)

    item["location"] = {"latitude": lat, "longitude": lon}
    item["latitude"] = lat
    item["longitude"] = lon
    return item


@app.route("/api/events")
def api_events():
    date_filter = str(request.args.get("date", "") or "").strip()

    events = []
    pattern = os.path.join(FOLDER_EVENT, "**", "*.json")
    for fp in sorted(glob.glob(pattern, recursive=True)):
        try:
            with open(fp, encoding="utf-8") as f:
                events.append(_event_with_location(json.load(f)))
        except Exception:
            pass

    for item in gempa_list:
        item = _event_with_location(item)
        if item not in events:
            events.append(item)

    if date_filter:
        filtered = []
        for item in events:
            waktu = str(item.get("waktu", "") or "").strip()
            tanggal = str(item.get("tanggal", "") or "").strip()
            item_date = ""
            if len(waktu) >= 10 and waktu[4:5] == "-" and waktu[7:8] == "-":
                item_date = waktu[:10]
            elif tanggal:
                item_date = tanggal[:10]
            if item_date == date_filter:
                filtered.append(item)
        events = filtered

    def _event_sort_key(item):
        waktu = str(item.get("waktu", "") or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(waktu, fmt)
            except Exception:
                pass
        return datetime.min

    events.sort(key=_event_sort_key, reverse=True)
    return jsonify(events[:100])


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        return jsonify(_runtime_config_view())

    try:
        data = request.get_json(force=True)
        set_config(
            wsta=data.get("wsta"),
            wlta=data.get("wlta"),
            thres_on=data.get("thres_on"),
            thres_off=data.get("thres_off"),
        )
        _set_sensor_location(
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
        )
        runtime_cfg = _runtime_config_view()
        os.makedirs("data", exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(runtime_cfg, f, indent=2)
        return jsonify({"ok": True, "config": runtime_cfg})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400



@app.route("/api/mqtt/status", methods=["GET"])
def api_mqtt_status():
    return jsonify({"ok": True, "mqtt": _mqtt_cfg_view()})


@app.route("/api/telegram/status", methods=["GET"])
def api_telegram_status():
    return jsonify({"ok": True, "telegram": _telegram_cfg_view()})


@app.route("/api/mqtt/config", methods=["GET", "POST"])
def api_mqtt_config():
    if request.method == "GET":
        return jsonify({"ok": True, "config": _mqtt_cfg_view()})

    try:
        data = request.get_json(force=True)
        cfg = _load_mqtt_config()
        allowed = {
            "enabled", "host", "port", "username", "password", "client_id",
            "base_topic", "keepalive", "qos_live", "qos_alert",
            "live_interval_sec", "update_interval_sec", "status_interval_sec",
            "retain_status",
        }
        for key, value in data.items():
            if key in allowed:
                cfg[key] = value
        cfg["port"] = int(cfg.get("port", 1883))
        cfg["keepalive"] = int(cfg.get("keepalive", 30))
        cfg["qos_live"] = int(cfg.get("qos_live", 0))
        cfg["qos_alert"] = int(cfg.get("qos_alert", 1))
        cfg["live_interval_sec"] = float(cfg.get("live_interval_sec", 1.0))
        cfg["update_interval_sec"] = float(cfg.get("update_interval_sec", 1.0))
        cfg["status_interval_sec"] = float(cfg.get("status_interval_sec", 30.0))
        cfg["retain_status"] = bool(cfg.get("retain_status", True))
        _save_mqtt_config(cfg)
        _mqtt_shutdown()
        if bool(cfg.get("enabled")):
            _mqtt_ensure_client()
        return jsonify({"ok": True, "config": _mqtt_cfg_view()})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/mqtt/test", methods=["POST"])
def api_mqtt_test():
    try:
        data = request.get_json(silent=True) or {}
        location = _get_sensor_location()
        payload = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": "test",
            "message": data.get("message", "Tes publish dari Flask"),
            "station": f"{NETWORK}.{STATION}.{LOCATION}",
            "location": location,
            "latitude": location["latitude"],
            "longitude": location["longitude"],
            "sensor": "ADXL345 2g 100Hz",
        }
        ok = _mqtt_publish_json("event/test", payload, qos=_load_mqtt_config().get("qos_alert", 1))
        if not ok:
            return jsonify({"ok": False, "mqtt": _mqtt_cfg_view(), "payload": payload}), 503
        return jsonify({"ok": True, "mqtt": _mqtt_cfg_view(), "payload": payload})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/shutdown", methods=["POST"])
def shutdown():
    subprocess.Popen(["sudo", "shutdown", "-h", "now"])
    return jsonify({"status": "shutting down"})


# ── Kontrol sistem via button ──────────────────────────────────────────────────
def _load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
            set_config(**cfg)
            _set_sensor_location(
                latitude=cfg.get("latitude"),
                longitude=cfg.get("longitude"),
            )
        print("[CONFIG] Dimuat dari file")
    except Exception:
        pass

    try:
        if not os.path.exists(MQTT_CONFIG_PATH):
            _save_mqtt_config(_default_mqtt_config())
            print("[MQTT] Config default dibuat")
    except Exception as exc:
        print(f"[MQTT] Gagal siapkan config default: {exc}")


def aktifkan_sistem():
    global sensor_thread, sistem_running, _stop_event, t_start_global, _offset_z_g
    global _lcd_alarm_until_ts, _last_lcd_normal_ts, _lcd_event_snapshot
    global is_gempa, gempa_info, web_gempa_info

    if sistem_running:
        return

    print("[SISTEM] Mengaktifkan...")
    t_start_global = datetime.now()
    is_gempa = False
    gempa_info = {}
    web_gempa_info = {}
    try:
        if callable(reset_detector_state):
            reset_detector_state(clear_buffers=True)
    except Exception as exc:
        print(f"[DETECTOR] reset start gagal: {exc}")

    if HARDWARE_MODE:
        try:
            lcd_message("IMS Seismograph", "Starting up...", backlight=True)
            time.sleep(1.5)
        except Exception:
            pass

    print("[KALIBRASI] Mulai...")
    if HARDWARE_MODE:
        try:
            lcd_message("Kalibrasi...", "Jangan gerak!")
        except Exception:
            pass

        samples = []
        for _ in range(200):
            try:
                _x, _y, z = get_acceleration_g()  # noqa: F841
                samples.append(z)
            except Exception:
                pass
            time.sleep(0.005)

        if samples:
            _offset_z_g = float(np.mean(samples))
            print(f"[KALIBRASI] Z offset = {_offset_z_g:.6f}g")

    if _mqtt_enabled():
        _mqtt_ensure_client()

    _stop_event = threading.Event()
    sistem_running = True
    sensor_thread = threading.Thread(target=loop_sensor, args=(_stop_event,), daemon=True)
    sensor_thread.start()
    print("[SISTEM] Sensor thread dimulai")

    if HARDWARE_MODE:
        try:
            lcd_message("IMS Active", "Logging ON")
            time.sleep(1)
            now_waktu = get_time()
            lcd_normal(now_waktu)
            _lcd_alarm_until_ts = 0.0
            _lcd_event_snapshot = {}
            _last_lcd_normal_ts = time.time()
        except Exception as exc:
            print(f"[LCD] startup display error: {exc}")


def matikan_sistem():
    global sistem_running, _stop_event, _lcd_alarm_until_ts, _last_lcd_normal_ts, _lcd_event_snapshot
    global is_gempa, gempa_info, web_gempa_info
    if not sistem_running:
        return
    print("[SISTEM] Mematikan...")
    sistem_running = False
    _stop_event.set()
    if sensor_thread and sensor_thread.is_alive():
        sensor_thread.join(timeout=5)
    if HARDWARE_MODE:
        try:
            lcd_standby()
        except Exception:
            pass
    _lcd_alarm_until_ts = 0.0
    _lcd_event_snapshot = {}
    _last_lcd_normal_ts = 0.0
    is_gempa = False
    gempa_info = {}
    web_gempa_info = {}
    try:
        if callable(reset_detector_state):
            reset_detector_state(clear_buffers=False)
    except Exception as exc:
        print(f"[DETECTOR] reset stop gagal: {exc}")
    _mqtt_shutdown()
    print("[SISTEM] OFF")


# ── Main ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 56)
    print("  IMS Seismograph Data Logger")
    print(f"  ObsPy  : {'OK — export MiniSEED aktif' if OBSPY_OK else 'Tidak tersedia'}")
    print(f"  Mode   : {'HARDWARE' if HARDWARE_MODE else 'SIMULASI'}")
    print(f"  LCD    : {'OK' if LCD_READY else 'Tidak siap / fallback'}")
    print("  Storage: CSV per jam di data/archive/YYYY/MM/DD/")
    print(f"  MQTT   : {'OK' if MQTT_OK else 'paho-mqtt belum terpasang'}")
    print("-" * 56)
    print("  LOG PENGUJIAN HARDWARE AKTIF:")
    print("  [TEST #2] ADXL345  — data X/Y/Z dicetak setiap 5 detik")
    print("  [TEST #3] LCD I2C  — konfirmasi tampilan normal & gempa")
    print("  [TEST #4] Button   — log ON/OFF dari GPIO16")
    print("  [TEST #5] RTC DS3231 — waktu & drift dicetak tiap 5 detik")
    print("  [QoS]    MQTT      — t_kirim dicetak saat event dikirim")
    print("=" * 56)

    buat_folder()
    _load_config()
#    auto_sync_rtc()

    # ── [TEST #5] RTC DS3231 ──────────────────────────────────────────────────
    # Verifikasi: waktu RTC terbaca dan sinkron setelah sistem menyala/mati.
    if HARDWARE_MODE:
        print("-" * 56)
        print("  [TEST #5] RTC DS3231")
        try:
            rtc_now = get_time()
            print(f"  Waktu RTC saat boot  : {rtc_now.strftime('%Y-%m-%d %H:%M:%S')}")
            # Bandingkan dengan waktu sistem Pi sebagai referensi
            sys_now = datetime.now()
            selisih = abs((sys_now - rtc_now).total_seconds())
            print(f"  Waktu sistem Pi      : {sys_now.strftime('%Y-%m-%d %H:%M:%S')}")
            print(f"  Selisih RTC vs sistem: {selisih:.1f} detik")
            if selisih <= 5:
                print("  Status RTC           : OK — waktu sinkron (selisih <= 5 detik)")
            else:
                print(f"  Status RTC           : PERIKSA — selisih {selisih:.1f} detik (> 5 detik)")
        except Exception as exc:
            print(f"  Status RTC           : GAGAL DIBACA — {exc}")
        print("-" * 56)

    # ── [TEST #2] ADXL345 — baca awal sebelum kalibrasi ─────────────────────
    # Verifikasi: sensor bisa membaca tiga sumbu saat boot.
    if HARDWARE_MODE:
        print("  [TEST #2] Sensor ADXL345 — Pembacaan Awal")
        try:
            tx, ty, tz = get_acceleration_g()
            print(f"  X = {tx:+.6f} g")
            print(f"  Y = {ty:+.6f} g")
            print(f"  Z = {tz:+.6f} g  (diharapkan ~1.0 g saat diam)")
            print("  Status ADXL345       : OK — tiga sumbu terbaca")
        except Exception as exc:
            print(f"  Status ADXL345       : GAGAL — {exc}")
        print("-" * 56)

    if HARDWARE_MODE:
        try:
            lcd_init_screen()
        except Exception:
            pass

    try:
        from button import monitor_button, cleanup
        import atexit

        atexit.register(cleanup)
        t_btn = threading.Thread(
            target=monitor_button,
            args=(aktifkan_sistem, matikan_sistem),
            daemon=True,
        )
        t_btn.start()
        print("[BUTTON] Monitor GPIO16 aktif")
        print("[TEST #4] Push Button: tekan tombol untuk ON, tekan lagi untuk OFF.")
        print("          Perhatikan log [BUTTON] → ON / [BUTTON] → OFF di terminal.")
    except Exception as exc:
        print(f"[WARN] Button tidak tersedia: {exc}")
        aktifkan_sistem()

    print("[INFO] Web: http://seismograph.local:5000")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
