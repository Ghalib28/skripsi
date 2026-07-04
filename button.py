# button.py
# Perbaikan:
# - Mendukung siklus ON → OFF → ON → OFF tanpa cabut adaptor
# - Debounce lebih baik (50ms → 80ms)
# - Log state lebih informatif

import RPi.GPIO as GPIO
import time

BUTTON_PIN = 16  # GPIO16 = Pin 36

GPIO.setmode(GPIO.BCM)
GPIO.setup(BUTTON_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)


def get_state() -> bool:
    """
    Baca state tombol self-lock.
    LOW  = tombol ON  (terkunci/tertekan)
    HIGH = tombol OFF (tidak tertekan)
    Mengembalikan True jika tombol ON.
    """
    return GPIO.input(BUTTON_PIN) == GPIO.LOW


def monitor_button(on_activate, on_deactivate):
    """
    Monitor perubahan state self-lock secara terus-menerus.

    on_activate   → dipanggil setiap kali tombol diklik ke posisi ON
    on_deactivate → dipanggil setiap kali tombol diklik ke posisi OFF

    Loop ini tidak pernah berhenti, sehingga sistem bisa dinyalakan
    ulang berkali-kali tanpa harus mencabut adaptor.
    """
    state_prev = get_state()
    print(f"[BUTTON] Monitor aktif — state awal: {'ON' if state_prev else 'OFF'}")

    # Jika saat boot tombol sudah dalam posisi ON, langsung aktifkan
    if state_prev:
        print("[BUTTON] Tombol sudah ON saat boot — sistem langsung diaktifkan")
        on_activate()

    while True:
        time.sleep(0.1)
        state_now = get_state()

        if state_now != state_prev:
            # Debounce: tunggu 80 ms lalu baca ulang
            time.sleep(0.08)
            state_now = get_state()

            if state_now and not state_prev:
                # ── Tombol baru diklik ke ON ──
                print("[BUTTON] → ON  — mengaktifkan sistem...")
                on_activate()

            elif not state_now and state_prev:
                # ── Tombol baru diklik ke OFF ──
                print("[BUTTON] → OFF — mematikan sistem...")
                on_deactivate()

            state_prev = state_now


def cleanup():
    """Bersihkan resource GPIO saat program keluar."""
    GPIO.cleanup()
