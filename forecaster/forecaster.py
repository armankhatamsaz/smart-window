import sys  # to stop the program (sys.exit)
import time  
import json
import re  # regular expressions: used to remove comments from settings.json
import random  
import string  
import calendar  # to turn a UTC date into seconds (timegm)
import threading  # to run several loops at the same time
import warnings  # to hide some library warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)  # hide "deprecated" warnings so the log stays clean

import cherrypy  # small web server for the REST API
import requests  # to call other services over HTTP
import numpy as np  # arrays of numbers for the model
import paho.mqtt.client as mqtt  # MQTT client to receive sensor data and publish forecasts
from sklearn.linear_model import LinearRegression  # the forecasting model (a straight-line fit)
from sklearn.metrics import mean_absolute_error  # to measure how wrong the model is (average error)

FEATURES = ["outdoor_gap", "window_exchange", "sunlight"]  # names of the 3 model inputs


# Allow web pages from other addresses (e.g. the dashboard) to call this API.
def cors():
    cherrypy.response.headers["Access-Control-Allow-Origin"] = "*"  # any website may call us
    cherrypy.response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"  # only these HTTP methods
    cherrypy.response.headers["Access-Control-Allow-Headers"] = "Content-Type"  # allowed request header

cherrypy.tools.cors = cherrypy.Tool('before_handler', cors)  # run cors() before every request


# Take the number out of a SenML message.
def senml_value(payload):
    """Extract the first measurement value from a SenML document (RFC 8428)."""
    records = payload.get("e")  # "e" is the list of measurements
    if isinstance(records, list) and records:  # is it a list and not empty?
        return records[0].get("v")  # return the value of the first measurement
    return None  # wrong format -> no value


# Turn a ThingSpeak time text into seconds since 1970.
def to_epoch(stamp):
    # ThingSpeak timestamps are UTC, e.g. "2026-07-16T13:22:54Z". timegm keeps
    # them in UTC whatever the container's TZ is.
    return calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))  # parse the text, then convert to seconds


# Build the 3 model inputs from the room and outdoor readings.
def make_features(temp, out_temp, window, light):
    """The three inputs of the model: Newton's law of cooling through the walls,
    extra exchange through the open window, and solar gain. Each one has a
    physical meaning, so a linear model is enough and its coefficients can be
    read directly."""
    gap = out_temp - temp  # outdoor minus indoor temperature (> 0: warmer outside)
    return [
        gap,                     # how much warmer or colder it is outside
        window / 100.0 * gap,    # extra exchange through the open window (0 when closed)
        light / 1000.0,          # sunlight warming the room, in kilolux
    ]


# ===================== REST API =====================

class ForecasterAPI(object):
    """REST interface: the latest forecasts, and how good each model is."""
    exposed = True  # let CherryPy publish this class on the web

    def __init__(self, forecaster):
        self.forecaster = forecaster  # keep a link to the main forecaster to read its data

    @cherrypy.tools.json_out()  # send the answer as JSON
    def OPTIONS(self, *uri, **params):
        return {"status": "OK"}  # browser "pre-check" request: just say OK

    @cherrypy.tools.json_out()  # send the answer as JSON
    def GET(self, *uri, **params):
        fc = self.forecaster  # short name
        if len(uri) > 0 and uri[0] == "model":  # request is GET /model
            return {zone: {k: v for k, v in info.items() if k != "model"}  # model info per zone, without the model object (it is not JSON)
                    for zone, info in fc.models.items()}
        if len(uri) > 0 and uri[0] == "forecast":  # request is GET /forecast
            return fc.forecasts  # the latest forecast of each zone
        return {"message": "Temperature forecaster. Use GET /model or GET /forecast."}


# ===================== FORECASTER SERVICE =====================

