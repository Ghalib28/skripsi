# sensor.py
import board
import busio
import adafruit_adxl34x
import adafruit_ds3231
from datetime import datetime

# Init I2C
i2c = busio.I2C(board.SCL, board.SDA)

# Init ADXL345
accelerometer = adafruit_adxl34x.ADXL345(i2c)
accelerometer.range = adafruit_adxl34x.Range.RANGE_2_G
accelerometer.data_rate = adafruit_adxl34x.DataRate.RATE_100_HZ

# Init DS3231
rtc = adafruit_ds3231.DS3231(i2c)

def get_acceleration():
    """Baca akselerasi X, Y, Z dalam m/s²"""
    x, y, z = accelerometer.acceleration
    return x, y, z

def get_raw():
    """Baca raw data X, Y, Z"""
    return accelerometer.raw_x, accelerometer.raw_y, accelerometer.raw_z

def get_time():
    """Baca waktu dari DS3231 RTC"""
    t = rtc.datetime
    return datetime(t.tm_year, t.tm_mon, t.tm_mday,
                    t.tm_hour, t.tm_min, t.tm_sec)

def set_time(dt):
    """Set waktu RTC"""
    import time
    rtc.datetime = time.struct_time((
        dt.year, dt.month, dt.day,
        dt.hour, dt.minute, dt.second,
        0, -1, -1
    ))


def get_acceleration_g():
    """Baca akselerasi X, Y, Z dalam satuan g."""
    x, y, z = get_acceleration()
    g_si = 9.80665
    return x / g_si, y / g_si, z / g_si
