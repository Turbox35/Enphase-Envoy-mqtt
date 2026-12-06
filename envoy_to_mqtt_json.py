#!/usr/bin/python3
# 
# This version reads json from Envoy then publishes the json to mqtt broker
#
# Version 1.0 1st September 2021 - Initial release
# Version 1.1 7th November 2021 - Include date/time to output for checking 
# Version 1.2 6th April 2022 - tidy up some comments
# Version 1.3 7th April 2022 - converted to work as a Home Assistant Addon
# Version 1.4 17th July 2023 - converted to work with V7 firmware by https://github.com/helderfmf
# Merged with MQTT Auto-Discovery support
#
# Ian Mills
# vk2him@gmail.com
#

import json
import yaml
import urllib3
import requests
from requests.auth import HTTPDigestAuth
import threading
import pprint
from datetime import datetime
import time
import xml.etree.ElementTree as ET
import hashlib
import os
import sys
import paho.mqtt.client as mqtt

# Disable warnings of self signed certificate https
urllib3.disable_warnings()

pp = pprint.PrettyPrinter()
session = requests.Session()

# Settings come from environment variables, then data/options.json (optional).
options_file = os.environ.get("OPTIONS_FILE", "/data/options.json")
if not os.path.exists(options_file) and os.path.exists("data/options.json"):
    options_file = "data/options.json"

if os.path.exists(options_file):
    with open(options_file, "r") as f:
        option_dict = json.load(f)
else:
    option_dict = {}


def get_option(key, default=None):
    return os.environ.get(key, option_dict.get(key, default))


