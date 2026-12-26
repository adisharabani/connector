#!/usr/bin/python3

from .connector import Connector
from .service import Service
import subprocess
import re
from typing import Any
from dataclasses import dataclass
from logger import get_logger
from shell_listener import ShellListener
import json
import os
import shlex
import threading
import time
from pathlib import Path

logger = get_logger(__name__)


mqtt_protocols = {  "plain": {
                        "state_suffix": "",
                        "command_suffix": "",
                        "states" : [],
                        "commands": []
                    }, 
                    "covering": {
                        "state_suffix" : "/state",
                        "command_suffix" : "/command",
                        "states" : ["closed", "open"],
                        "commands" : ["close", "open"]
                    }
                }

class MQTTDevice(Connector):
    def __init__(self, mqtt: 'MQTT', topic: str, protocol = {"state_suffix": "", "command_suffix": "", "states": [], "commands": []}, retain = False, process_same_value_events = False):
        super().__init__(name = f"MQTTDevice<{topic}>", process_same_value_events = process_same_value_events)
        self.mqtt = mqtt

        self.topic = topic
        self.protocol = protocol
        self.retain = retain
        
        # Register the listener for state updates
        self.mqtt.topics.add(topic)
        self.listener = self.mqtt.listener.filter(f"{self.topic}{self.protocol['state_suffix']} ({'|'.join(map(str,self.protocol['states'])) if self.protocol['states'] else '.*'})")
        self.listener.register(self._on_state_update)
        
    def _on_state_update(self, line: str, match: str):
        """Handle state updates from MQTT"""
        try:
            logger.debug("on_state_update %s %s", line, match)
            index = self.protocol['states'].index(match) if self.protocol['states'] else match
            self.set(index, act=False)
        except ValueError:
            logger.warning("Unrecognized state '%s' for device %s", match, self.topic)
            self.set(match, act=False)
            
    
    def _set_action(self, value: Any) -> None:
        """Override _set_action to send MQTT command when value changes"""
        message = self.protocol['commands'][value] if self.protocol['commands'] else value
        command_topic = f"{self.topic}{self.protocol['command_suffix']}"

        logger.info("Setting %s to %s", command_topic, message)
        self.mqtt.send(topic=command_topic, message=message, retain = self.retain)



class MQTTSwitch(Connector):
    """On/off over MQTT (e.g. Jarvis's floor heating): commands arrive on <topic>/set (true|false,
    never retained); the state is published, retained, on <topic>. A command only passes on to what
    this is bound to; setting this (from the device) publishes the state. So the state on MQTT is
    always the device's own."""
    def __init__(self, mqtt: 'MQTT', topic: str):
        super().__init__(name=f"MQTTSwitch<{topic}>")
        self.mqtt = mqtt
        self.topic = topic
        self.mqtt.topics.add(topic)
        self.listener = self.mqtt.listener.filter(f"^{re.escape(topic)}/set (true|false)$")
        self.listener.register(self._on_command)

    def _on_command(self, line: str, match: str):
        logger.info("%s: asked to turn %s", self.topic, "on" if match == "true" else "off")
        for listener in self._listeners:
            listener(match == "true")

    def set(self, value: Any, act=True) -> bool:
        self._value = bool(value)
        self.mqtt.send(topic=self.topic, message="true" if value else "false", retain=True)
        return True


class MQTTFields(Connector):
    """A dict published as one retained topic per field (<topic>/<field>), only the fields that
    changed: e.g. a lock behind the Nuki bridge, in the same topics the newer Nuki locks use."""
    def __init__(self, mqtt: 'MQTT', topic: str):
        super().__init__(name=f"MQTTFields<{topic}>")
        self.mqtt = mqtt
        self.topic = topic
        self.sent = {}

    def set(self, value: Any, act=True) -> bool:
        for k, v in (value or {}).items():
            text = ("true" if v else "false") if isinstance(v, bool) else str(v)
            if self.sent.get(k) != text:
                self.mqtt.send(topic=f"{self.topic}/{k}", message=text, retain=True)
                self.sent[k] = text
        self._value = value
        return True


