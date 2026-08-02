# IMS Seismograph (ADXL345 + Raspberry Pi)

Sistem pencatat getaran / seismograf mini berbasis **Raspberry Pi 4B** dan sensor akselerometer **ADXL345**, dengan waktu presisi dari **RTC DS3231**, tampilan status di **LCD I2C 16x2**, dan kontrol ON/OFF via **push button self-lock**. Data getaran dianalisis secara realtime menggunakan metode **STA/LTA** untuk mendeteksi event gempa, menghitung **PGA**, **PGV**, dan **MMI**, lalu disimpan sebagai arsip CSV per jam dan ditampilkan lewat web dashboard (Flask + SeisplotJS).

## Fitur

- Akuisisi data 3-sumbu (X, Y, Z) dari ADXL345 pada 100 Hz
- Deteksi event gempa otomatis (algoritma STA/LTA)
- Perhitungan PGA (Peak Ground Acceleration), PGV (Peak Ground Velocity), dan MMI (Modified Mercalli Intensity)
- Waktu akurat dari RTC DS3231 (tetap berjalan walau Raspberry Pi mati/reboot)
- Tampilan status di LCD I2C 16x2 (waktu, status normal, dan info saat trigger gempa)
- Kontrol ON/OFF sistem lewat push button self-lock (tanpa perlu cabut adaptor)
- Web dashboard realtime (grafik live waveform, arsip, export CSV/MiniSEED)
- Notifikasi opsional lewat MQTT dan Telegram saat terjadi event
- Mode simulasi otomatis jika perangkat keras belum terpasang (untuk pengembangan/testing di PC biasa)

## Kebutuhan Perangkat Keras

| No | Komponen                          | Keterangan                              |
|----|-----------------------------------|------------------------------------------|
| 1  | Raspberry Pi 4B                   | Unit pemroses utama                       |
| 2  | Sensor ADXL345                    | Akselerometer 3-sumbu, via I2C            |
| 3  | RTC DS3231                        | Modul real-time clock, via I2C            |
| 4  | LCD I2C 16x2                      | Tampilan status (alamat default `0x27`)   |
| 5  | Push button self-lock 5 pin       | Saklar ON/OFF sistem (terhubung ke GPIO16)|
| 6  | Power supply DC 5V 3A (USB Type-C)| Catu daya Raspberry Pi 4B                 |

### Skema Koneksi (ringkas)

- **ADXL345** dan **RTC DS3231** berbagi bus I2C yang sama dengan **LCD I2C 16x2** (SDA → GPIO2/Pin 3, SCL → GPIO3/Pin 5).
- **Push button self-lock** terhubung ke **GPIO16 (Pin 36)** dan **GND**, memakai pull-up internal (tombol menghubungkan pin ke GND saat ditekan/dikunci).
- Pastikan alamat I2C ADXL345, DS3231, dan LCD tidak bentrok. Cek dengan:
  ```bash
  sudo i2cdetect -y 1
  ```

## Kebutuhan Perangkat Lunak

- Raspberry Pi OS (Bullseye/Bookworm, 32-bit atau 64-bit) dengan **I2C diaktifkan**
- Python 3.9 atau lebih baru
- Paket Python:
  - `flask`
  - `numpy`
  - `adafruit-circuitpython-adxl34x`
  - `adafruit-circuitpython-ds3231`
  - `RPLCD`
  - `RPi.GPIO`
  - `paho-mqtt` (opsional, untuk notifikasi MQTT)
  - `obspy` (opsional, untuk export MiniSEED)

## Instalasi

### 1. Aktifkan I2C di Raspberry Pi

```bash
sudo raspi-config
```

Pilih **Interface Options → I2C → Enable**, lalu reboot:

```bash
sudo reboot
```

