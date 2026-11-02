
import socket

RF_IP = "192.168.10.10"
RF_PORT = 5025

def query(sock, command):
    sock.sendall((command + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Connection closed")
        data += chunk
    return data.decode().strip()

def write(sock, command):
    sock.sendall((command + "\n").encode())

try:
    with socket.create_connection((RF_IP, RF_PORT), timeout=5) as rf:
        rf.settimeout(5)

        print("Connected:", query(rf, "*IDN?"))

        # Disable RF output during test
        write(rf, "OUTP:STAT OFF")
        state = query(rf, "OUTP:STAT?")
        if state not in ("0", "+0"):
            raise RuntimeError("RF OFF not confirmed")

        # Read existing power setting
        old_power = query(rf, "SOUR:POW:LEV:IMM:AMPL?")
        print("Previous power:", old_power, "dBm")

        # Change setpoint to -29 dBm
        write(rf, "SOUR:POW:LEV:IMM:AMPL -29")

        # Read power setting again
        new_power = float(query(rf, "SOUR:POW:LEV:IMM:AMPL?"))
        print("New power:", new_power, "dBm")

        print("RF status:", query(rf, "OUTP:STAT?"))
        print("Instrument error:", query(rf, "SYST:ERR?"))

        if abs(new_power - (-29.0)) > 0.05:
            print("WARNING: Power readback mismatch")

except Exception as e:
    print("ERROR:", e)