class Closeby:
    """presense/<name>/inside|outside/closeby: is the person close to that sensor? A closer look at the state it
    belongs to, so only ever true while that state (a Connector) is on: a phone in a room near the gate is not
    "outside/closeby" while its owner is home. True at the first reading nearer than `distance`, false once there
    was none for `hold` seconds (single readings jump about) or the state turned off. Only published: nothing here
    changes inside / outside, and a failed publish never disturbs them."""
    def __init__(self, mqtt, topic, state, distance, hold):
        self.mqtt, self.topic, self.state = mqtt, topic, state
        self.distance, self.hold = distance, hold
        self.near = None
        self.near_at = 0.0
        self.timer = None
        self.lock = threading.RLock()     # readings and the timer come on different threads
        self._publish(False)              # what a previous run left retained may be long over
        state.on_set(lambda value: value or self._publish(False))

    def heard(self, distance):
        if distance >= self.distance:
            return
        with self.lock:
            if not self.state.get():
                return
            self.near_at = time.monotonic()
            self._publish(True)
            if self.timer is None:
                self._wait(self.hold)

    def _wait(self, seconds):
        self.timer = threading.Timer(seconds, self._check)
        self.timer.daemon = True
        self.timer.start()

    def _check(self):
        with self.lock:
            self.timer = None
            if not self.near:
                return
            left = self.near_at + self.hold - time.monotonic()
            if left > 0:
                self._wait(left)
            else:
                self._publish(False)

    def _publish(self, near):
        with self.lock:
            if near == self.near:
                return
            self.near = near
            try:
                self.mqtt.send(topic=self.topic, message="true" if near else "false", retain=True)
            except Exception as e:
                logger.warning("Couldn't publish %s: %s", self.topic, e)


class UserPresense:
    """One person's presence, from two ESPresense sensors: inside (the entrance) and outside (the gate).

    Someone at home is going out when the outside sensor reads them closer than outside_distance,
    and, when exit_entrance_distance is set, only if the inside sensor read that same device closer
    than that within the last exit_entrance_window seconds: on the way out one passes the entrance.
    (A phone in a room near the gate can read close to it without anyone leaving.)
    Another way out that doesn't pass the inside sensor counts the same: exit_door_at() says when such a
    door (the guest room's) last opened, None if it hasn't."""
    def __init__(self, mqtt, name, inside_room, outside_room, outside_reset_time=None, outside_distance=None,
                 exit_entrance_distance=None, exit_entrance_window=180, retain=True,
                 closeby_distance=None, closeby_hold=10, exit_door_at=None):
        logger.info("Creating UserPresense(name=%s, inside_room=%s, outside_room=%s)", name, inside_room, outside_room)
        self.mqtt = mqtt
        self.name = name
        self.inside_room = inside_room
        self.outside_room = outside_room
        self.outside_reset_time = outside_reset_time
        self.outside_distance = outside_distance
        self.exit_entrance_distance = exit_entrance_distance
        self.exit_entrance_window = exit_entrance_window
        self.exit_door_at = exit_door_at or (lambda: None)
        self.near_entrance_at = {}  # device name -> when the inside sensor last read it that close

        bool_protocol = {"state_suffix": "", "command_suffix": "", "states": ["false","true"], "commands": ["false", "true"]}
        self.inside = MQTTDevice(mqtt=mqtt, topic=f"presense/{name}/inside", protocol=bool_protocol, retain=retain)
        self.outside = MQTTDevice(mqtt=mqtt, topic=f"presense/{name}/outside", protocol=bool_protocol, retain=retain)

        self.inside.device_name = name.lower()
        self.outside.device_name = name.lower()

        self.timer = None

        self.closeby = {}   # room -> Closeby
        if closeby_distance is not None:
            self.closeby = {room: Closeby(mqtt, f"{state.topic}/closeby", state, closeby_distance, closeby_hold)
                            for room, state in ((inside_room, self.inside), (outside_room, self.outside)) if room}

    def __repr__(self):
        return f"UserPresense(name={self.name}, inside={self.inside.get()}, outside={self.outside.get()})"

    def parse_esp32_message(self, room, message):
        logger.debug("parse_esp32_message %s %s", room, message)
        message = json.loads(message)
        device_name = message.get("name").lower()
        if room == self.inside_room:
            self._heard_inside(device_name, message["distance"])
        elif room == self.outside_room:
            self._heard_outside(device_name, message["distance"])
        if room in self.closeby:   # after inside / outside have settled
            self.closeby[room].heard(message["distance"])

    def _heard_inside(self, device_name, distance):
        if self.exit_entrance_distance is not None and distance < self.exit_entrance_distance:
            self.near_entrance_at[device_name] = time.monotonic()
        # make sure the device reported inside is the same actual device that last went outside
        if device_name == self.outside.device_name:
            # set outside to 0 but only a few seconds later
            if self.inside.get() == 0:
                self.reset_outside_timer()
            self.inside.set(1)

    def _heard_outside(self, device_name, distance):
        # Only a reading that puts us outside counts: it keeps outside on for another outside_reset_time. The rest
        # (home, and the sensor still hears us indoors) must not: outside, and the gate with it, would stay on.
        # If not home, then we are definitely outside
        if not self.inside.get():
            self._set_outside(device_name)
            self.reset_outside_timer()
        # If we are home, then we are outside only if we are close to the outside sensor...
        elif self.outside_distance is None or distance < self.outside_distance:
            # ...having just passed the entrance, or another door out just opened
            if self._came_from_entrance(device_name) or self._exit_door_opened():
                self.inside.set(0)
                self._set_outside(device_name)
                self.reset_outside_timer()
            else:
                logger.info("%s: %.2f m from %s but not seen near %s lately: not going out",
                            self.name, distance, self.outside_room, self.inside_room)

    def _set_outside(self, device_name):
        self.outside.set(1)
        self.outside.device_name = device_name

    def _came_from_entrance(self, device_name):
        if self.exit_entrance_distance is None:
            return True
        seen = self.near_entrance_at.get(device_name)
        return seen is not None and time.monotonic() - seen <= self.exit_entrance_window

    def _exit_door_opened(self):
        opened = self.exit_door_at()
        return opened is not None and time.monotonic() - opened <= self.exit_entrance_window

    def reset_outside_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.outside_reset_time and self.outside.get():
            self.timer = threading.Timer(self.outside_reset_time, lambda: self.outside.set(0))
            self.timer.start()