### 2. Update sistem & install dependensi OS

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3-pip python3-venv i2c-tools git
```

Cek apakah sensor sudah terdeteksi di bus I2C:

```bash
sudo i2cdetect -y 1
```

### 3. Clone repository

```bash
cd ~
git clone https://github.com/Ghalib28/IMS_ADXL345.git
cd IMS_ADXL345
```

### 4. Buat virtual environment & install dependensi Python

```bash
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install flask numpy RPLCD RPi.GPIO adafruit-circuitpython-adxl34x adafruit-circuitpython-ds3231
```

Opsional (aktifkan notifikasi MQTT dan/atau export MiniSEED):

```bash
pip install paho-mqtt obspy
```

### 5. Uji jalan manual (sebelum dipasang sebagai service)

```bash
python3 app.py
```

Perhatikan log di terminal:

- `Mode : HARDWARE` → semua sensor terdeteksi dan siap
- `Mode : SIMULASI` → salah satu komponen (sensor/detector) gagal diinisialisasi; sistem tetap berjalan memakai data simulasi untuk keperluan pengujian dashboard

Jika berhasil, dashboard bisa diakses di:

```
http://<ip-raspberry-pi>:5000
```

atau (jika mDNS aktif):

```
http://seismograph.local:5000
```

Tekan tombol push button self-lock ke posisi **ON** untuk mulai logging, dan ke posisi **OFF** untuk berhenti — tanpa perlu mencabut adaptor.

## Menjalankan sebagai Service (systemd)

Agar program berjalan otomatis saat Raspberry Pi dinyalakan/reboot dan otomatis restart jika crash, gunakan file `.service` yang sudah disediakan di repo ini: [`ims.service`](ims.service).

### 1. Sesuaikan path di file service (jika perlu)

Buka `ims.service` dan pastikan:

- `User=` sesuai dengan user yang menjalankan (default: `pi`)
- `WorkingDirectory=` dan `ExecStart=` sesuai lokasi clone repo (default: `/home/pi/IMS_ADXL345`)

### 2. Salin file service ke systemd

```bash
sudo cp ims.service /etc/systemd/system/ims.service
```

### 3. Reload systemd, aktifkan, dan jalankan service

```bash
sudo systemctl daemon-reload
sudo systemctl enable ims.service
sudo systemctl start ims.service
```

### 4. Cek status & log service

```bash
sudo systemctl status ims.service
journalctl -u ims.service -f
```

### Perintah tambahan yang berguna

```bash
sudo systemctl stop ims.service       # hentikan service
sudo systemctl restart ims.service    # restart service
sudo systemctl disable ims.service    # matikan auto-start saat boot
```

## Struktur Data

- `data/archive/YYYY/MM/DD/IMS_RASP1_YYYYMMDD_HH.csv` — arsip data mentah per jam
- `data/events/YYYY/MM/*.json` — catatan event gempa yang terdeteksi (trigger STA/LTA)
- `data/config.json` — konfigurasi runtime STA/LTA & lokasi sensor
- `data/mqtt_config.json` — konfigurasi koneksi MQTT (dibuat otomatis saat pertama kali dijalankan)

## Konfigurasi

Beberapa konfigurasi utama ada di bagian atas `app.py`:

| Variabel            | Default | Keterangan                                   |
|----------------------|---------|-----------------------------------------------|
| `SAMPLING_RATE`       | 100     | Frekuensi sampling sensor (Hz)                 |
| `GEMPA_DURASI`        | 10      | Jeda tanpa trigger (detik) untuk akhiri event   |
| `SENSOR_LATITUDE`     | -6.2    | Koordinat lokasi sensor                        |
| `SENSOR_LONGITUDE`    | 106.816666 | Koordinat lokasi sensor                    |
| `TELEGRAM_BOT_TOKEN`  | -       | Isi jika ingin notifikasi Telegram              |
| `TELEGRAM_CHAT_ID`    | -       | Isi jika ingin notifikasi Telegram              |

Parameter deteksi STA/LTA (`wsta`, `wlta`, `thres_on`, `thres_off`) dapat diubah lewat endpoint `GET/POST /api/config` tanpa restart program.

## Troubleshooting

- **`ModuleNotFoundError` saat start** → pastikan virtual environment sudah diaktifkan (`source venv/bin/activate`) sebelum `python3 app.py`, atau gunakan path Python virtual environment di `ims.service`.
- **Sensor tidak terbaca / mode SIMULASI terus** → cek koneksi I2C dengan `sudo i2cdetect -y 1`, pastikan ADXL345 dan DS3231 muncul di alamat bus.
- **LCD tidak menyala/blank** → cek alamat I2C LCD (`LCD_ADDRESS` di `lcd_display.py`, default `0x27`), sesuaikan bila hasil `i2cdetect` berbeda.
- **Push button tidak merespon** → pastikan wiring ke GPIO16 (Pin 36) dan GND benar, serta service dijalankan dengan user yang punya akses GPIO (biasanya user `pi` di grup `gpio`).
- **Service gagal start** → jalankan `journalctl -u ims.service -f` untuk melihat error detail, dan pastikan path `ExecStart`/`WorkingDirectory` di `ims.service` sudah sesuai.

## Lisensi

Belum ditentukan — silakan hubungi pemilik repository untuk informasi lisensi.
