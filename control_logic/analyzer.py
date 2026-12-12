# ============================================================================
# It listens to sensor data over MQTT, decides how far each window should be
# ============================================================================

import sys  # lets us stop the program with sys.exit() if settings are missing
import time  
import json
import re  # regular expressions: used to remove comments from settings.json
import random  
import string  
import threading  # lets the heartbeat run in the background while MQTT keeps working
import warnings  # lets us hide unimportant warning messages
from collections import deque  # a list with a max length: when full, the oldest item drops out by itself
warnings.filterwarnings("ignore", category=DeprecationWarning)  # hide "this feature is old" warnings from libraries (e.g. paho-mqtt)

import requests  # library for HTTP calls (GET / POST / PUT) to the registry
import paho.mqtt.client as mqtt  # MQTT library: connect to the broker, subscribe, publish

# Physically possible range (min, max) for each sensor.
SENSOR_BOUNDS = {"temp": (-20.0, 60.0), "hum": (0.0, 100.0), "light": (0.0, 20000.0)}
# Biggest believable change between two readings in a row from the same sensor.
MAX_JUMP = {"temp": 15.0, "hum": 40.0, "light": 9000.0}


# Helper: sensors send data in SenML format, e.g. {"e": [{"n": "temp", "v": 24.3}]}
# This function returns only the number (24.3), or None if the message is not valid.
def senml_value(payload):
    """Extract the first measurement value from a SenML document (RFC 8428)."""
    records = payload.get("e")  # "e" holds the list of measurements (None if it is missing)
    if isinstance(records, list) and records:  # make sure it really is a list and it is not empty
        return records[0].get("v")  # take the first measurement and return its value "v"
    return None  # not valid SenML -> no value


