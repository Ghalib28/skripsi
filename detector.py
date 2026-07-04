# detector.py
# PERBAIKAN:
# 1. STA/LTA → simple moving average sesuai rumus teori
#    STA/LTA = (ΣX(i)/N) / (ΣY(j)/M)
# 2. hitung_mmi() → lookup table dari tabel MMI (Mega dkk., 2024)

import numpy as np
from collections import deque
from datetime import datetime

# ============================================================
# KONFIGURASI STA/LTA
# ============================================================
SAMPLING_RATE = 100      # Hz
WSTA          = 0.5      # detik window STA  → N = 50 sampel
WLTA          = 5.0      # detik window LTA  → M = 500 sampel
THRES_ON      = 3.0      # threshold trigger ON
THRES_OFF     = 1.5      # threshold trigger OFF

# ============================================================
# KONFIGURASI PGA
# ============================================================
# ADXL345 range 2G: 3.9 mg/LSB × 9.80665 = 0.038283 m/s² per LSB
CF = 0.038283

# ============================================================
# BUFFER STA/LTA
# ============================================================
buffer_size   = int(WLTA * SAMPLING_RATE * 2)
data_buffer_x = deque(maxlen=buffer_size)
data_buffer_y = deque(maxlen=buffer_size)
data_buffer_z = deque(maxlen=buffer_size)

# State trigger
is_triggered = False
trigger_time = None

# Cache detail STA/LTA terkini
last_sta_value = 0.0
last_lta_value = 0.0
last_stalta_value = 0.0


# ============================================================
# RUNTIME CONFIG API (kompatibel dengan app lama/baru)
# ============================================================
def set_config(**kw):
    """
    Dipakai oleh endpoint /api/config dan loader config JSON.
    """
    global WSTA, WLTA, THRES_ON, THRES_OFF, buffer_size
    global data_buffer_x, data_buffer_y, data_buffer_z

    updated = False
    if kw.get("wsta") is not None:
        WSTA = float(kw["wsta"])
        updated = True
    if kw.get("wlta") is not None:
        WLTA = float(kw["wlta"])
        updated = True
    if kw.get("thres_on") is not None:
        THRES_ON = float(kw["thres_on"])
    if kw.get("thres_off") is not None:
        THRES_OFF = float(kw["thres_off"])

    if updated:
        # Rebuild buffer jika window berubah
        buffer_size = max(10, int(WLTA * SAMPLING_RATE * 2))
        old_x = list(data_buffer_x)
        old_y = list(data_buffer_y)
        old_z = list(data_buffer_z)
        data_buffer_x = deque(old_x[-buffer_size:], maxlen=buffer_size)
        data_buffer_y = deque(old_y[-buffer_size:], maxlen=buffer_size)
        data_buffer_z = deque(old_z[-buffer_size:], maxlen=buffer_size)

def get_config():
    """Ambil konfigurasi runtime detector."""
    return {
        "wsta": float(WSTA),
        "wlta": float(WLTA),
        "thres_on": float(THRES_ON),
        "thres_off": float(THRES_OFF),
    }

# ============================================================
# FUNGSI STA/LTA — SIMPLE MOVING AVERAGE (sesuai teori)
# ============================================================
def hitung_stalta_detail(data):
    """
    Hitung detail STA, LTA, dan rasio STA/LTA
    dengan rumus:
        STA/LTA = (Σ X(i) / N) / (Σ Y(j) / M)
    """
    nsta = int(WSTA * SAMPLING_RATE)
    nlta = int(WLTA * SAMPLING_RATE)

    arr = np.abs(np.array(data, dtype=float))

    if len(arr) < nlta:
        return {
            "sta": 0.0,
            "lta": 0.0,
            "stalta": 0.0,
        }

    arr = arr[-nlta:]

    sta_val = float(np.mean(arr[-nsta:]))
    lta_val = float(np.mean(arr))

    if lta_val == 0.0:
        ratio = 0.0
    else:
        ratio = float(sta_val / lta_val)

    return {
        "sta": sta_val,
        "lta": lta_val,
        "stalta": ratio,
    }


def hitung_stalta(data):
    """
    Kompatibilitas lama: tetap return rasio saja.
    """
    return hitung_stalta_detail(data)["stalta"]

# ============================================================
# CEK TRIGGER
# ============================================================
def cek_trigger(x, y, z, waktu):
    """
    Cek apakah terjadi trigger gempa berdasarkan STA/LTA.
    Return: (is_triggered, stalta_value, trigger_time)
    """
    global is_triggered, trigger_time
    global last_sta_value, last_lta_value, last_stalta_value

    data_buffer_x.append(x)
    data_buffer_y.append(y)
    data_buffer_z.append(z)

    detail = hitung_stalta_detail(list(data_buffer_z))
    last_sta_value = float(detail["sta"])
    last_lta_value = float(detail["lta"])
    last_stalta_value = float(detail["stalta"])
    stalta_val = detail["stalta"]

    if stalta_val >= THRES_ON and not is_triggered:
        is_triggered = True
        trigger_time = waktu

    elif stalta_val < THRES_OFF and is_triggered:
        is_triggered = False

    return is_triggered, stalta_val, trigger_time


# ============================================================
# HITUNG PGA (teori Liu)
# a(ti) = sqrt(ax^2 + ay^2 + az^2)
# PGA    = max[a(ti)]  -> pada realtime, fungsi ini memberi a(ti) per sampel
# ============================================================

def hitung_resultan_3sumbu(x, y, z, offset_z=0.0):
    """
    Hitung magnitudo sintetis 3-sumbu dalam satuan g.

    Parameter:
    - x, y, z    : percepatan sumbu X, Y, Z dalam g
    - offset_z   : offset gravitasi/statik pada sumbu Z
    """
    xg = float(x)
    yg = float(y)
    zg = float(z) - float(offset_z)
    return float(np.sqrt((xg ** 2) + (yg ** 2) + (zg ** 2)))