def get_bool_option(key, default=False):
    value = get_option(key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def get_float_option(key, default):
    value = get_option(key, default)
    if value is None or value == "":
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        print(f'Invalid value for {key}: using default {default}')
        return float(default)


class _Timestamp:
    """Formats the current time on every use."""
    def __str__(self):
        return datetime.now().strftime("%d/%m/%Y %H:%M:%S")


dt_string = _Timestamp()

#
##### Settings Start here
#
MQTT_HOST = get_option("MQTT_HOST")
MQTT_PORT = int(get_option("MQTT_PORT", 1883))
MQTT_TOPIC = get_option("MQTT_TOPIC", "envoy/json")
MQTT_USER = get_option("MQTT_USER")
MQTT_PASSWORD = get_option("MQTT_PASSWORD")
ENVOY_HOST = get_option("ENVOY_HOST", "envoy.local")
ENVOY_USE_HTTPS = get_bool_option("ENVOY_USE_HTTPS")
ENVOY_USER = get_option("ENVOY_USER")
ENVOY_USER_PASS = get_option("ENVOY_USER_PASS")
USE_FREEDS = get_bool_option("USE_FREEDS")
BATTERY_INSTALLED = get_bool_option("BATTERY_INSTALLED")
DEBUG = get_bool_option("DEBUG")
MQTT_TOPIC_FREEDS = "Inverter/GridWatts"
RETRY_DELAY = get_float_option("RETRY_DELAY", 0)

# Auto-discovery settings
MQTT_USE_DISCOVERY = get_bool_option("USE_DISCOVERY", False)
MQTT_TOPIC_DISCOVERY = get_option("DISCOVERY_TOPIC", "homeassistant")
MQTT_RETAIN_DISCOVERY = get_bool_option("RETAIN_DISCOVERY", False)

# Password generator
userName = b'installer'
DEFAULT_REALM = b'enphaseenergy.com'
gSerialNumber = None
tokenfile = '/data/token.txt' if os.path.exists('/data') else 'data/token.txt'
#### End Settings - no changes after this line


def is_json_valid(json_data):
    if isinstance(json_data, bytes):
        json_data = json_data.decode('utf-8', errors='replace')
    try:
        json.loads(json_data)
    except ValueError:
        return False
    return True


ENVOY_SCHEME = None  # resolved by fetch_envoy_info(): 'http' or 'https'


def fetch_envoy_info(host, use_https, attempts=12, wait=5, timeout=5):
    """Fetch /info from the Envoy, retrying and auto-detecting the scheme."""
    preferred = 'https' if use_https else 'http'
    fallback = 'http' if use_https else 'https'
    for attempt in range(1, attempts + 1):
        for scheme in (preferred, fallback):
            url = '%s://%s/info' % (scheme, host)
            try:
                response = session.get(url, timeout=timeout, verify=False)
            except requests.exceptions.RequestException as err:
                print(dt_string, 'Cannot reach Envoy at', url,
                      '(attempt %d of %d): %s' % (attempt, attempts, err))
                continue
            if response.status_code != 200:
                print(dt_string, 'Envoy /info returned', response.status_code, 'from', url)
                continue
            if scheme != preferred:
                print(dt_string, 'Envoy only answers on', scheme, '- set ENVOY_USE_HTTPS to',
                      'true' if scheme == 'https' else 'false', 'to skip this probe')
            return response, url, scheme
        if attempt < attempts:
            time.sleep(wait)
    return None, None, None


response_info, url_info, ENVOY_SCHEME = fetch_envoy_info(ENVOY_HOST, ENVOY_USE_HTTPS)
if response_info is None:
    print(dt_string, 'Giving up on the Envoy - check ENVOY_HOST, that it is powered on,'
          ' and whether it requires ENVOY_USE_HTTPS')
    sys.exit(1)
print(dt_string, 'Using', ENVOY_SCHEME, 'for the Envoy at', ENVOY_HOST)

serialNumber = []
version = []
try:
    root = ET.fromstring(response_info.content)
    serialNumber = [child.text for child in root.iter('sn')]
    version = [child.text for child in root.iter('software')]
except ET.ParseError as err:
    print(dt_string, 'Cannot decode /info from', url_info, ':', err)

if len(serialNumber) != 0:
    serialNumber = serialNumber[0]
    print(dt_string, 'Serial number:', serialNumber)
else:
    print(dt_string, 'Cannot decode serial number did not got valid XML for <sn> from ', url_info)
    print(dt_string, 'Response content:', response_info.content)
    sys.exit(1)

envoy_version = None
if len(version) != 0:
    if version[0].count('D7.') == 1:
        print(dt_string, 'Detected FW version 7')
        envoy_version = 7
    elif version[0].count('D8.') == 1:
        print(dt_string, 'Detected Firmware version D8')
        envoy_version = 8
    elif version[0].count('R5.') == 1:
        print(dt_string, 'Detected Firmware version R5')
        envoy_version = 5
    elif version[0].count('D5.') == 1:
        print(dt_string, 'Detected Firmware version D5')
        envoy_version = 5
    else:
        print(dt_string, 'Cannot match firmware version, got ', version)
else:
    print(dt_string, 'Cannot decode firmware version, did not got valid XML for <software> from ', url_info)
    print(dt_string, 'Response content:', response_info.content)

if envoy_version is None:
    print(dt_string, 'Cannot determine the Envoy firmware version, will not start')
    sys.exit(1)

if envoy_version != 5 and (not ENVOY_USER or not ENVOY_USER_PASS):
    print(dt_string, 'Firmware', envoy_version, 'needs ENVOY_USER and ENVOY_USER_PASS to generate a token')
    sys.exit(1)

if USE_FREEDS:
    print(dt_string, 'FREEDS is active, using topic:', MQTT_TOPIC_FREEDS)
else:
    print(dt_string, 'FREEDS is inactive')


# Token generator
def token_gen(token):
    if token is None or token == '':
        print(dt_string, 'Generating new token')
        data = {'user[email]': ENVOY_USER, 'user[password]': ENVOY_USER_PASS}
        if DEBUG:
            print(dt_string, 'Token data:', data)
        response = requests.post('https://enlighten.enphaseenergy.com/login/login.json?', data=data)
        if response.status_code != 200:
            print(dt_string, 'Failed connect to https://enlighten.enphaseenergy.com/login/login.json? to generate token part 1 got', response, ' using this info', data)
        else:
            if DEBUG:
                print(dt_string, 'Token response', response.text)
            response_data = json.loads(response.text)
            data = {'session_id': response_data['session_id'], 'serial_num': serialNumber, 'username': ENVOY_USER}
            response = requests.post('https://entrez.enphaseenergy.com/tokens', json=data)
            if response.status_code != 200:
                print(dt_string, 'Failed connect to https://entrez.enphaseenergy.com/tokens to generate token part 2 got', response, ' using this info', data)
            else:
                print(dt_string, 'Token generated', response.text)
                with open(tokenfile, 'w') as f:
                    f.write(response.text)
                return response.text
    else:
        return token


# Cache token
ENVOY_TOKEN = None
if envoy_version != 5:
    if not os.path.exists(tokenfile):
        with open(tokenfile, 'w') as f:
            f.write('')

    with open(tokenfile, 'r') as f:
        try:
            ENVOY_TOKEN = f.read()
            if ENVOY_TOKEN:
                print(dt_string, 'Read token from file', tokenfile, ': ', ENVOY_TOKEN)
            else:
                print(dt_string, 'No token in file:', tokenfile)
                ENVOY_TOKEN = token_gen(None)
        except Exception as e:
            print(e)


def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print(dt_string, "Connected to %s:%s" % (MQTT_HOST, MQTT_PORT))
        client.subscribe(MQTT_TOPIC)
        print(dt_string, 'Subscribed to MQTT_TOPIC:', "{0}".format(MQTT_TOPIC))
        if MQTT_USE_DISCOVERY:
            publish_discovery(client)
    elif rc == 1:
        print(dt_string, " Connection refused - unacceptable protocol version")
    elif rc == 2:
        print(dt_string, " Connection refused - identifier rejected")
    elif rc == 3:
        print(dt_string, " Connection refused - server unavailable")
    elif rc == 4:
        print(dt_string, " Connection refused - bad user name or password")
    elif rc == 5:
        print(dt_string, " Connection refused - not authorised")
    else:
        print(dt_string, " Connection failed - result code %d" % (rc))


def on_publish(client, userdata, mid):
    print("mid: {0}".format(str(mid)))


def on_disconnect(client, userdata, rc):
    print("Disconnect returned:")
    print("client: {0}".format(str(client)))
    print("userdata: {0}".format(str(userdata)))
    print("result: {0}".format(str(rc)))


def on_log(client, userdata, level, buf):
    print("{0}".format(buf))


def read_discovery_config():
    disc_path = '/discovery_configuration.yaml' if os.path.exists('/discovery_configuration.yaml') else 'discovery_configuration.yaml'
    with open(disc_path, 'r') as f:
        config = yaml.load(f, Loader=yaml.FullLoader)
    print(dt_string, "Discovery config read")
    return config


def publish_discovery(client):
    try:
        config = read_discovery_config()
    except Exception as e:
        print(dt_string, f"Failed to read discovery_configuration.yaml: {e}")
        return

    sensors = config.get('sensors', [])
    print(dt_string, "Sensors to declare: " + str(len(sensors)))
    sw_ver = version[0] if len(version) > 0 else "unknown"

    for sensor in sensors:
        integration_name = "Enphase-Envoy-mqtt"
        device_class = sensor.get('device_class')
        friendly_name = sensor['friendly_name']
        value_template = sensor['value_template']
        template = "{{ " + value_template + " }}"
        unit_of_measurement = sensor.get('unit_of_measurement')
        state_class = sensor.get('state_class')
        name = friendly_name + "_" + str(unit_of_measurement)
        state_topic = sensor['state_topic']
        unique_id = name
        fulltopic = f"{MQTT_TOPIC_DISCOVERY}/sensor/{name}/1/config"

        mqttmessage = {
            "value_template": template,
            "state_topic": state_topic,
            "json_attributes_topic": state_topic,
            "device": {
                "identifiers": [integration_name],
                "manufacturer": "ENPHASE",
                "model": "ENVOY",
                "name": "solar panels",
                "sw_version": sw_ver
            },
            "name": name,
            "unique_id": unique_id
        }
        if device_class and device_class != "none":
            mqttmessage["device_class"] = device_class
        if unit_of_measurement and unit_of_measurement != "none":
            mqttmessage["unit_of_measurement"] = unit_of_measurement
        if state_class and state_class != "none":
            mqttmessage["state_class"] = state_class

        msg = json.dumps(mqttmessage)
        result = client.publish(fulltopic, msg, retain=MQTT_RETAIN_DISCOVERY)
        if result[0] == 0:
            if DEBUG:
                print(dt_string, f"Send ok to topic `{fulltopic}`")
        else:
            print(dt_string, f"Failed to send message to topic {fulltopic}")


client = mqtt.Client()
client.on_connect = on_connect
client.on_disconnect = on_disconnect
client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
if DEBUG:
    print(dt_string, 'Will wait for mqtt connect')
client.connect(MQTT_HOST, int(MQTT_PORT), 30)
if DEBUG:
    print(dt_string, 'Finished waiting for mqtt connect')

if MQTT_USE_DISCOVERY:
    print(dt_string, 'MQTT Auto Discovery enabled')
else:
    print(dt_string, 'MQTT Auto Discovery disabled')

client.loop_start()


# Generation of Envoy password based on serial number
def emupwGetPasswdForSn(serialNumber, userName, realm):
    if serialNumber is None or userName is None:
        return None
    if realm is None:
        realm = DEFAULT_REALM
    return hashlib.md5(b'[e]' + userName + b'@' + realm + b'#' + serialNumber + b' EnPhAsE eNeRgY ').hexdigest()


def emupwGetPasswd(userName, realm):
    global gSerialNumber
    if gSerialNumber:
        return emupwGetPasswdForSn(gSerialNumber, userName, realm)
    return None


def emupwGetPublicPasswd(serialNumber, userName, realm, expiryTimestamp=0):
    if expiryTimestamp == 0:
        expiryTimestamp = int(time.time())
    return hashlib.md5(userName + b'@' + realm + b'#' + serialNumber + b'%d' % expiryTimestamp).hexdigest()


def emupwGetMobilePasswd(serialNumber, userName, realm=None):
    global gSerialNumber
    gSerialNumber = serialNumber
    digest = emupwGetPasswdForSn(serialNumber, userName, realm)
    countZero = digest.count('0')
    countOne = digest.count('1')
    password = ''
    for cc in digest[::-1][:8]:
        if countZero in (3, 6, 9):
            countZero -= 1
        countZero = max(0, min(20, countZero))
        if countOne in (9, 15):
            countOne -= 1
        countOne = max(0, min(26, countOne))
        if cc == '0':
            password += chr(ord('f') + countZero)
            countZero -= 1
        elif cc == '1':
            password += chr(ord('@') + countOne)
            countOne -= 1
        else:
            password += cc
    return password


def scrape_stream_production():
    poll_interval = get_float_option("POLL_INTERVAL", 1)
    global ENVOY_TOKEN
    ENVOY_TOKEN = token_gen(ENVOY_TOKEN)
    while True:
        delay = max(RETRY_DELAY, 1)
        try:
            url = '%s://%s/production.json' % (ENVOY_SCHEME, ENVOY_HOST)
            headers = {"Authorization": "Bearer " + ENVOY_TOKEN}
            stream = session.get(url, timeout=5, verify=False, headers=headers)
            if stream.status_code == 401:
                print(dt_string, 'Failed to autenticate', stream, ' generating new token')
                ENVOY_TOKEN = token_gen(None)
                headers = {"Authorization": "Bearer " + ENVOY_TOKEN}
                stream = session.get(url, timeout=5, verify=False, headers=headers)
            elif stream.status_code != 200:
                print(dt_string, 'Failed connect to Envoy got ', stream)
            else:
                if is_json_valid(stream.content):
                    json_string = json.dumps(stream.json())
                    client.publish(topic=MQTT_TOPIC, payload=json_string, qos=0)
                    if USE_FREEDS:
                        json_string_freeds = json.dumps(round(stream.json()['consumption'][0]['wNow']))
                        client.publish(topic=MQTT_TOPIC_FREEDS, payload=json_string_freeds, qos=0)
                    delay = poll_interval
                else:
                    print(dt_string, 'Invalid Json Response:', stream.content)
        except requests.exceptions.RequestException as e:
            print(dt_string, ' Exception fetching stream data: %s' % e)
        time.sleep(delay)


def scrape_stream_livedata():
    poll_interval = get_float_option("POLL_INTERVAL", 0.6)
    global ENVOY_TOKEN
    ENVOY_TOKEN = token_gen(ENVOY_TOKEN)
    activate_json = {"enable": 1}
    while True:
        delay = max(RETRY_DELAY, 1)
        try:
            url = 'https://%s/ivp/livedata/status' % ENVOY_HOST
            headers = {"Authorization": "Bearer " + ENVOY_TOKEN}
            stream = session.get(url, timeout=5, verify=False, headers=headers)
            if stream.status_code == 401:
                print(dt_string, 'Failed to autenticate', stream, ' generating new token')
                ENVOY_TOKEN = token_gen(None)
                headers = {"Authorization": "Bearer " + ENVOY_TOKEN}
                stream = session.get(url, timeout=5, verify=False, headers=headers)
            elif stream.status_code != 200:
                print(dt_string, 'Failed connect to Envoy got ', stream)
            elif is_json_valid(stream.content):
                if stream.json()['connection']['sc_stream'] == 'disabled':
                    url_activate = 'https://%s/ivp/livedata/stream' % ENVOY_HOST
                    print(dt_string, 'Stream is not active, trying to enable')
                    response_activate = session.post(url_activate, verify=False, headers=headers, json=activate_json)
                    if is_json_valid(response_activate.content):
                        if response_activate.json()['sc_stream'] == 'enabled':
                            print(dt_string, 'Success, stream is active now')
                            delay = poll_interval
                        else:
                            print(dt_string, 'Failed to activate stream ', response_activate.content)
                    else:
                        print(dt_string, 'Invalid Json Response:', response_activate.content)
                else:
                    json_string = json.dumps(stream.json())
                    client.publish(topic=MQTT_TOPIC, payload=json_string, qos=0)
                    if USE_FREEDS:
                        json_string_freeds = json.dumps(round(stream.json()["meters"]["grid"]["agg_p_mw"] * 0.001))
                        client.publish(topic=MQTT_TOPIC_FREEDS, payload=json_string_freeds, qos=0)
                    delay = poll_interval
            elif not is_json_valid(stream.content):
                print(dt_string, 'Invalid Json Response:', stream.content)
        except requests.exceptions.RequestException as e:
            print(dt_string, ' Exception fetching stream data: %s' % e)
        time.sleep(delay)


def scrape_stream_meters():
    poll_interval = get_float_option("POLL_INTERVAL", 0.6)
    global ENVOY_TOKEN
    ENVOY_TOKEN = token_gen(ENVOY_TOKEN)
    while True:
        delay = max(RETRY_DELAY, 1)
        try:
            url = 'https://%s/ivp/meters/readings' % ENVOY_HOST
            if DEBUG:
                print(dt_string, 'Url:', url)
            headers = {"Authorization": "Bearer " + ENVOY_TOKEN}
            if DEBUG:
                print(dt_string, 'headers:', headers)
            stream = session.get(url, timeout=5, verify=False, headers=headers)
            if DEBUG:
                print(dt_string, 'stream:', stream.content)
            if stream.status_code == 401:
                print(dt_string, 'Failed to autenticate', stream, ' generating new token')
                ENVOY_TOKEN = token_gen(None)
                headers = {"Authorization": "Bearer " + ENVOY_TOKEN}
                if DEBUG:
                    print(dt_string, 'headers after 401:', headers)
                stream = session.get(url, timeout=5, verify=False, headers=headers)
                if DEBUG:
                    print(dt_string, 'stream after 401:', stream.content)
            elif stream.status_code != 200:
                print(dt_string, 'Failed connect to Envoy got ', stream)
                if DEBUG:
                    print(dt_string, 'stream after != 200:', stream.content)
            else:
                if is_json_valid(stream.content):
                    data = stream.json()
                    if DEBUG:
                        print(dt_string, 'Json Response:', data)
                    json_string = json.dumps(data)
                    client.publish(topic=MQTT_TOPIC, payload=json_string, qos=0)

                    if USE_FREEDS:
                        json_string_freeds = json.dumps(round(data[1]["activePower"]))
                        if DEBUG:
                            print(dt_string, 'Json freeds:', data[1]["activePower"])
                        client.publish(topic=MQTT_TOPIC_FREEDS, payload=json_string_freeds, qos=0)

                    if MQTT_USE_DISCOVERY:
                        mqttmessage_1 = {
                            "voltage": data[0]['voltage'],
                            "actEnergyDlvd": data[0]['actEnergyDlvd'] / 1000,
                            "actEnergyRcvd": data[0]['actEnergyRcvd'] / 1000,
                            "activePower": data[0]['activePower'],
                            "pwrFactor": data[0]['pwrFactor']
                        }
                        client.publish(topic="EnvoyData/1", payload=json.dumps(mqttmessage_1), qos=0)

                        mqttmessage_2 = {
                            "voltage": data[1]['voltage'],
                            "actEnergyDlvd": data[1]['actEnergyDlvd'] / 1000,
                            "actEnergyRcvd": data[1]['actEnergyRcvd'] / 1000,
                            "activePower": data[1]['activePower'],
                            "pwrFactor": data[1]['pwrFactor']
                        }
                        client.publish(topic="EnvoyData/2", payload=json.dumps(mqttmessage_2), qos=0)

                        consEnergy = (
                            data[0]['actEnergyDlvd'] / 1000
                            + data[1]['actEnergyDlvd'] / 1000
                            - data[0]['actEnergyRcvd'] / 1000
                            - data[1]['actEnergyRcvd'] / 1000
                        )
                        consPower = data[0]['activePower'] + data[1]['activePower']
                        mqttmessage_3 = {
                            "consEnergy": consEnergy,
                            "consPower": consPower
                        }
                        client.publish(topic="EnvoyData/3", payload=json.dumps(mqttmessage_3), qos=0)

                    delay = poll_interval
                else:
                    print(dt_string, 'Invalid Json Response:', stream.content)
        except requests.exceptions.RequestException as e:
            print(dt_string, ' Exception fetching stream data: %s' % e)
        time.sleep(delay)


def scrape_stream():
    serial = serialNumber.encode("utf-8")
    ENVOY_PASSWORD = emupwGetMobilePasswd(serial, userName)
    print(dt_string, 'Envoy password is', ENVOY_PASSWORD)
    if DEBUG:
        print(dt_string, 'Username:', userName.decode())
    auth = HTTPDigestAuth(userName.decode(), ENVOY_PASSWORD)
    if DEBUG:
        print(dt_string, 'auth:', auth)
    marker = b'data: '
    while True:
        try:
            url = '%s://%s/stream/meter' % (ENVOY_SCHEME, ENVOY_HOST)
            if DEBUG:
                print(dt_string, 'Url:', url)
            stream = session.get(url, auth=auth, stream=True, timeout=5)
            for line in stream.iter_lines():
                if line.startswith(marker):
                    if DEBUG:
                        print(dt_string, 'Line marker:', line)
                    data = json.loads(line.replace(marker, b''))
                    json_string = json.dumps(data)
                    client.publish(topic=MQTT_TOPIC, payload=json_string, qos=0)
        except requests.exceptions.RequestException as e:
            print(dt_string, ' Exception fetching stream data: %s' % e)
            time.sleep(max(RETRY_DELAY, 1))


def main():
    if envoy_version == 5:
        stream_thread = threading.Thread(target=scrape_stream)
        stream_thread.start()
    elif BATTERY_INSTALLED:
        stream_thread = threading.Thread(target=scrape_stream_livedata)
        stream_thread.start()
    elif envoy_version in (7, 8):
        stream_thread = threading.Thread(target=scrape_stream_meters)
        stream_thread.start()
    else:
        print(dt_string, 'Dont know what version to use, will not start')


if __name__ == '__main__':
    main()