# The Analyzer service. One object of this class runs the whole decision logic.
class Analyzer:
    # Constructor: runs once when we write Analyzer(). It prepares all the variables.
    def __init__(self, settings_file='settings.json'):
        self.load_settings(settings_file)  # read thresholds and URLs from settings.json
        self.broker = None  # broker IP address - unknown now, we get it from the registry later
        self.port = None  # broker port - also from the registry later
        self.transport = None  # "tcp" or "websockets" - also from the registry later
        self.client = None  # the MQTT client object - created later in start()

        # make 4 random characters (letters or digits), e.g. "k3x9"
        random_suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))
        # unique name of this service, e.g. "analyzer_k3x9", so two analyzers never have the same ID
        self.service_id = f"analyzer_{random_suffix}"

        cfg = self.control  # short name for the control settings dictionary
        self.window_size = int(cfg["window_size"])  # how many recent readings we remember per sensor (5)

        # Recent readings: history[zone][sensor] = deque with the last 5 values.
        self.history = {}
        # Recent computed targets per zone; we average them so one odd decision cannot move the window.
        self.target_hist = {}
        # Last known window position per zone, e.g. {"livingroom": 40}.
        self.commanded = {}
        # Manual control: zone -> time until which the analyzer must NOT touch that window.
        self.override_until = {}
        # Latest forecast per zone from the forecaster: zone -> (value, time it was received).
        self.forecasts = {}

        # Description of this service that we send to the registry (catalog).
        self.service_info = {
            "serviceID": self.service_id,  
            "serviceName": self.service_name, 
            "availableServices": ["MQTT"],  # we only talk through MQTT
            "servicesDetails": [  # more details about how we use MQTT
                {
                    "serviceType": "MQTT",  # the protocol
                    # topics we listen to: all sensors, all window commands, all temperature forecasts ("+" = any zone)
                    "topic": ["home/+/sensor/+", "home/+/actuator/window", "home/+/forecast/temp"]
                }
            ]
        }

    # Reads settings.json. Any value that the file does not give uses the default below.
    def load_settings(self, filepath):
        # Default values for all thresholds.
        defaults = {
            "temp_comfort_min": 22.0, "temp_comfort_max": 26.0,  # comfortable temperature band (C)
            "hum_comfort_min": 30.0, "hum_comfort_max": 65.0,  # comfortable humidity band (%)
            # light in lux: above 1200 = glare; below 250 = dark room; 400 = "dark" limit once the window is already open
            "light_glare": 1200.0, "light_low": 250.0, "light_release": 400.0,
            # outdoor light above 300 lx = bright day; outside must be at least 1C different to be useful
            "daylight_min": 300.0, "outdoor_delta": 1.0,
            "window_size": 5, "min_samples": 3,  # remember 5 readings; need at least 3 before deciding
            "max_step": 20, "deadband": 8, "persistence": 3,  # move max 20% at a time; ignore changes under 8%; average the last 3 targets
            "manual_override_sec": 90, "forecast_max_age_sec": 60,  # pause 90 s after manual control; ignore forecasts older than 60 s
        }
        try:  # try to open the file; if it does not exist we jump to "except"
            with open(filepath, 'r') as f:  # open settings.json for reading (it closes automatically)
                # Plain JSON does not allow comments, so remove every "// ..." note first.
                # Strings (like "http://registry:8080") are matched first and kept, so "//" inside them is safe.
                text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*', lambda m: m.group(1) or "", f.read())
                settings = json.loads(text)  # turn the JSON text into a Python dictionary
                self.registry_url = settings.get("registry_url", "http://registry:8080")  # address of the registry (catalog)
                self.service_name = settings.get("service_name", "Analyzer")  # name shown in the catalog
                self.outdoor_zone = settings.get("outdoor_zone", "outdoor")  # which zone holds the outside sensors
                self.control = {**defaults, **settings.get("control", {})}  # start with the defaults, then overwrite with the values from the file
        except FileNotFoundError:  # settings.json does not exist
            print("Analyzer settings.json not found.")  
            sys.exit(1) 

    # ===================== REGISTRY / CATALOG =====================

    # Start-up step: ask the registry where the MQTT broker is, then add ourselves to the catalog.
    def discover_and_register(self):
        print(f"Contacting registry at {self.registry_url}...")
        while True:  # keep trying until the registry answers
            try:  # network calls can fail, so we catch errors
                resp = requests.get(f"{self.registry_url}/broker", timeout=5)  # ask "where is the broker?" (wait at most 5 s)
                if resp.status_code == 200:  # 200 = OK, we got an answer
                    config = resp.json()  # read the JSON answer into a dictionary
                    self.broker = config["IP"]  # save the broker address
                    self.port = config["port"]  # save the broker port
                    self.transport = config["transport"]  # save the transport type (tcp / websockets)
                    print(f"Broker config received: {self.broker}:{self.port}")
                    break  # we have what we need -> leave the loop
            except Exception:  # registry not reachable yet (e.g. it is still starting)
                time.sleep(3)  # wait 3 seconds and try again

        try:  # now register ourselves in the catalog
            resp = requests.post(f"{self.registry_url}/servicesList", json=self.service_info)  # POST = add our service description
            if resp.status_code == 200:  # registration accepted
                print("Analyzer registered in catalog.")
        except Exception as e:  # registry error -> report it but keep running
            print(f"Registration failed: {e}")

    # Runs in a background thread: tells the registry "I am still alive" every 50 seconds.
    def heartbeat_worker(self):
        while True:  # run forever
            time.sleep(50)  # wait 50 seconds between two heartbeats
            try:  # the network call may fail
                resp = requests.put(f"{self.registry_url}/servicesList", json={"id": self.service_id}, timeout=5)  # PUT = update our "last seen" time
                if resp.status_code == 404:  # 404 = the registry does not know us anymore (our entry expired or was removed)
                    # so we register again with our full description
                    requests.post(f"{self.registry_url}/servicesList", json=self.service_info, timeout=5)
            except Exception:  # registry is down -> ignore it, we try again in 50 s
                pass  # do nothing

    # Called automatically by paho-mqtt when we are connected to the broker (also after a reconnect).
    def on_connect(self, client, userdata, flags, rc):
        if rc == 0:  # rc = result code; 0 means connected successfully
            print("Analyzer connected to MQTT broker.") 
            self.client.subscribe("home/+/sensor/+")  # every sensor of every zone ("+" = any single word)
            self.client.subscribe("home/+/actuator/window")  # every window command (ours, manual ones, retained ones)
            self.client.subscribe("home/+/forecast/temp")  # temperature forecasts from the forecaster service
        else:  # any other code = connection failed
            print(f"MQTT connection failed: {rc}")

    # ===================== DATA PIPELINE (check + store readings) =====================

    # Check a new reading and save it. Returns True if it was saved, False if it was rejected.
    def store_sample(self, zone, sensor, value):
        """Validate and store a reading; drop values that fail a sanity or
        jump check so a single glitch cannot swing the decision."""
        if not isinstance(value, (int, float)):  # the value must be a number
            return False  # not a number -> reject
        low, high = SENSOR_BOUNDS.get(sensor, (float("-inf"), float("inf")))  # allowed range; unknown sensor -> no limit
        if not (low <= value <= high):  # outside the physically possible range?
            return False  # impossible value -> reject

        # get the deque for this zone + sensor; if it does not exist yet, create an empty one (max 5 items)
        window = self.history.setdefault(zone, {}).setdefault(sensor, deque(maxlen=self.window_size))
        if window and abs(value - window[-1]) > MAX_JUMP.get(sensor, float("inf")):  # compare with the last saved value (window[-1])
            return False  # jump is too big -> probably noise -> reject

        window.append(float(value))  # save it; if there are already 5 values, the oldest drops out
        return True  # reading accepted

    # Moving average: the mean of the last (up to 5) readings of one sensor in one zone.
    def average(self, zone, sensor):
        window = self.history.get(zone, {}).get(sensor)  # get the saved readings (None if we have none)
        return sum(window) / len(window) if window else None  # average them, or None if there is no data

    # Is the value going up or down? Compares the newer readings with the older ones.
    def trend(self, zone, sensor):
        """Difference between the recent half and the older half of the window;
        positive means the value is rising."""
        window = self.history.get(zone, {}).get(sensor)  # get the saved readings
        if not window or len(window) < 4:  # we need at least 4 readings to see a trend
            return 0.0  # not enough data -> "no trend"
        half = len(window) // 2  # middle index (with 5 readings: 5 // 2 = 2)
        older = list(window)[:half]  # first part = older readings
        recent = list(window)[half:]  # second part = newer readings
        return sum(recent) / len(recent) - sum(older) / len(older)  # newer average minus older average (> 0 rising, < 0 falling)

    # Give back the forecast for a zone only if it is recent (not older than 60 s).
    def fresh_forecast(self, zone):
        value, received = self.forecasts.get(zone, (None, 0))  # stored (value, time); if none: no value and time 0
        if time.time() - received > self.control["forecast_max_age_sec"]:  # is it older than 60 seconds?
            return None  # too old (or no forecast at all) -> do not use it
        return value  # fresh forecast -> use it

    # ===================== CONTROL LAW (decide the ideal position) =====================

    # Decide the IDEAL window position for one zone, using the averaged sensor data.
    def compute_target(self, zone):
        """Return (target_position 0-100, reasons, temp_trend) or None if there
        is not yet enough data to decide."""
        cfg = self.control  # short name for the settings
        tavg = self.average(zone, "temp")  # average indoor temperature
        havg = self.average(zone, "hum")  # average indoor humidity
        lavg = self.average(zone, "light")  # average indoor light
        oavg = self.average(self.outdoor_zone, "temp")  # average OUTDOOR temperature
        olight = self.average(self.outdoor_zone, "light")  # average OUTDOOR light

        temp_window = self.history.get(zone, {}).get("temp", [])  # the indoor temperature readings we have so far
        # no indoor temperature, fewer than 3 readings, or no outdoor temperature?
        if tavg is None or len(temp_window) < cfg["min_samples"] or oavg is None:
            return None  # not enough data for a safe decision yet

        ttrend = self.trend(zone, "temp")  # is the room getting warmer or colder?
        target = 0.0  # start from "closed"; the rules below may raise it
        reasons = []  # list of readable explanations for the decision

        # --- Step 0: forecast ---
        # If the forecast says the room will soon be too hot or too cold, act NOW instead of waiting.
        forecast = self.fresh_forecast(zone)  # forecast temperature, or None if missing / too old
        tdec = tavg  # "decision temperature": normally the current average
        if forecast is not None:  # we have a fresh forecast
            if forecast > cfg["temp_comfort_max"] and forecast > tavg:  # forecast: it will be too hot (and hotter than now)
                tdec = forecast  # decide using the forecast instead
            elif forecast < cfg["temp_comfort_min"] and forecast < tavg:  # forecast: it will be too cold (and colder than now)
                tdec = forecast  # decide using the forecast instead

        # --- Rule 1: temperature (the most important rule), compared with outdoor ---
        # keep_closed = True means opening would make the room LESS comfortable.
        keep_closed = False  # at the start nothing forces the window closed
        if tdec > cfg["temp_comfort_max"]:  # room too warm (above 26C)?
            over = tdec - cfg["temp_comfort_max"]  # how many degrees too warm
            if oavg < tdec - cfg["outdoor_delta"]:  # outside is at least 1C cooler -> opening will cool the room
                # Each degree too warm adds 12%. The warmer the room, the wider the opening and Each degree that outside is cooler adds 4%. 
                target = 30 + over * 12 + (tdec - oavg) * 4  # target is the ideal window opening in percent
                reasons.append(f"warm inside {tdec:.1f}C, cooler outside {oavg:.1f}C -> open for cooling")  # explain why
            else:  # outside is NOT cooler -> opening would bring warm air in
                keep_closed = True  # force the window to stay closed
                reasons.append(f"warm inside {tdec:.1f}C but outside {oavg:.1f}C not cool enough -> close")  # explain why
        elif tdec < cfg["temp_comfort_min"]:  # room too cold (below 22C)?
            under = cfg["temp_comfort_min"] - tdec  # how many degrees too cold
            if oavg > tdec + cfg["outdoor_delta"]:  # outside is at least 1C warmer -> opening will warm the room
                #Each degree too cold adds 12%. The colder the room, the wider the opening and Each degree that outside is warmer adds 3%.
                target = 25 + under * 12 + (oavg - tdec) * 3  # open more when it is colder inside and warmer outside
                reasons.append(f"cool inside {tdec:.1f}C, warmer outside {oavg:.1f}C -> open to warm")  # explain why
            else:  # outside is NOT warmer -> opening would make the room colder
                keep_closed = True  # force the window to stay closed
                reasons.append(f"cool inside {tdec:.1f}C but outside {oavg:.1f}C not warm enough -> close")  # explain why
        else:  # temperature is inside the comfort band (22-26C)
            reasons.append(f"temperature comfortable {tavg:.1f}C")  # just note it; temperature does not ask to open
        if tdec != tavg:  # we used the forecast instead of the current temperature
            reasons[0] += " (forecast, acting early)"  # add this to the first explanation

        # --- Rule 2: humidity (can ask for fresh air, but never against Rule 1) ---
        if havg is not None:  # only if we have humidity data
            if havg > cfg["hum_comfort_max"] and keep_closed:  # too humid, BUT temperature says stay closed
                reasons.append(f"humidity high {havg:.0f}% but temperature has priority")  # temperature wins, we only note it
            elif havg > cfg["hum_comfort_max"]:  # too humid (above 65%) and nothing forbids opening
                vent = 35 + (havg - cfg["hum_comfort_max"]) * 2  # ventilation opening: the more humid, the more we open
                target = max(target, vent)  # keep the bigger one of the temperature target and the ventilation target
                reasons.append(f"humidity high {havg:.0f}% -> ventilate")  # explain why
            elif havg < cfg["hum_comfort_min"] and tavg <= cfg["temp_comfort_min"]:  # air too dry (below 30%) AND room cool
                target = 0  # stay closed to keep the warmth and moisture inside
                reasons.append(f"air dry {havg:.0f}% and cool -> stay closed")  # explain why

        # --- Rule 3: daylight (open a little to let light into a dark room) ---
        # Hysteresis: if the window is already open, the room counts as "dark" up to 400 lx,
        # otherwise only below 250 lx. This stops the window from opening and closing again and again.
        dark_limit = cfg["light_release"] if self.commanded.get(zone, 0) > 0 else cfg["light_low"]
        if (target == 0 and lavg is not None and olight is not None  # no other rule wants it open, and we have indoor + outdoor light
                and lavg < dark_limit and olight > cfg["daylight_min"]  # the room is dark AND it is bright outside
                and cfg["temp_comfort_min"] <= tdec <= cfg["temp_comfort_max"]):  # AND the temperature is comfortable (opening is safe)
            target = 25  # open a little (25%)
            reasons.append(f"room dark ({lavg:.0f}lx) on a bright day -> let daylight in")  # explain why

        # --- Rule 4: strong sunlight (only LIMITS how far we open, never opens) ---
        if lavg is not None and lavg > cfg["light_glare"] and target > 40:  # very bright (above 1200 lx) and we want more than 40%
            target = 40  # cap at 40% to reduce glare and heat from the sun
            reasons.append(f"strong light {lavg:.0f}lx -> limit opening")  # explain why

        return max(0.0, min(100.0, target)), reasons, ttrend  # keep the target between 0 and 100; return it with the reasons and the trend

    # Turn the ideal target into a SAFE, smooth movement and send it to the window.
    def evaluate(self, zone):
        if zone == self.outdoor_zone:  # the outdoor zone only has sensors, no window
            return  # nothing to control

        result = self.compute_target(zone)  # get the ideal position
        if result is None:  # not enough data yet
            return  # do nothing for now
        target, reasons, ttrend = result  # unpack the 3 returned values
        cfg = self.control  # short name for the settings

        # Persistence: use the average of the last 3 targets, so one strange reading cannot move the window.
        tq = self.target_hist.setdefault(zone, deque(maxlen=int(cfg["persistence"])))  # get (or create) this zone's last 3 targets
        tq.append(target)  # add the new target (the oldest drops out if there are already 3)
        smoothed = sum(tq) / len(tq)  # average of the last targets

        if time.time() < self.override_until.get(zone, 0):  # is the user's manual-control time still running?
            return  # yes -> respect the user, do not move the window

        current = self.commanded.get(zone, 0)  # where the window is now (0 = closed if we do not know)
        step = max(-cfg["max_step"], min(cfg["max_step"], smoothed - current))  # how much to move, limited to -20 .. +20
        new_pos = int(round(max(0, min(100, current + step))))  # new position, kept between 0 and 100, as a whole number

        # Only send a command if the change is big enough, or if it reaches fully open / fully closed.
        moved_enough = abs(new_pos - current) >= cfg["deadband"]  # is the change at least 8%?
        hit_limit = new_pos in (0, 100) and new_pos != current  # are we reaching 0% or 100%? (always allowed, even if small)
        if not (moved_enough or hit_limit):  # change too small and not reaching a limit
            return  # skip it - avoids moving the motor for tiny changes

        if ttrend > 0.4:  # newer readings are more than 0.4C warmer than older ones
            reasons.append("temperature rising")  # add this to the explanation
        elif ttrend < -0.4:  # newer readings are more than 0.4C colder than older ones
            reasons.append("temperature falling")  # add this to the explanation

        self.commanded[zone] = new_pos  # remember the position we are sending
        reason = "; ".join(reasons)  # join all reasons into one text, separated by "; "
        payload = json.dumps({"position": new_pos, "reason": reason, "source": "auto"})  # build the JSON message ("auto" = decided by the analyzer)
        # retain=True: the broker keeps this last message, so anyone who connects later gets the current position right away
        self.client.publish(f"home/{zone}/actuator/window", payload, retain=True)
        print(f"[{zone}] window -> {new_pos}% ({reason})")  # log what we did

    # ===================== MQTT MESSAGE HANDLING =====================

    # Called automatically for EVERY MQTT message we receive. Finds out what kind it is and handles it.
    def on_message(self, client, userdata, msg):
        try:  # catch errors so one bad message cannot crash the analyzer
            payload = json.loads(msg.payload.decode())  # bytes -> text -> Python object
            if not isinstance(payload, dict):  # we expect a JSON object { ... }
                return  # anything else is foreign traffic on the shared broker -> ignore
            parts = msg.topic.split('/')  # "home/livingroom/sensor/temp" -> ["home", "livingroom", "sensor", "temp"]
            zone = parts[1]  # the room name, e.g. "livingroom"
            kind = parts[2]  # the message type: "sensor", "actuator" or "forecast"

            if kind == "forecast":  # message from the forecaster
                value = senml_value(payload)  # get the forecast temperature
                if isinstance(value, (int, float)):  # only if it is a real number
                    self.forecasts[zone] = (float(value), time.time())  # save the value + the time we received it
                return  # done with this message

            if kind == "actuator":  # a window command (ours, from the user / bot, or a retained one)
                # Every command tells us where the window is now (even the retained one right after a restart).
                # Only a LIVE manual command pauses automatic control for this zone.
                position = payload.get("position")  # the position inside the command
                if isinstance(position, (int, float)):  # only if it is a number
                    self.commanded[zone] = int(position)  # update where we think the window is
                if payload.get("source") == "manual" and not msg.retain:  # the user moved it by hand just now (not an old stored message)
                    self.override_until[zone] = time.time() + self.control["manual_override_sec"]  # pause automatic control for 90 s
                return  # done with this message

            sensor = parts[3]  # otherwise it is a sensor message: "temp", "hum" or "light"
            if not self.store_sample(zone, sensor, senml_value(payload)):  # get the value, check it, save it
                return  # rejected (bad value) -> stop here

            # Decide only when a temperature reading arrives: one decision per sensor cycle instead of three.
            if sensor == "temp":  # temperature is the main signal
                self.evaluate(zone)  # run the decision for this zone

        except json.JSONDecodeError:  # the message was not valid JSON
            pass  # ignore it
        except Exception as e:  # any other unexpected error
            print(f"Error processing message: {e}")  # print it but keep running

    # Main entry point: start everything and run forever.
    def start(self):
        self.discover_and_register()  # find the broker and register in the catalog
        threading.Thread(target=self.heartbeat_worker, daemon=True).start()  # start the heartbeat in the background (daemon = it stops when the program stops)

        self.client = mqtt.Client(client_id=f"MQTT_{self.service_id}", transport=self.transport)  # create the MQTT client with a unique ID
        self.client.on_connect = self.on_connect  # tell paho which function to call when we are connected
        self.client.on_message = self.on_message  # tell paho which function to call for every message

        print("Connecting to broker...")  # log message
        self.client.connect(self.broker, self.port, 60)  # connect to the broker; 60 = keepalive (send a ping if quiet for 60 s)

        try:  # run until someone stops us
            self.client.loop_forever()  # wait for messages and call our functions; reconnects automatically if the connection drops
        except KeyboardInterrupt:  # the user pressed Ctrl+C
            print("Analyzer stopped.")  # log message
            self.client.disconnect()  # close the MQTT connection cleanly


if __name__ == "__main__":  # run this only when the file is started directly (not when imported by another file)
    Analyzer().start()  # create the analyzer and start it
