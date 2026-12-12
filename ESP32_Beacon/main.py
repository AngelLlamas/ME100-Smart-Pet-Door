# collar_beacon.py - ME 100 Smart Pet Door (collar ESP32)
# Saved on COLLAR ESP32 
# Broadcasts b"PET1" over ESP-NOW
# Channel options:


import network
import espnow
import time

WIFI_NAME = "Berkeley-IoT"   
CHANNEL = 1               # want channel 1
MSG = b"PET1"
SEND_EVERY_MS = 100
RESCAN_EVERY_MS = 300000     # re-check the channel every 5 min (auto mode only)

BROADCAST = b"\xff\xff\xff\xff\xff\xff"

sta = network.WLAN(network.STA_IF)
sta.active(True)
try:
    sta.disconnect()          # the collar must not be connected to any network
except Exception:
    pass


def find_channel():
    """Return the channel of the strongest access point named WIFI_NAME, or None."""
    best_ch, best_rssi = None, -999
    try:
        for ssid, bssid, ch, rssi, auth, hidden in sta.scan():
            if ssid.decode() == WIFI_NAME and rssi > best_rssi:
                best_ch, best_rssi = ch, rssi
    except Exception as e:
        print("Scan failed:", e)
    if best_ch is not None:
        print("Found %s on channel %d (RSSI %d)" % (WIFI_NAME, best_ch, best_rssi))
    else:
        print("%s not found" % WIFI_NAME)
    return best_ch


def set_channel(ch):
    sta.config(channel=ch)
    print("Collar beaconing on channel", ch)


# Pick the starting channel
if CHANNEL is not None:
    channel = CHANNEL
else:
    channel = find_channel() or 1
set_channel(channel)

e = espnow.ESPNow()
e.active(True)
e.add_peer(BROADCAST)

last_scan = time.ticks_ms()

while True:
    try:
        e.send(BROADCAST, MSG, False)
    except Exception as err:
        print("Send failed:", err)

    # In auto mode, re-check the channel now and then in case the network changed it
    if CHANNEL is None and time.ticks_diff(time.ticks_ms(), last_scan) > RESCAN_EVERY_MS:
        last_scan = time.ticks_ms()
        new_ch = find_channel()
        if new_ch is not None and new_ch != channel:
            channel = new_ch
            set_channel(channel)

    time.sleep_ms(SEND_EVERY_MS)
