# main.py - ME 100 Smart Pet Door (door ESP32-S3 Feather TFT)
# Nolan Wong & Angel Sanchez Llamas, Lab 201
#
# What this does:
#   - Opens the door when the collar is close (smoothed RSSI above -45 dBm) AND
#     either ultrasonic sensor sees something that is not the floor baseline (+/- margin).
#   - The IR beams decide direction: indoor beam then outdoor beam = OUT,
#     outdoor beam then indoor beam = IN.
#   - Door closes 3 s after the last beam activity, or 8 s after opening if no beam broke.
#   - Never closes on the pet: if a beam breaks while closing, the door reopens.
#   - LEDs: green = collar detected + door open, yellow = collar detected, red = no collar.
#   - Blynk: V0-V7 + events, as set up in the template.

import network
import espnow
import time
from machine import Pin, time_pulse_us
import BlynkLib

BOOT_MS = time.ticks_ms()     

# ============================================================
# SETTINGS
# ============================================================
WIFI_SSID = "Berkeley-IoT"
WIFI_PASS = "YOUR_BERKELEY_IOT_PASSWORD"
BLYNK_AUTH = "0FKpURTQmhhNky2DU6T1o4Aac2QUH6wT"
UTC_OFFSET_H = 8            # Pacific Standard Time (change to 7 during daylight saving)

# Collar (ESP-NOW)
COLLAR_MSG = b"PET1"
RSSI_OPEN = -55            # dBm. Smoothed RSSI must be ABOVE this to count as "at door"
COLLAR_TIMEOUT_MS = 1000    # collar counts as detected if heard within this time
OUT_OF_RANGE_MS = 10000     # app shows "Out of range" after this long with no beacon
OUT_ALERT_MS = 120000       # push alert if the pet is outside and silent this long

# Ultrasonic sensors
US_MARGIN_CM = 5            # reading must differ from the floor baseline by more than this
US_HITS_NEEDED = 3          # consecutive readings needed to count as "pet detected"
US_PERIOD_MS = 70           # time between readings (sensors take turns, >= 60 ms apart)
US_TIMEOUT_US = 10000
BASELINE_SAMPLES = 20
BASELINE_DELAY_S = 15       # wait this long after power-up before measuring baselines

# Stepper (DRV8825)
OPEN_STEPS = 12250          # full travel, closed -> open
OPEN_DIR = 0                # flip to 0 if the door moves the wrong way when opening
STEP_DELAY_US = 200         # top speed (same as your test code)
START_DELAY_US = 1000       # slow start/stop speed for the ramp
RAMP_STEPS = 400            # steps used to speed up and slow down
CHUNK_STEPS = 250           # steps per chunk before checking Blynk/sensors again
HOLD_WHEN_OPEN = True       # keep motor energized while open so the panel can't drift

# Door timing
CLOSE_AFTER_PASS_MS = 5000  # close this long after the last beam activity
CLOSE_NO_PASS_MS = 8000     # close this long after opening if no beam ever broke
REARM_COOLDOWN_MS = 3000    # after closing, ignore ultrasonic triggers for this long
PASS_TIMEOUT_MS = 5000      # max time between the two beams for one pass
BEAM_DEBOUNCE_MS = 50

# App / alerts
UNKNOWN_COOLDOWN_MS = 60000
CURFEW_COOLDOWN_MS = 30000
STATUS_RESEND_MS = 30000
LOG_LENGTH = 6




# PINS (from the perfboard pin map)
us_out_trig = Pin(18, Pin.OUT, value=0)     # A0  RCWL #1 outside TRIG
us_out_echo = Pin(17, Pin.IN)               # A1  RCWL #1 outside ECHO
us_in_trig = Pin(11, Pin.OUT, value=0)      # D11 RCWL #2 inside TRIG
us_in_echo = Pin(10, Pin.IN)                # D10 RCWL #2 inside ECHO

beam_out = Pin(16, Pin.IN, Pin.PULL_UP)     # A2  outdoor beam receiver (LOW = broken)
beam_in = Pin(15, Pin.IN, Pin.PULL_UP)      # A3  indoor beam receiver  (LOW = broken)

