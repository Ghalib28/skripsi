# lcd_display.py
# Versi stabil berbasis referensi app.py lama:
# - Tidak mengubah API publik: lcd_normal, lcd_gempa, lcd_message, lcd_init_screen, lcd_standby, lcd_off
# - Fokus hanya di tampilan LCD agar tidak flicker / tulisan hilang
# - Hindari lcd.clear() berulang pada update normal
# - Tulis per baris 16 karakter penuh agar tampilan stabil
# - Simpan cache tampilan; jika isi sama, tidak ditulis ulang
# - Waiting screen langsung tampil dengan backlight OFF (layar gelap)

from RPLCD.i2c import CharLCD
import threading
import time

LCD_ADDRESS = 0x27
LCD_COLS = 16
LCD_ROWS = 2

_lcd_lock = threading.Lock()
_last_lines = ["", ""]
_last_backlight = None
_lcd = None
lcd_ready = False


def _fit(text: str) -> str:
    """Pastikan string tepat 16 karakter."""
    text = "" if text is None else str(text)
    if len(text) > LCD_COLS:
        return text[:LCD_COLS]
    return text.ljust(LCD_COLS)


def _set_backlight(state: bool):
    global _last_backlight
    if not lcd_ready:
        return
    if _last_backlight is state:
        return
    _lcd.backlight_enabled = bool(state)
    _last_backlight = bool(state)


def _write_lines(line1: str, line2: str, backlight: bool = True, force: bool = False):
    """Tulis 2 baris LCD secara stabil tanpa clear berulang."""
    global _last_lines

    if not lcd_ready:
        return

    line1 = _fit(line1)
    line2 = _fit(line2)

    with _lcd_lock:
        try:
            _set_backlight(backlight)

            if force or _last_lines[0] != line1:
                _lcd.cursor_pos = (0, 0)
                _lcd.write_string(line1)
                _last_lines[0] = line1

            if force or _last_lines[1] != line2:
                _lcd.cursor_pos = (1, 0)
                _lcd.write_string(line2)
                _last_lines[1] = line2

        except Exception as e:
            print(f"[LCD] Write error: {e}")
            # 1x retry ringan
            try:
                time.sleep(0.03)
                _set_backlight(backlight)
                _lcd.cursor_pos = (0, 0)
                _lcd.write_string(line1)
                _lcd.cursor_pos = (1, 0)
                _lcd.write_string(line2)
                _last_lines[0] = line1
                _last_lines[1] = line2
            except Exception as e2:
                print(f"[LCD] Retry write error: {e2}")


try:
    _lcd = CharLCD(
        i2c_expander="PCF8574",
        address=LCD_ADDRESS,
        port=1,
        cols=LCD_COLS,
        rows=LCD_ROWS,
        dotsize=8,
        auto_linebreaks=False,
        charmap="A02",
    )
    # Inisialisasi awal sekali saja
    _lcd.clear()
    time.sleep(0.05)
    _lcd.home()
    _lcd.backlight_enabled = False
    lcd_ready = True
    _last_backlight = False
except Exception as e:
    print(f"[LCD] Error inisialisasi: {e}")
    lcd_ready = False


def lcd_backlight(state: bool):
    if not lcd_ready:
        return
    with _lcd_lock:
        try:
            _set_backlight(state)
        except Exception as e:
            print(f"[LCD] Backlight error: {e}")


def lcd_init_screen():
    """
    Saat boot:
    - langsung tampil Waiting / Tekan Tombol ON
    - backlight OFF sesuai permintaan
    """
    if not lcd_ready:
        return
    _write_lines("Waiting...", "Tekan Tombol ON", backlight=False, force=True)


def lcd_normal(waktu):
    """
    Tampilan normal stabil.
    Baris 1: DD/MM/YYYY
    Baris 2: HH:MM:SS NORMAL
    """
    if not lcd_ready:
        return
    try:
        line1 = waktu.strftime("%d/%m/%Y")
        line2 = f"{waktu.strftime('%H:%M:%S')} NORMAL"
        _write_lines(line1, line2, backlight=True, force=False)
    except Exception as e:
        print(f"[LCD] Normal error: {e}")


def lcd_gempa(waktu, pga, mmi):
    """Tampilan saat trigger gempa."""
    if not lcd_ready:
        return
    try:
        line1 = f"PGA:{float(pga):.4f}g"
        line2 = f"MMI:{int(mmi)} {waktu.strftime('%H:%M:%S')}"
        _write_lines(line1, line2, backlight=True, force=True)
    except Exception as e:
        print(f"[LCD] Gempa error: {e}")


def lcd_message(baris1: str, baris2: str = "", backlight: bool = True):
    """Pesan umum dua baris."""
    if not lcd_ready:
        return
    _write_lines(baris1, baris2, backlight=backlight, force=True)


def lcd_standby():
    """
    Setelah sistem dimatikan:
    - tampil Waiting / Tekan Tombol ON
    - backlight OFF
    """
    if not lcd_ready:
        return
    _write_lines("Waiting...", "Tekan Tombol ON", backlight=False, force=True)


def lcd_off():
    """Matikan LCD sepenuhnya."""
    global _last_lines
    if not lcd_ready:
        return
    with _lcd_lock:
        try:
            _lcd.clear()
            time.sleep(0.02)
            _lcd.backlight_enabled = False
            _last_lines = ["", ""]
        except Exception as e:
            print(f"[LCD] Off error: {e}")