def hitung_pga(x, y=None, z=None, offset_z=1.0):
    """
    Hitung PGA dalam satuan g.

    Mode:
    - hitung_pga(x_g, y_g, z_g, offset_z=1.0)
      -> return magnitudo sintetis 3-sumbu per sampel:
         sqrt(x^2 + y^2 + (z-offset_z)^2)

    - hitung_pga(raw_z)
      -> fallback kompatibilitas lama: raw ADXL345 -> g

    - hitung_pga(acc_scalar_g)
      -> absolut nilai scalar g
    """
    if y is not None and z is not None:
        return hitung_resultan_3sumbu(x, y, z, offset_z=offset_z)

    val = float(x)
    if abs(val) > 5:
        # fallback kompatibilitas: raw ADXL345 -> g
        return float(abs(val) * 0.0039)

    return float(abs(val))

# ============================================================
# HITUNG MMI — LOOKUP TABLE (Mega dkk., 2024)
# PGA memakai satuan g, PGV memakai cm/s
# ============================================================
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


def _lookup_mmi(value, table):
    v = max(float(value or 0.0), 0.0)
    for batas, mmi in table:
        if v >= batas:
            return int(mmi)
    return 1


def hitung_mmi_from_pga(pga_g):
    return _lookup_mmi(pga_g, _MMI_PGA_TABLE_G)


def hitung_mmi_from_pgv(pgv_cm_s):
    return _lookup_mmi(pgv_cm_s, _MMI_PGV_TABLE_CM_S)


def hitung_mmi(pga_g, pgv_cm_s=None):
    """
    Hitung MMI akhir dari dua acuan:
    - PGA dalam g
    - PGV dalam cm/s

    Nilai akhir memakai level yang lebih tinggi agar tidak underestimate.
    """
    mmi_pga = hitung_mmi_from_pga(pga_g)
    mmi_pgv = hitung_mmi_from_pgv(0.0 if pgv_cm_s is None else pgv_cm_s)
    return int(max(mmi_pga, mmi_pgv))


def hitung_mmi_detail(pga_g, pgv_cm_s=None):
    mmi_pga = hitung_mmi_from_pga(pga_g)
    mmi_pgv = hitung_mmi_from_pgv(0.0 if pgv_cm_s is None else pgv_cm_s)
    return {
        "mmi_pga": int(mmi_pga),
        "mmi_pgv": int(mmi_pgv),
        "mmi": int(max(mmi_pga, mmi_pgv)),
    }


# ============================================================
# LABEL MMI
# ============================================================
def get_mmi_label(mmi):

    """Label deskripsi MMI sesuai tabel Mega dkk. (2024)"""
    labels = {
        0:  "Tidak terasa",
        1:  "Tidak terasa",
        2:  "Lemah",
        3:  "Lemah",
        4:  "Ringan",
        5:  "Biasa/Sedang",
        6:  "Kuat",
        7:  "Sangat Kuat",
        8:  "Parah",
        9:  "Sangat Parah",
        10: "Ekstrem",
        11: "Ekstrem",
        12: "Ekstrem",
    }
    return labels.get(mmi, "Tidak diketahui")


# ============================================================
# NILAI STA/LTA TERKINI
# ============================================================
def get_stalta_value():
    """Ambil nilai STA/LTA terkini dari buffer Z."""
    if len(data_buffer_z) < int(WLTA * SAMPLING_RATE):
        return 0.0
    return float(last_stalta_value or hitung_stalta(list(data_buffer_z)))


def get_stalta_detail():
    """Ambil detail STA/LTA terkini dari buffer Z."""
    if len(data_buffer_z) < int(WLTA * SAMPLING_RATE):
        return {"sta": 0.0, "lta": 0.0, "stalta": 0.0}
    if last_lta_value == 0.0 and last_sta_value == 0.0 and last_stalta_value == 0.0:
        return hitung_stalta_detail(list(data_buffer_z))
    return {
        "sta": float(last_sta_value),
        "lta": float(last_lta_value),
        "stalta": float(last_stalta_value),
    }


# ============================================================
# INTEGRASI VELOCITY & PGV
# ============================================================
def integrate_velocity_cm_s(acc_g, sampling_rate=SAMPLING_RATE, cutoff_hz=0.075):
    """
    Integrasi acceleration (g) -> velocity (cm/s) dengan baseline removal sederhana
    dan high-pass filter ringan untuk mengurangi drift.
    """
    arr = np.asarray(acc_g, dtype=float)
    if arr.size == 0:
        return np.array([], dtype=np.float32)

    arr = arr - float(np.median(arr))
    acc = arr * 9.80665
    dt = 1.0 / float(sampling_rate)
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


def hitung_pgv(vx_cm_s, vy_cm_s=None, vz_cm_s=None):
    """
    Hitung PGV dari komponen velocity (cm/s).
    Jika hanya satu array diberikan -> peak absolut komponen itu.
    Jika 3 komponen diberikan -> peak magnitudo resultan 3-sumbu.
    """
    vx = np.asarray(vx_cm_s, dtype=float)
    if vy_cm_s is None and vz_cm_s is None:
        return float(np.max(np.abs(vx))) if vx.size else 0.0

    vy = np.asarray(vy_cm_s if vy_cm_s is not None else np.zeros_like(vx), dtype=float)
    vz = np.asarray(vz_cm_s if vz_cm_s is not None else np.zeros_like(vx), dtype=float)
    mag = np.sqrt((vx ** 2) + (vy ** 2) + (vz ** 2))
    return float(np.max(mag)) if mag.size else 0.0