step_pin = Pin(5, Pin.OUT, value=0)         # D5  DRV8825 STEP
dir_pin = Pin(6, Pin.OUT, value=0)          # D6  DRV8825 DIR
en_pin = Pin(9, Pin.OUT, value=1)           # D9  DRV8825 EN (active LOW, start disabled)

led_green = Pin(12, Pin.OUT, value=0)       # D12
led_yellow = Pin(14, Pin.OUT, value=0)      # A4
led_red = Pin(13, Pin.OUT, value=1)         # D13 (onboard red LED mirrors this)







# TIME HELPERS
def local_time(t=None):
    if t is None:
        t = time.time()
    return time.localtime(t - UTC_OFFSET_H * 3600)


def clock_str(t=None):
    tm = local_time(t)
    h = tm[3] % 12 or 12
    return "%d:%02d %s" % (h, tm[4], "AM" if tm[3] < 12 else "PM")


def dur_str(seconds):
    s = int(max(0, seconds))
    h = s // 3600
    m = (s % 3600) // 60
    return "%d h %d m" % (h, m) if h else "%d m" % m


def day_key():
    tm = local_time()
    return (tm[0], tm[1], tm[2])







# ULTRASONIC SENSORS
class Ultrasonic:
    def __init__(self, name, trig, echo):
        self.name = name
        self.trig = trig
        self.echo = echo
        self.baseline = None
        self.hits = 0
        self.calm = 0
        self.armed = True

    def read_cm(self):
        self.trig.value(0)
        time.sleep_us(2)
        self.trig.value(1)
        time.sleep_us(10)
        self.trig.value(0)
        t = time_pulse_us(self.echo, 1, US_TIMEOUT_US)
        if t < 0:
            return None
        d = t / 58
        if d < 2 or d > 450:
            return None
        return d

    def calibrate(self):
        vals = []
        tries = 0
        while len(vals) < BASELINE_SAMPLES and tries < BASELINE_SAMPLES * 3:
            d = self.read_cm()
            tries += 1
            if d is not None:
                vals.append(d)
                print("  %s calibration %d: %.1f cm" % (self.name, len(vals), d))
            time.sleep_ms(US_PERIOD_MS)
        if vals:
            self.baseline = sum(vals) / len(vals)
            print("%s baseline = %.1f cm" % (self.name, self.baseline))
        else:
            print("%s: NO valid readings, sensor disabled - check wiring" % self.name)

    def update(self):
        """Take one reading. Returns True while a pet is detected and the sensor is armed."""
        if self.baseline is None:
            return False
        d = self.read_cm()
        if d is None:
            return False
        if abs(d - self.baseline) > US_MARGIN_CM:
            self.hits += 1
            self.calm = 0
        else:
            self.hits = 0
            self.calm += 1
            if self.calm >= 3:
                self.armed = True       # back to the floor -> ready to trigger again
        return self.armed and self.hits >= US_HITS_NEEDED

    def disarm(self):
        self.armed = False
        self.hits = 0
        self.calm = 0


us_outside = Ultrasonic("Outside US", us_out_trig, us_out_echo)
us_inside = Ultrasonic("Inside US", us_in_trig, us_in_echo)




# IR BEAMS (interrupts only record the time; logic runs in the main loop)
IN_BEAM, OUT_BEAM = 0, 1
beam_count = [0, 0]
beam_tick = [0, 0]
beam_seen = [0, 0]


def _beam_in_irq(pin):
    t = time.ticks_ms()
    if time.ticks_diff(t, beam_tick[IN_BEAM]) > BEAM_DEBOUNCE_MS:
        beam_tick[IN_BEAM] = t
        beam_count[IN_BEAM] += 1


def _beam_out_irq(pin):
    t = time.ticks_ms()
    if time.ticks_diff(t, beam_tick[OUT_BEAM]) > BEAM_DEBOUNCE_MS:
        beam_tick[OUT_BEAM] = t
        beam_count[OUT_BEAM] += 1