class Forecaster:
    def __init__(self, settings_file='settings.json'):
        self.load_settings(settings_file)  # read settings.json
        self.broker = None  # MQTT broker address (asked from the catalog later)
        self.port = None  # MQTT broker port (asked later)
        self.transport = None  # "tcp" or "websockets" (asked later)
        self.client = None  # MQTT client (created in start())

        random_suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))  # 4 random letters/digits
        self.service_id = f"forecaster_{random_suffix}"  # unique name for this service, e.g. forecaster_a7k2

        self.models = {}        # zone -> trained model and its scores
        self.forecasts = {}     # zone -> latest published forecast
        self.latest = {}        # zone -> {reading: value}, live from MQTT
        self.step_seconds = 20.0  # time between two stored readings (updated from the real data)

        self.service_info = {  # how we describe ourselves to the catalog
            "serviceID": self.service_id,  # our unique ID
            "serviceName": self.service_name,  # readable name
            "availableServices": ["MQTT", "REST"],  # we use MQTT and offer REST
            "servicesDetails": [
                {
                    "serviceType": "MQTT",
                    "topic": ["home/+/sensor/+", "home/+/actuator/window", "home/+/forecast/temp"]  # topics we read and write
                },
                {
                    "serviceType": "REST",
                    "serviceIP": self.service_ip,  # where our REST API lives
                    "endpoints": ["/model", "/forecast"]  # paths we offer
                }
            ]
        }

    # Read settings.json; any model setting that is missing gets a default value.
    def load_settings(self, filepath):
        defaults = {
            "history_results": 2000, "history_hours": 6, "min_samples": 60,  # how much history to fetch / keep / need
            "horizon_steps": 3, "max_step_seconds": 60,  # predict 3 steps ahead; bigger gaps mean the data has a hole
            "test_fraction": 0.2, "min_improvement": 0.1,  # test on the newest 20%; must beat naive by 10%
            "retrain_minutes": 10, "publish_seconds": 10,  # retrain every 10 min; publish every 10 s
        }
        try:
            with open(filepath, 'r') as f:  # open the settings file
                # Plain JSON does not allow comments, so remove every "// ..." note first.
                # Strings (like "http://registry:8080") are matched first and kept, so "//" inside them is safe.
                text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*', lambda m: m.group(1) or "", f.read())
                settings = json.loads(text)  # turn the JSON text into a Python dictionary
                self.registry_url = settings.get("registry_url", "http://registry:8080")  # catalog address
                self.service_name = settings.get("service_name", "Temperature Forecaster")  # our name
                self.service_ip = settings.get("service_ip", "forecaster:8082")  # our host:port
                self.outdoor_zone = settings.get("outdoor_zone", "outdoor")  # name of the outdoor zone
                self.cfg = {**defaults, **settings.get("model", {})}  # defaults, overwritten by the file's "model" values
        except FileNotFoundError:  # no settings file
            print("Forecaster settings.json not found.")
            sys.exit(1)  # cannot work without it -> stop

    # Ask the catalog for the broker address, then register ourselves.
    def discover_and_register(self):
        print(f"Contacting registry at {self.registry_url}...")
        while True:  # keep trying until the catalog answers
            try:
                resp = requests.get(f"{self.registry_url}/broker", timeout=5)  # ask for the broker info
                if resp.status_code == 200:  # got an answer
                    config = resp.json()  # read it
                    self.broker = config["IP"]  # broker address
                    self.port = config["port"]  # broker port
                    self.transport = config["transport"]  # tcp or websockets
                    print(f"Broker config received: {self.broker}:{self.port}")
                    break  # done, leave the loop
            except Exception:  # catalog not reachable yet
                time.sleep(3)  # wait 3 s and try again

        try:
            resp = requests.post(f"{self.registry_url}/servicesList", json=self.service_info)  # add us to the catalog
            if resp.status_code == 200:  # accepted
                print("Forecaster registered in catalog.")
        except Exception as e:  # could not register
            print(f"Registration failed: {e}")

    # Every 50 s tell the catalog "I am still alive".
    def heartbeat_worker(self):
        while True:  # forever
            time.sleep(50)  # wait 50 s
            try:
                resp = requests.put(f"{self.registry_url}/servicesList", json={"id": self.service_id}, timeout=5)  # send the heartbeat
                if resp.status_code == 404:  # catalog does not know us anymore
                    # Our entry expired (e.g. the registry was down for a while): register again.
                    requests.post(f"{self.registry_url}/servicesList", json=self.service_info, timeout=5)  # register again
            except Exception:  # catalog not reachable
                pass  # ignore, try again next time

    # Find (through the catalog) which service gives the stored history.
    def find_history_url(self):
        # Ask the catalog who serves stored history instead of hard-coding the
        # adaptor's address.
        services = requests.get(f"{self.registry_url}/servicesList", timeout=5).json()  # list of all services
        for service in services:  # check each service
            for detail in service.get("servicesDetails", []):  # check each of its interfaces
                if detail.get("serviceType") == "REST" and "/history" in detail.get("endpoints", []):  # REST with /history?
                    return f"http://{detail['serviceIP']}/history"  # found it -> return its URL
        return None  # nobody offers history yet

    # --- training -----------------------------------------------------------

    # Turn the history into examples: inputs (X) and "how much the temp changed" (y).
    def build_dataset(self, samples, zone):
        """Turn the history into (features, target) pairs for one room. The
        target is how much the temperature changes over the next few steps."""
        h = self.cfg["horizon_steps"]  # how many steps ahead we predict (3)
        rows = []  # cleaned readings: (time, temp, outdoor temp, window, light)
        for s in samples:  # each stored moment
            room = s["zones"].get(zone, {})  # this room's readings at that moment
            outside = s["zones"].get(self.outdoor_zone, {})  # outdoor readings at that moment
            if "temp" in room and "temp" in outside:  # we need both temperatures
                rows.append((to_epoch(s["t"]), room["temp"], outside["temp"],  # keep time and temperatures
                             room.get("window", 0.0), room.get("light", 0.0)))  # window and light (0 if missing)

        X, y = [], []  # X = inputs, y = answers
        for i in range(len(rows) - h):  # each row that has h rows after it
            # Skip any stretch that spans a gap (the system was switched off).
            if rows[i + h][0] - rows[i][0] > h * self.cfg["max_step_seconds"]:  # too much time between now and h steps later?
                continue  # skip it
            _, temp, out_temp, window, light = rows[i]  # unpack the current row
            # Only learn from stretches where nobody moved the window. The data
            # comes from the running system, so otherwise the model would learn
            # the analyzer's future reactions instead of how the room behaves.
            if any(rows[j][3] != window for j in range(i, i + h + 1)):  # did the window move in this stretch?
                continue  # skip it
            X.append(make_features(temp, out_temp, window, light))  # inputs now
            y.append(rows[i + h][1] - temp)  # answer: temperature h steps later minus now
        return np.array(X), np.array(y)  # return as number arrays

    # Train and test the model for one room.
    def train_zone(self, zone, samples):
        X, y = self.build_dataset(samples, zone)  # build the examples
        if len(y) < self.cfg["min_samples"]:  # too few examples?
            return None  # cannot train yet

        # Time series: train on the older part and test on the most recent part.
        # Shuffling would let the test peek into the future.
        split = int(len(y) * (1 - self.cfg["test_fraction"]))  # index where the newest 20% starts
        model = LinearRegression().fit(X[:split], y[:split])  # train on the older 80%
        mae = mean_absolute_error(y[split:], model.predict(X[split:]))  # model's average error on the newest 20%
        # Naive baseline: "the temperature will stay where it is".
        mae_naive = mean_absolute_error(y[split:], np.zeros(len(y) - split))  # error if we always guess "no change"

        # Only worth using if it is clearly better than the naive guess; with
        # little data a model can win by chance on a small test set.
        usable = mae <= (1 - self.cfg["min_improvement"]) * mae_naive  # at least 10% better than naive?

        # The live model is refitted on all the data.
        model = LinearRegression().fit(X, y)  # train again on 100% of the data
        return {  # everything we know about this model
            "model": model,  # the trained model itself
            "samples": len(y),  # how many examples it saw
            "mae": round(float(mae), 3),  # its test error (C)
            "mae_naive": round(float(mae_naive), 3),  # naive test error (C)
            "usable": bool(usable),  # will we publish its forecasts?
            "coefficients": {name: round(float(c), 4) for name, c in zip(FEATURES, model.coef_)},  # weight of each input
            "intercept": round(float(model.intercept_), 4),  # constant part of the line
            "horizon_s": int(self.cfg["horizon_steps"] * self.step_seconds),  # how far ahead it predicts, in seconds
            "trained_at": time.strftime("%Y-%m-%d %H:%M:%S"),  # when it was trained
        }

    # Download the history and retrain a model for every room.
    def retrain(self):
        url = self.find_history_url()  # where to get the history
        if url is None:  # nobody offers it yet
            print("No history provider in the catalog yet.")
            return  # try again later
        resp = requests.get(url, params={"results": self.cfg["history_results"]}, timeout=60)  # download up to 2000 records
        resp.raise_for_status()  # stop with an error if the request failed

        # Only recent data: older runs may come from a different simulator.
        cutoff = time.time() - self.cfg["history_hours"] * 3600  # time 6 hours ago
        samples = [s for s in resp.json()["samples"] if to_epoch(s["t"]) >= cutoff]  # keep only the last 6 hours
        if len(samples) > 1:  # at least 2 records to measure a step
            times = [to_epoch(s["t"]) for s in samples]  # all times in seconds
            steps = sorted(b - a for a, b in zip(times, times[1:]))  # gaps between neighbours, sorted
            self.step_seconds = float(steps[len(steps) // 2])  # the middle gap (median) = normal step

        zones = sorted({z for s in samples for z in s["zones"] if z != self.outdoor_zone})  # all room names, without outdoor
        if not zones:  # no rooms in the data
            print("No recent history yet, waiting for data.")
        models = {}  # new models, built here
        for zone in zones:  # each room
            info = self.train_zone(zone, samples)  # train it
            if info is None:  # not enough data
                print(f"[{zone}] not enough recent history yet ({len(samples)} samples), skipping")
                continue  # next room
            models[zone] = info  # save the model
            verdict = "in use" if info["usable"] else "not clearly better than naive, held back"  # text for the log
            print(f"[{zone}] trained on {info['samples']} samples: MAE {info['mae']} C "
                  f"vs naive {info['mae_naive']} C ({verdict})")  # print the result
        self.models = models  # replace the old models with the new ones

    # Loop that retrains the models from time to time.
    def training_worker(self):
        while True:  # forever
            try:
                self.retrain()  # train all rooms
            except Exception as e:  # something went wrong (e.g. network)
                print(f"Training skipped: {e}")
            # Retry soon while there is no model yet, then settle to the normal pace.
            time.sleep(self.cfg["retrain_minutes"] * 60 if self.models else 120)  # 10 min if we have models, else 2 min

    # --- live forecasting ---------------------------------------------------

    # Predict the future temperature of one room from the latest live readings.
    def predict(self, zone, info):
        room = self.latest.get(zone, {})  # latest readings of the room
        outside = self.latest.get(self.outdoor_zone, {})  # latest outdoor readings
        if "temp" not in room or "temp" not in outside:  # missing a temperature?
            return None  # cannot predict
        x = make_features(room["temp"], outside["temp"], room.get("window", 0.0), room.get("light", 0.0))  # build the inputs
        change = info["model"].predict(np.array([x]))[0]  # model says: temperature will change by this much
        return round(room["temp"] + float(change), 2)  # future temp = now + change

    # Loop that publishes a forecast for every room every few seconds.
    def publish_worker(self):
        while True:  # forever
            time.sleep(self.cfg["publish_seconds"])  # wait 10 s
            horizon = self.cfg["horizon_steps"] * self.step_seconds  # how far ahead, in seconds
            for zone, info in list(self.models.items()):  # each room with a model
                if not info["usable"]:  # model is not good enough
                    continue  # a model that cannot beat the naive guess stays quiet
                value = self.predict(zone, info)  # forecast temperature
                if value is None:  # no live data
                    continue  # skip this room
                target_time = int(time.time() + horizon)  # the moment the forecast is for
                self.forecasts[zone] = {"value": value, "for": target_time, "horizon_s": int(horizon)}  # save it for GET /forecast
                # SenML like the sensors; "t" is the moment the forecast is for.
                payload = json.dumps({  # build the message
                    "bn": f"home/{zone}/",  # base name = the room
                    "e": [{"n": "temp_forecast", "u": "Cel", "t": target_time, "v": value}]  # name, unit, time, value
                })
                self.client.publish(f"home/{zone}/forecast/temp", payload)  # send it over MQTT

    # --- mqtt ---------------------------------------------------------------

    # Called when we connect to the broker.
    def on_connect(self, client, userdata, flags, rc):
        if rc == 0:  # 0 = connected OK
            print("Forecaster connected to MQTT broker.")
            self.client.subscribe("home/+/sensor/+")  # receive all sensor readings of all zones
            self.client.subscribe("home/+/actuator/window")  # receive all window positions
        else:  # connection refused
            print(f"MQTT connection failed: {rc}")

    # Called for every MQTT message we receive: store the newest value.
    def on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode())  # bytes -> text -> JSON
            if not isinstance(payload, dict):  # must be a JSON object
                return  # ignore anything else
            parts = msg.topic.split('/')  # e.g. "home/room1/sensor/temp" -> ["home","room1","sensor","temp"]
            if len(parts) < 4:  # topic too short
                return  # ignore
            zone, kind, name = parts[1], parts[2], parts[3]  # room, "sensor"/"actuator", reading name

            if kind == "sensor":  # a sensor reading
                value = senml_value(payload)  # take the number out of SenML
                if not isinstance(value, (int, float)):  # not a number?
                    return  # ignore
                self.latest.setdefault(zone, {})[name] = float(value)  # save it as the newest reading
            elif kind == "actuator" and isinstance(payload.get("position"), (int, float)):  # a window position message
                self.latest.setdefault(zone, {})["window"] = float(payload["position"])  # save the window position
        except json.JSONDecodeError:  # message is not valid JSON
            pass  # ignore it

    # Start everything: catalog, MQTT, background loops and the REST server.
    def start(self):
        self.discover_and_register()  # get broker info and register
        threading.Thread(target=self.heartbeat_worker, daemon=True).start()  # start the heartbeat loop

        self.client = mqtt.Client(client_id=f"MQTT_{self.service_id}", transport=self.transport)  # create the MQTT client
        self.client.on_connect = self.on_connect  # function to call on connect
        self.client.on_message = self.on_message  # function to call on each message

        print("Connecting to broker...")
        self.client.connect(self.broker, self.port, 60)  # connect (60 s keep-alive)
        self.client.loop_start()  # handle MQTT in the background

        threading.Thread(target=self.training_worker, daemon=True).start()  # start the training loop
        threading.Thread(target=self.publish_worker, daemon=True).start()  # start the publishing loop

        port = int(self.service_ip.split(":")[1])  # take the port from "forecaster:8082"
        print(f"Starting forecaster REST server on port {port}...")
        conf = {
            '/': {
                'request.dispatch': cherrypy.dispatch.MethodDispatcher(),  # call GET/OPTIONS by HTTP method
                'tools.cors.on': True  # turn on the cors() headers
            }
        }
        cherrypy.tree.mount(ForecasterAPI(self), '/', conf)  # put the API at "/"
        cherrypy.config.update({'server.socket_host': '0.0.0.0'})  # listen on all network interfaces
        cherrypy.config.update({'server.socket_port': port})  # listen on our port

        cherrypy.engine.start()  # start the web server
        cherrypy.engine.block()  # keep the program running


if __name__ == "__main__":  # only when this file is run directly
    Forecaster().start()  # create the forecaster and start it
