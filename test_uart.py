import serial

ser = serial.Serial(
    "/dev/serial0",
    115200,
    timeout=1
)

print("Waiting for STM32 data...")

while True:
    data = ser.readline()

    if data:
        print(data.decode("utf-8", errors="replace").strip())