class GroupPresense:
    """Is anyone of a group (config: espresense groups) inside / outside: like "anybody", but only those listed.
    Only in Connector, unless given the MQTT service: then also on presense/<name>/inside|outside, retained."""
    def __init__(self, name, ids, mqtt=None):
        self.ids = {str(i).lower() for i in ids}
        if mqtt:
            published = UserPresense(mqtt, name, None, None)
            self.inside, self.outside = published.inside, published.outside
        else:
            self.inside = Connector(name=f"Group {name}<inside>")
            self.outside = Connector(name=f"Group {name}<outside>")

    def has(self, sensor_id):
        """Listed as it is (adi, friend:myca), or another device of someone listed (adi:watch). "friend:adi" isn't adi."""
        sensor_id = sensor_id.lower()
        return any(sensor_id == i or sensor_id.startswith(i + ":") for i in self.ids)

    def update(self, sensors):
        mine = [sensor for key, sensor in sensors.items() if self.has(key)]
        self.outside.set(1 if any(sensor.outside.get() for sensor in mine) else 0)
        self.inside.set(1 if any(sensor.inside.get() for sensor in mine) else 0)


class ESPresense(Service):
    def __init__(self, service: 'MQTT', inside_room, outside_room, outside_reset_time=3, outside_distance=3,
                 exit_entrance_distance=None, exit_entrance_window=180, groups=None,
                 publish_groups=(), also_home=None, closeby_distance=None, closeby_hold=10, exit_doors=()):
        logger.info(f"Creating ESPresense (Inside room: {inside_room}, Outside room: {outside_room})")
        
        self.mqtt = service
        self.inside_room = inside_room
        self.outside_room = outside_room
        self.outside_reset_time = outside_reset_time
        self.outside_distance = outside_distance
        self.exit_entrance_distance = exit_entrance_distance
        self.exit_entrance_window = exit_entrance_window
        self.closeby_distance = closeby_distance
        self.closeby_hold = closeby_hold

        # other doors out, that don't pass the inside sensor: [{topic, open}] – open is the payload that says so
        self.exit_door_at = None    # when one last opened
        self.exit_doors = {}        # topic -> is it open (not listed until it's first heard)
        for door in exit_doors:
            self.mqtt.topics.add(door["topic"])
            self.mqtt.listener.filter(f"^{re.escape(door['topic'])} (.*)$").register(
                lambda line, match, door=door: self._on_exit_door(door["topic"], match.strip() == str(door["open"])))

        self.sensors = {}
        self.groups = {name: GroupPresense(name, ids, service if name in publish_groups else None)
                       for name, ids in (groups or {}).items()}
        # a topic (true|false) saying someone the sensors can't see is home (Jarvis: guests on the Wi-Fi): counts for anybody
        self.others_home = False
        if also_home:
            self.mqtt.topics.add(also_home)
            self.mqtt.listener.filter(f"^{re.escape(also_home)} (true|false)$").register(self._on_others_home)

        self.anybody = None

        self.anybody  = UserPresense(self.mqtt, "anybody", self.inside_room, self.outside_room, retain=False)
        self.anybody_updates_enabled = False
        def enable_anybody_updates():
            self.anybody_updates_enabled = True
            self.update_anybody_sensor()
        threading.Timer(5, enable_anybody_updates).start()
   

        # self.anybody.inside.set(0)
        # self.anybody.outside.set(0)

        # Register the listener for state updates
        self.mqtt.topics.add(f"espresense/devices")
        self.mqtt.topics.add(f"presense")

        self.listener = self.mqtt.listener.filter(f"espresense/devices/(?P<name>[^/]*)/(?P<room>{inside_room}{f'|{outside_room}' if outside_room else ''}) (?P<message>.*)", log=False)
        self.listener.register(self._on_esp32_update)


        self.init_listener = self.mqtt.listener.filter(f"^presense/(?P<name>[^/]*)/(?P<location>inside|outside) (?P<state>.*)", log=False)
        self.init_listener.register(self._on_presense_init)

    def __getattr__(self, name):
        return self._get_sensor(name)

    def device(self,name):
        return self._get_sensor(name)
        
    def _get_sensor(self,name):
        if name not in self.sensors:
            self.sensors[name]  = UserPresense(self.mqtt, name, self.inside_room, self.outside_room, self.outside_reset_time, self.outside_distance,
                                               self.exit_entrance_distance, self.exit_entrance_window,
                                               closeby_distance=self.closeby_distance, closeby_hold=self.closeby_hold,
                                               exit_door_at=lambda: self.exit_door_at)
            self.sensors[name].inside.on_set(self.update_anybody_sensor)
            self.sensors[name].outside.on_set(self.update_anybody_sensor)

        return self.sensors[name]
        
    def _on_exit_door(self, topic, is_open):
        # only the moment it opens: not how it stands at the start (retained), nor the same state said again
        if is_open and self.exit_doors.get(topic) is False:
            self.exit_door_at = time.monotonic()
            logger.info("Exit door opened: %s", topic)
        self.exit_doors[topic] = is_open

    def _on_others_home(self, line, match):
        self.others_home = match == "true"
        self.update_anybody_sensor()

    def group(self, name):
        return self.groups[name]

    def update_anybody_sensor(self, value=None):
        if not self.anybody_updates_enabled:
            return
            
        self.anybody.outside.set(1 if any(sensor.outside.get() for sensor in self.sensors.values()) else 0)
        self.anybody.inside.set(1 if self.others_home or any(sensor.inside.get() for sensor in self.sensors.values()) else 0)

        for group in self.groups.values():
            group.update(self.sensors)

        inside_keys = [key for key, sensor in self.sensors.items() if sensor.inside.get()]
        outside_keys = [key for key, sensor in self.sensors.items() if sensor.outside.get()]
        away_keys = [key for key, sensor in self.sensors.items() if not sensor.inside.get() and not sensor.outside.get()]
        sensor_states = f"Inside: {inside_keys}; Outside: {outside_keys}; Away: {away_keys}"
        logger.debug(f"Updated anybody sensor: {'inside ' if self.anybody.inside.get() else ''}{'outside ' if self.anybody.outside.get() else ''}/ {sensor_states}")
        
    def _on_esp32_update(self, line: str, match: dict):
        """Handle espresenses state updates received from MQTT"""
        try:
            sensor = self._get_sensor(match["name"])
            sensor.parse_esp32_message(match["room"], match["message"])
        except ValueError:
            logger.warning("Problematic espresense line: '%s' (Match: %s)", line, match)

    def _on_presense_init(self, line: str, match: dict):
        """Handle presense state updates received from MQTT"""
        try:
            if match["name"] == "anybody" or match["name"] in self.groups:
                # worked out from the people's own sensors, not a person: we don't want to initialize it from MQTT
                return
            sensor = self._get_sensor(match["name"])
            logger.info("Initializing sensor %s: %s", match["name"], repr(sensor))
            if match["location"] == "inside" and sensor.inside.get() is None:
                sensor.inside.set(1 if match["state"] == "true" else 0, act=False)
                logger.info("Initialized inside sensor for %s to %s (%s)", sensor.name, match["state"]=="true", match["state"])
            elif match["location"] == "outside" and sensor.outside.get() is None:
                sensor.outside.set(1 if match["state"] == "true" else 0, act=False)
                logger.info("Initialized outside sensor for %s to %s (%s)", sensor.name, match["state"]=="true", match["state"])
        except ValueError:
            logger.warning("Problematic presense line: '%s' (Match: %s)", line, match)
        self.update_anybody_sensor()