beam_in.irq(trigger=Pin.IRQ_FALLING, handler=_beam_in_irq)
beam_out.irq(trigger=Pin.IRQ_FALLING, handler=_beam_out_irq)


def beam_broken_now():
    return beam_in.value() == 0 or beam_out.value() == 0


pass_first = None
pass_first_t = 0


def process_beams():
    """Handle new beam breaks. Returns True if any beam broke since the last call."""
    global pass_first, pass_first_t
    new = []
    for i in (IN_BEAM, OUT_BEAM):
        if beam_count[i] != beam_seen[i]:
            beam_seen[i] = beam_count[i]
            new.append((beam_tick[i], i))
    if not new:
        return False
    new.sort()
    for t, i in new:
        if pass_first is not None and time.ticks_diff(t, pass_first_t) > PASS_TIMEOUT_MS:
            pass_first = None
        if pass_first is None:
            pass_first, pass_first_t = i, t
        elif i != pass_first:
            pet_passed("OUT" if pass_first == IN_BEAM else "IN")
            pass_first = None
        else:
            pass_first_t = t
    return True







# COLLAR (ESP-NOW)
esp = None
rssi_avg = None
last_heard = None


def poll_espnow(now):
    global rssi_avg, last_heard
    if esp is None:
        return
    while True:
        try:
            mac, msg = esp.irecv(0)
        except Exception:
            break
        if mac is None:
            break
        if msg != COLLAR_MSG:
            continue
        try:
            rssi = esp.peers_table[mac][0]
        except Exception:
            continue
        rssi_avg = rssi if rssi_avg is None else 0.7 * rssi_avg + 0.3 * rssi
        last_heard = now


def collar_heard(now, window_ms=COLLAR_TIMEOUT_MS):
    return last_heard is not None and time.ticks_diff(now, last_heard) < window_ms


def collar_at_door(now):
    return collar_heard(now) and rssi_avg is not None and rssi_avg > RSSI_OPEN


def proximity_text(now):
    if last_heard is None:
        return "No signal"
    if time.ticks_diff(now, last_heard) > OUT_OF_RANGE_MS:
        return "Out of range"
    if collar_at_door(now):
        return "At door"
    return "Nearby"








# BLYNK
blynk = None
HAS_LOG_EVENT = False
last_sent = {}
pending_events = []
locked = False
curfew = False
app_open_request = False


def bw(pin, val, force=False):
    """Write to a virtual pin only when the value changed (or force=True)."""
    if blynk is None:
        return
    if not force and last_sent.get(pin) == val:
        return
    try:
        blynk.virtual_write(pin, val)
        last_sent[pin] = val
    except Exception as e:
        print("Blynk write V%d failed: %s" % (pin, e))


def send_event(code, desc=""):
    print("EVENT:", code, desc)
    if blynk is not None and HAS_LOG_EVENT:
        try:
            blynk.log_event(code, desc)
            return
        except Exception as e:
            print("log_event failed:", e)
    pending_events.append((code, desc))
    del pending_events[:-5]


def _url(s):
    out = ""
    for ch in s:
        if ch.isalpha() or ch.isdigit() or ch in "-_.":
            out += ch
        else:
            out += "%%%02X" % ord(ch)
    return out


def flush_events_https():
    """Fallback if BlynkLib has no log_event. Blocks ~1 s, so only call when the door is idle."""
    if not pending_events or not wlan.isconnected():
        return
    import urequests
    code, desc = pending_events.pop(0)
    url = ("https://blynk.cloud/external/api/logEvent?token=" + BLYNK_AUTH +
           "&code=" + code + "&description=" + _url(desc))
    try:
        r = urequests.get(url)
        r.close()
    except Exception as e:
        print("HTTPS event failed:", e)


