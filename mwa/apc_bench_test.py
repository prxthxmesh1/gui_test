"""Bench test for watts -> input dBm control in mwa13_v10.py, using the amplifier
curve measured in readings.pdf as the simulated amplifier. No hardware, no GUI.
Usage:  python3 apc_bench_test.py"""
import math, random, importlib.util, os, sys, json
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("mwa", os.path.join(here, "mwa13_v10.py"))
mwa = importlib.util.module_from_spec(spec); spec.loader.exec_module(mwa)

MEASURED = [(-15,14.75),(-14,16.6),(-13,18.26),(-12,19.68),(-11,21.18),(-10,22.53),(-9,23.96),
            (-8,25.16),(-7,26.66),(-6,28.05),(-5,29.59),(-4,31.15),(-3,32.7),(-2,34.28),(-1,35.95),
            (0,37.5),(1,39.15),(2,40.6),(3,42.16),(4,43.45),(5,44.8),(6,46.01),(7,47.24),(8,48.38),
            (9,49.7),(10,50.67),(11,51.71),(12,52.63),(12.7,53.0)]

class MeasuredPA:
    """Amplifier that behaves like readings.pdf, optionally with gain drift."""
    def __init__(self, gain_offset_db=0.0, noise=0.004, sensor="ok"):
        self.offset, self.noise, self.sensor = gain_offset_db, noise, sensor
    def out_dbm(self, g):
        pts = MEASURED
        if g <= pts[0][0]:
            o = pts[0][1] + 1.5 * (g - pts[0][0])
        elif g >= pts[-1][0]:
            o = pts[-1][1] + 0.5 * (g - pts[-1][0])
        else:
            for (g1, o1), (g2, o2) in zip(pts, pts[1:]):
                if g1 <= g <= g2:
                    o = o1 + (o2 - o1) * (g - g1) / (g2 - g1); break
        return o + self.offset
    def out_w(self, g):
        return 10 ** ((self.out_dbm(g) - 30) / 10)
    def measure(self, g):
        if self.sensor == "stuck_low":
            return 0.02
        return self.out_w(g) * (1 + random.uniform(-self.noise, self.noise))

def calibration():
    cal = mwa.PaCalibration(None)
    for g, o in MEASURED:
        cal.add_point(g, 10 ** ((o - 30) / 10))
    return cal

def run(name, pa, target, seconds=20, changes=(), vswr=1.15, cal="measured"):
    random.seed(1)
    c = mwa.PowerController(calibration() if cal == "measured" else cal)
    c.set_target(target)
    t, gen = 0.0, None
    start = c.start_level(); c.arm(start, t)
    pending = (start, t + 0.1)
    first_hold, fault, peak, log = None, None, 0.0, []
    while t < seconds:
        t = round(t + 0.05, 3)
        if pending and t >= pending[1]:
            gen = pending[0]; c.on_level_readback(gen, t); pending = None
        for when, new_target in changes:
            if abs(t - when) < 1e-9:
                c.set_target(new_target)
        if abs((t * 1000) % 500) < 1e-6 and gen is not None:
            meas = pa.measure(gen); peak = max(peak, meas)
            level, fault = c.step(t, meas, gen, vswr)
            log.append((t, gen, meas, c.phase))
            if fault:
                break
            if level is not None:
                pending = (level, t + 0.1)
            if c.phase == "holding" and first_hold is None:
                first_hold = t
    f = log[-1]
    print(f"\n== {name}")
    print(f"   start {start:+.2f} dBm | within ±1 % after {first_hold if first_hold else '—'} s | peak {peak:.2f} W")
    print(f"   final: input {f[1]:+.2f} dBm, output {f[2]:.3f} W (target {c.target_w:.1f} W, "
          f"error {100 * (f[2] - c.target_w) / c.target_w:+.2f} %), {c.phase}")
    if fault:
        print(f"   FAULT {fault[0]}: {fault[1]}")
    return c, fault, log, peak

ok = True
print("Calculated input for common targets (from the measured curve):")
cal = calibration(); pa = MeasuredPA()
for w in (1, 2, 5, 10, 15, 20, 30, 40, 50, 60, 80, 100, 120, 150, 180):
    c = mwa.PowerController(cal); c.set_target(w)
    lvl, src = c.input_for()
    err = 100 * (pa.out_w(lvl) - w) / w
    print(f"   {w:6.1f} W -> input {lvl:+6.2f} dBm -> amplifier gives {pa.out_w(lvl):8.3f} W ({err:+.2f} %)")
    ok &= abs(err) < 1.0

# target changed during treatment while VSWR is high: must not jump up
c, f, log, _ = run("High VSWR + target raised 10 -> 30 W: must not jump up", MeasuredPA(), 10.0, 12,
                   changes=((6.0, 30.0),), vswr=1.9)
ok &= f is None and log[-1][2] < 12.0

for w in (5.0, 10.0, 50.0, 100.0):
    c, f, log, peak = run(f"Treatment at {w:.0f} W with calibration", MeasuredPA(), w)
    ok &= f is None and c.phase == "holding" and abs(log[-1][2] - w) <= w * 0.01 and peak <= w * 1.05

c, f, log, peak = run("Target 5 -> 10 -> 30 W during treatment", MeasuredPA(), 5.0, 30,
                      changes=((8.0, 10.0), (18.0, 30.0)))
ok &= f is None and abs(log[-1][2] - 30.0) <= 0.3 and peak <= 30 * 1.05

c, f, log, peak = run("No calibration file (first run): search from -15 dBm", MeasuredPA(), 10.0, 30, cal=None)
ok &= f is None and c.phase == "holding" and peak <= 10 * 1.25

c, f, log, peak = run("Amplifier warmer: gain -0.5 dB vs calibration", MeasuredPA(-0.5), 50.0)
ok &= f is None and abs(log[-1][2] - 50.0) <= 0.5
c, f, log, peak = run("Amplifier gain +0.5 dB vs calibration", MeasuredPA(+0.5), 50.0)
ok &= f is None and abs(log[-1][2] - 50.0) <= 0.5

c, f, log, _ = run("Power sensor stuck low (with calibration): must STOP at once", MeasuredPA(sensor="stuck_low"), 10.0)
ok &= f is not None and f[0] == "APC_MISMATCH" and log[-1][1] <= 1.6
c, f, log, _ = run("Power sensor stuck low (no calibration): must STOP", MeasuredPA(sensor="stuck_low"), 10.0, cal=None)
ok &= f is not None and f[0] == "APC_NO_RESPONSE"
c, f, _, _ = run("Gain +3 dB vs calibration (wrong table): must STOP", MeasuredPA(+3.0), 20.0, 10)
ok &= f is not None and f[0] in ("APC_OVERPOWER", "APC_MISMATCH")
c, f, log, _ = run("Amplifier lost 3 dB gain vs calibration: must STOP (fault)", MeasuredPA(-3.0), 50.0, 10)
ok &= f is not None and f[0] == "APC_MISMATCH"
c, f, log, _ = run("Amplifier 2 dB weaker asked for 180 W: must cap, no runaway", MeasuredPA(-2.0), 180.0, 30)
ok &= f is None and c.phase == "limited" and log[-1][1] <= mwa.APC_MAX_GEN_DBM
c, f, log, _ = run("High VSWR: must not raise drive", MeasuredPA(), 20.0, 8, vswr=1.9)
ok &= f is None and log[-1][2] < 20.0

print("\nALL CHECKS PASSED" if ok else "\nSOME CHECKS FAILED")
sys.exit(0 if ok else 1)