# The login for mosquitto_sub / mosquitto_pub, which read it from $XDG_CONFIG_HOME/<their name>:
# on their command line (-P) every user on this machine could read it in the process list.
LOGIN_DIR = Path(__file__).resolve().parent.parent / "data" / "mosquitto"


def write_login(username, password, directory=LOGIN_DIR):
    """Save the login for the mosquitto clients; the environment to run them with."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    for client in ("mosquitto_sub", "mosquitto_pub"):
        file = directory / client
        file.touch(mode=0o600)
        file.chmod(0o600)
        file.write_text(f"-u {username}\n-P {password}\n")
    return {**os.environ, "XDG_CONFIG_HOME": str(directory)}


class MQTT(Service):
    def __init__(self, host: str, username: str, password: str, protocols = mqtt_protocols):
        super().__init__()
        logger.info("Creating MQTT service (%s@%s)", username, host)
        self.host = host
        self.username = username
        self.env = write_login(username, password)
        self.protocols = protocols
        self.topics = set()
        # Create the listener for state updates
        self.listener = ShellListener(f"")
        
    def start(self):
        # Create the listener for state updates
        if self.topics:
            self.listener.shell_command = f"XDG_CONFIG_HOME={shlex.quote(self.env['XDG_CONFIG_HOME'])} mosquitto_sub -h {self.host} -t {('/# -t '.join(self.topics)+'/#') if self.topics else '#'} -v"
            #logger.info(self.listener.shell_command)
            logger.info(f"Starting MQTT listener for {self.username}@{self.host} with topics: {', '.join(self.topics) if self.topics else '#'}")
            self.listener.start()
        else:
            logger.error("No devices/topics found so no need to start MQTT service")
    

    def device(self, topic: str, protocol: str = None, process_same_value_events = None, retain = False) -> MQTTDevice:
        protocol = self.protocols.get(protocol) if protocol is not None else {"state_suffix": "", "command_suffix": "", "states": [], "commands": []}
        return MQTTDevice(self, topic, protocol, retain=retain, process_same_value_events=process_same_value_events)
        
    def fields(self, topic: str) -> MQTTFields:
        return MQTTFields(self, topic)

    def switch(self, topic: str) -> MQTTSwitch:
        return MQTTSwitch(self, topic)

    def send(self, topic: str, message: str, retain = False):
        logger.debug("Sending MQTT command: topic=%s message=%s", topic, message)
        cmd = ["mosquitto_pub", "-h", self.host, "-t", topic, "-m", str(message)] + (["-r"] if retain else [])
        subprocess.run(cmd, env=self.env, check=True, capture_output=True, text=True)
    
    def stop(self):
        logger.info("Stopping MQTT Listener")
        self.listener.stop()