def setup_blynk():
    global blynk, HAS_LOG_EVENT
    try:
        blynk = BlynkLib.Blynk(BLYNK_AUTH)
    except Exception as e:
        print("Blynk setup failed:", e)
        blynk = None
        return
    HAS_LOG_EVENT = hasattr(blynk, "log_event")
    print("BlynkLib log_event available:", HAS_LOG_EVENT)

    @blynk.on("connected")
    def _connected(ping):
        print("Blynk connected, ping %s ms" % ping)
        last_sent.clear()
        blynk.sync_virtual(4, 5)        # get Lock and Curfew back from the server
        push_all()

    @blynk.on("disconnected")
    def _disconnected():
        print("Blynk disconnected")

    @blynk.on("V4")
    def _lock(value):
        global locked
        locked = value[0] == "1"
        print("Lock:", locked)

    @blynk.on("V5")
    def _curfew(value):
        global curfew
        curfew = value[0] == "1"
        print("Curfew:", curfew)

    @blynk.on("V6")
    def _open(value):
        global app_open_request
        if value[0] == "1":
            app_open_request = True     # handled in the main loop, not here





# PET STATUS, STATS, LOG  (V0, V2, V7)
pet_inside = None
status_since = None
out_start = None
trips_today = 0
outside_secs_today = 0
longest_secs = 0
range_alerted = False
today = None
activity = []


def check_new_day():
    global today, trips_today, outside_secs_today, longest_secs
    k = day_key()
    if today is None:
        today = k
    elif k != today:
        today = k
        trips_today = 0
        outside_secs_today = 0
        longest_secs = 0


def status_text():
    if pet_inside is None:
        return "Unknown - waiting for first pass"
    where = "Inside" if pet_inside else "Outside"
    return "%s since %s (%s)" % (where, clock_str(status_since),
                                 dur_str(time.time() - status_since))


def activity_text():
    total = outside_secs_today
    longest = longest_secs
    if out_start is not None:
        current = time.time() - out_start
        total += current
        longest = max(longest, current)
    return "%d|%s|%s" % (trips_today, dur_str(total), dur_str(longest))


def push_status(force=False):
    check_new_day()
    bw(0, status_text(), force)
    bw(2, activity_text(), force)


def add_log(kind):
    activity.insert(0, kind + "|" + clock_str())
    del activity[LOG_LENGTH:]
    bw(7, ";".join(activity))


def pet_passed(direction):
    global pet_inside, status_since, out_start, trips_today
    global outside_secs_today, longest_secs, range_alerted
    check_new_day()
    t = time.time()
    if direction == "OUT":
        pet_inside = False
        status_since = t
        out_start = t
        trips_today += 1
        range_alerted = False
        add_log("OUT")
        send_event("pet_out", "Went out at " + clock_str())
    else:
        if out_start is not None:
            d = t - out_start
            outside_secs_today += d
            longest_secs = max(longest_secs, d)
            out_start = None
        pet_inside = True
        status_since = t
        add_log("IN")
        send_event("pet_in", "Came in at " + clock_str())
    print("PET WENT", direction)
    push_status(force=True)


def push_all():
    push_status(force=True)
    bw(1, proximity_text(time.ticks_ms()), True)
    bw(3, 0 if state == CLOSED else 1, True)
    bw(6, 0, True)
    bw(7, ";".join(activity), True)







# DOOR STATE MACHINE + STEPPER
CLOSED, OPENING, OPEN, CLOSING = 0, 1, 2, 3
STATE_NAMES = ("CLOSED", "OPENING", "OPEN", "CLOSING")
state = CLOSED
pos = 0                 # 0 = closed, OPEN_STEPS = fully open
move_done = 0
opened_at = 0
closed_at = 0
pass_seen = False
last_activity = 0


def set_state(s):
    global state
    state = s
    print("Door:", STATE_NAMES[s], "(pos %d)" % pos)


def start_move(new_state):
    global move_done
    set_state(new_state)
    move_done = 0
    dir_pin.value(OPEN_DIR if new_state == OPENING else 1 - OPEN_DIR)
    en_pin.value(0)                     # enable driver
    time.sleep_us(5)


