# python3 - <<'PY'
import serial
import time

print("Opening UART...")

try:
    uart = serial.Serial('/dev/serial0', 115200, timeout=2)
    print("UART opened successfully")
    print("Listening for STM32 data for 15 seconds...")

    start = time.time()

    while time.time() - start < 15:
        data = uart.readline()
        if data:
            print("RECEIVED:", repr(data))

    uart.close()
    print("Test completed")

except Exception as e:
    print("UART ERROR:", e)
# PY