def motor_chunk():
    """Move up to CHUNK_STEPS. Returns 'done', 'blocked' (beam broke while closing) or 'moving'."""
    global pos, move_done
    target = OPEN_STEPS if state == OPENING else 0
    step = 1 if state == OPENING else -1
    n = 0
    while pos != target and n < CHUNK_STEPS:
        if state == CLOSING and beam_broken_now():
            return "blocked"
        remaining = abs(target - pos)
        k = min(move_done, remaining, RAMP_STEPS)
        d = START_DELAY_US - (START_DELAY_US - STEP_DELAY_US) * k // RAMP_STEPS
        step_pin.value(1)
        time.sleep_us(d)
        step_pin.value(0)
        time.sleep_us(d)
        pos += step
        move_done += 1
        n += 1
    return "done" if pos == target else "moving"


def try_open(source, now):
    """source: 'pet' or 'app'. Returns True if the door will open."""
    global pass_seen, opened_at
    if locked:
        print("Open request (%s) ignored: door is locked" % source)
        return False
    if state == CLOSED:
        pass_seen = False
        start_move(OPENING)
        bw(3, 1)
        return True
    if state == CLOSING:
        start_move(OPENING)
        return True
    if state == OPEN:
        opened_at = now                 # already open: restart the 8 s timer
        return True
    return True                         # already opening


def door_service(now):
    global opened_at, closed_at, pass_seen, last_activity
    if state == OPENING:
        if motor_chunk() == "done":
            set_state(OPEN)
            opened_at = now
            if not HOLD_WHEN_OPEN:
                en_pin.value(1)

    elif state == OPEN:
        if beam_broken_now():
            pass_seen = True
            last_activity = now
            return
        if pass_seen:
            if time.ticks_diff(now, last_activity) >= CLOSE_AFTER_PASS_MS:
                start_move(CLOSING)
        elif time.ticks_diff(now, opened_at) >= CLOSE_NO_PASS_MS:
            start_move(CLOSING)

    elif state == CLOSING:
        result = "blocked" if beam_broken_now() else motor_chunk()
        if result == "blocked":
            print("Beam broken while closing -> reopening")
            pass_seen = True
            last_activity = now
            start_move(OPENING)
        elif result == "done":
            set_state(CLOSED)
            en_pin.value(1)             # disable driver when closed
            closed_at = now
            us_outside.disarm()         # wait for both sensors to see the floor again
            us_inside.disarm()
            bw(3, 0)






# TRIGGER LOGIC (ultrasonic + collar)
last_unknown = None
last_curfew = None


def cooldown_ok(last, now, ms):
    return last is None or time.ticks_diff(now, last) > ms


def check_trigger(sensor, side, now):
    global last_unknown, last_curfew
    if not sensor.update():
        return
    if collar_at_door(now):
        if locked:
            sensor.disarm()
        elif curfew and side == "inside":
            sensor.disarm()
            if cooldown_ok(last_curfew, now, CURFEW_COOLDOWN_MS):
                last_curfew = now
                add_log("CURFEW")
                send_event("curfew_blocked", "Tried to go out at " + clock_str())
        else:
            print("Pet at door (%s sensor, RSSI %.0f) -> opening" % (side, rssi_avg))
            try_open("pet", now)
            sensor.disarm()
    elif not collar_heard(now, 3000):
        # something is there but the collar is nowhere near
        sensor.disarm()
        if cooldown_ok(last_unknown, now, UNKNOWN_COOLDOWN_MS):
            last_unknown = now
            add_log("UNKNOWN")
            send_event("unknown_animal", "Detected %s at %s" % (side, clock_str()))
    # else: collar heard but not close enough yet -> keep waiting








# LEDS
def update_leds(now):
    heard = collar_heard(now)
    green = heard and state != CLOSED
    yellow = heard and not green
    led_green.value(1 if green else 0)
    led_yellow.value(1 if yellow else 0)
    led_red.value(0 if heard else 1)






# STARTUP
print("\n=== Smart pet door starting ===")
print("Assuming the door panel is CLOSED.")

wlan = network.WLAN(network.STA_IF)
wlan.active(True)
try:
    wlan.config(pm=wlan.PM_NONE)        # keep the radio awake so ESP-NOW packets aren't missed
except Exception:
    pass

print("Connecting to Wi-Fi", WIFI_SSID, end="")
wlan.connect(WIFI_SSID, WIFI_PASS)
t0 = time.ticks_ms()
while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < 15000:
    print(".", end="")
    time.sleep_ms(500)
print()

if wlan.isconnected():
    print("Wi-Fi OK:", wlan.ifconfig()[0])
    try:
        print("Wi-Fi channel:", wlan.config("channel"), "<- the collar must use this channel")
    except Exception:
        pass
    try:
        import ntptime
        ntptime.settime()
        print("Clock set:", clock_str())
    except Exception as e:
        print("NTP failed (times will be wrong):", e)
    setup_blynk()
else:
    print("Wi-Fi FAILED - running offline (door still works, no app)")

esp = espnow.ESPNow()
esp.active(True)
print("ESP-NOW listening for", COLLAR_MSG)

# Wait until BASELINE_DELAY_S after power-up (Wi-Fi time counts toward it),
# so there is time to stand the door up and step out of the sensors' view.
wait_ms = BASELINE_DELAY_S * 1000 - time.ticks_diff(time.ticks_ms(), BOOT_MS)
if wait_ms > 0:
    print("Baselines start in %d s - clear the doorway..." % ((wait_ms + 999) // 1000))
    end = time.ticks_add(time.ticks_ms(), wait_ms)
    last_left = None
    while time.ticks_diff(end, time.ticks_ms()) > 0:
        left = (time.ticks_diff(end, time.ticks_ms()) + 999) // 1000
        if left != last_left:
            print("  %d..." % left)
            last_left = left
        led_yellow.value((time.ticks_ms() // 250) % 2)   # blink yellow while waiting
        time.sleep_ms(50)
    led_yellow.value(0)

print("Measuring floor baselines - keep the doorway clear...")
us_outside.calibrate()
us_inside.calibrate()

check_new_day()
print("=== Ready ===\n")





# MAIN LOOP
last_us = time.ticks_ms()
us_turn = 0
last_status_push = time.ticks_ms()
last_flush = time.ticks_ms()
closed_at = time.ticks_ms()

while True:
    now = time.ticks_ms()

    # 1. Blynk
    if blynk is not None:
        try:
            blynk.run()
        except Exception as e:
            print("Blynk error:", e)
            time.sleep_ms(200)

    # 2. Collar
    poll_espnow(now)

    # 3. Beams (direction + activity for the close timer)
    if process_beams() and state != CLOSED:
        pass_seen = True
        last_activity = now

    # 4. App "Open door" button (V6)
    if app_open_request:
        app_open_request = False
        if try_open("app", now):
            add_log("OPENED")

    # 5. Ultrasonic sensors (only while closed, one sensor per turn)
    if (state == CLOSED and time.ticks_diff(now, closed_at) > REARM_COOLDOWN_MS
            and time.ticks_diff(now, last_us) >= US_PERIOD_MS):
        last_us = now
        if us_turn == 0:
            check_trigger(us_outside, "outside", now)
        else:
            check_trigger(us_inside, "inside", now)
        us_turn = 1 - us_turn

    # 6. Door / motor
    door_service(now)

    # 7. LEDs
    update_leds(now)

    # 8. Collar proximity (V1) + out-of-range alert
    bw(1, proximity_text(now))
    if (pet_inside is False and not range_alerted and last_heard is not None
            and time.ticks_diff(now, last_heard) > OUT_ALERT_MS):
        range_alerted = True
        add_log("RANGE")
        send_event("out_of_range", "No collar signal since " + clock_str(time.time() - OUT_ALERT_MS // 1000))

    # 9. Resend status + stats every 30 s (keeps the timers counting in the app)
    if time.ticks_diff(now, last_status_push) >= STATUS_RESEND_MS:
        last_status_push = now
        push_status(force=True)

    # 10. HTTPS event fallback (only when idle, one per 2 s)
    if (pending_events and not HAS_LOG_EVENT and state == CLOSED
            and time.ticks_diff(now, last_flush) > 2000):
        last_flush = now
        flush_events_https()

    time.sleep_ms(2)
