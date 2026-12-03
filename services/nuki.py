#!/usr/bin/python3

import subprocess
from .connector import Connector
from .service import Service
from shell_listener import ShellListener

from logger import get_logger
import threading
import requests
import traceback
import socket
import json
from http.server import HTTPServer, BaseHTTPRequestHandler
try:
    from http.server import ThreadingHTTPServer
except ImportError:
    # Fallback for Python < 3.7
    ThreadingHTTPServer = HTTPServer
from queue import Queue


logger = get_logger(__name__)

class NukiAutoLock(Connector):
    def __init__(self, nuki: 'Nuki', nuki_id: str):
        super().__init__(name=f"NukiAutoLock<{nuki_id}>")  # Initialize with no value
        self.nuki = nuki
        self.nuki_id = nuki_id
    
    def _set_action(self, value: bool) -> None:
        """Set the auto-lock state on Nuki"""
        CNUKI = lambda cmd="": f'curl -sS "https://api.nuki.io/smartlock/{self.nuki_id}{cmd}" -H "Authorization: Bearer {self.nuki.api_key}" -H "Content-Type: application/json"'
        
        # Construct the command based on whether we're enabling or disabling
        if value:
            #Enable autolock, and lock door (if unlocked)
            logger.info("Enable Autolock")
            #cmd = f'output=$({CNUKI()}) && [[ "$output" =~ "\\"advancedConfig\\":(\\{{[^}}]*\\"autoLock\\":([^,]*)[^}}]*\\}})" ]] && adv_conf="${{${{match[1]/$match[2]/true}}/,\\"operationId\\":[^\}},]/}}" && {CNUKI("/advanced/config")} -X POST -d "$adv_conf" && [[ "$output" =~ "\\"state\\":\\{{[^}}]*\\"state\\":([^1])" ]] && {CNUKI("/action")} -X POST -d "{{action: 2}}"'
            cmd = f'output=$({CNUKI()}) && {CNUKI("/advanced/config")} -X POST -d "$(jq -c \'.advancedConfig | .autoLock=true | del(.operationId)\' <<< $output)" && [[ $(jq -c .state.state <<< $output) != 1 ]] && {CNUKI("/action")} -X POST -d "{{action: 2}}"'            
        else:
            #Disable autolock, and Unlock door (if locked)
            logger.info("Disable Autolock")
            #cmd = f'output=$({CNUKI()}) && [[ "$output" =~ "\\"advancedConfig\\":(\\{{[^}}]*\\"autoLock\\":([^,]*)[^}}]*\\}})" ]] && adv_conf="${{${{match[1]/$match[2]/false}}/,\\"operationId\\":[^\}},]/}}" && {CNUKI("/advanced/config")} -X POST -d "$adv_conf" && [[ "$output" =~ "\\"state\\":\\{{[^}}]*\\"state\\":(1)" ]] && {CNUKI("/action")} -X POST -d "{{action: 1}}"'
            cmd = f'output=$({CNUKI()}) && {CNUKI("/advanced/config")} -X POST -d "$(jq -c \'.advancedConfig | .autoLock=false | del(.operationId)\' <<< $output)" && [[ $(jq -c .state.state <<< $output) == 1 ]] && {CNUKI("/action")} -X POST -d "{{action: 1}}"'

        logger.debug("Running Command: %s", self.nuki.reduct(cmd))
        result = subprocess.run(cmd, shell=True, executable='/bin/zsh', capture_output=True, text=True)

class NukiDevice(Connector):
    def __init__(self, nuki: 'Nuki', nuki_id: str):
        super().__init__(name = f"NukiDevice<{nuki_id}>")  # Initialize with no value
        self.nuki = nuki
        self.nuki_id = nuki_id
    
    def _set_action(self, value: bool) -> None:
        """Set the lock state on Nuki - True for unlock, False for lock"""
        CNUKI = lambda cmd="": f'curl -sS "https://api.nuki.io/smartlock/{self.nuki_id}{cmd}" -H "Authorization: Bearer {self.nuki.api_key}" -H "Content-Type: application/json"'
        
        # 1 - unlock, 2 - lock
        # Construct the command based on whether we're locking or unlocking
        logger.info("%s the door (%s)", 'Unlocking' if value else 'Locking', self.nuki_id)
        cmd = f'{CNUKI("/action")} -X POST -d "{{action: {1 if value else 2}}}"'
        
        logger.debug("Running Command: %s", self.nuki.reduct(cmd))
        result = subprocess.run(cmd, shell=True, executable='/bin/zsh', capture_output=True, text=True)

    def autolock(self) -> 'NukiAutoLock':
        """Get a NukiAutoLock instance for this device"""
        return NukiAutoLock(self.nuki, self.nuki_id)


class NukiBridgedDevice(Connector):
    def __init__(self, bridge: 'NukiBridge', nuki_id: str, name = None):
        self.bridge = bridge
        self.nuki_id = nuki_id
        self._name = name
        self._sensor = NukiBridgedSensor(self, name=name)
        super().__init__(name = f"NukiDevice<{self._name or self.nuki_id}>")  # Initialize with no value

    def set_name(self, name):
        self._name = name
        self.name = f"NukiDevice<{self._name or self.nuki_id}>"
        self._sensor.name = f"NukiSensor<{self._name or self.nuki_id}>"

    def get_name(self):
        return self._name

    def sensor(self):
        return self._sensor

    def state(self) -> 'NukiBridgedState':
        """The lock's whole state, as the bridge reports it (for MQTT, like the newer locks)."""
        return self.bridge.state_of(self.nuki_id)

    def action(self) -> 'NukiBridgedAction':
        """Lock actions through the bridge: 1 unlock, 2 lock, 3 unlatch (the Nuki codes)."""
        return NukiBridgedAction(self.bridge, self.nuki_id)


class NukiBridgedState(Connector):
    """{state, doorsensorState, batteryChargeState, batteryCritical, connected} of a bridged lock, from
    the bridge's callbacks and its 5-minute list; connected is False while the bridge doesn't answer."""
    def __init__(self, nuki_id: str):
        super().__init__(name=f"NukiBridgedState<{nuki_id}>")

    def update(self, data: dict) -> None:
        cur = dict(self._value or {})
        cur.update(data)
        self.set(cur, act=False)


class NukiBridgedAction(Connector):
    def __init__(self, bridge: 'NukiBridge', nuki_id: str):
        super().__init__(name=f"NukiBridgedAction<{nuki_id}>", process_same_value_events=True)
        self.bridge = bridge
        self.nuki_id = nuki_id

    def _set_action(self, value) -> None:
        action = str(value).strip()
        if action not in ("1", "2", "3"):
            logger.warning("%s: ignoring action %r", self.name, value)
            return
        threading.Thread(target=self.bridge.lock_action, args=(self.nuki_id, action), daemon=True).start()


class NukiBridgedSensor(Connector):
    def __init__(self, device: NukiBridgedDevice, name = None):
        super().__init__(name = f"NukiSensor<{name or device.nuki_id}>")  # Initialize with no value
        self.device = device


class NukiCallbackHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Nuki bridge callbacks"""
    
    def __init__(self, bridge, *args, **kwargs):
        self.bridge = bridge
        super().__init__(*args, **kwargs)
    
    def do_POST(self):
        """Handle POST requests from the Nuki bridge"""
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data.decode('utf-8'))
            
            logger.info("Received callback from bridge: %s", data)
            
            # Send success response IMMEDIATELY to prevent bridge timeout
            # Process the callback asynchronously after sending response
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"success": True}).encode())
            self.wfile.flush()
            
            # Process callback asynchronously to avoid blocking the HTTP response
            # This prevents the bridge from timing out if processing takes time
            threading.Thread(
                target=self._process_callback,
                args=(data,),
                daemon=True,
                name=f"NukiCallbackProcessor-{data.get('nukiId', 'unknown')}"
            ).start()
            
        except json.JSONDecodeError as e:
            logger.error("Invalid JSON in callback: %s", e)
            self.send_response(400)
            self.end_headers()
        except Exception as e:
            logger.exception("Error handling callback: %s", e)
            # Try to send error response if we haven't sent success yet
            try:
                self.send_response(500)
                self.end_headers()
            except:
                pass
    
    def _process_callback(self, data):
        """Process callback data asynchronously"""
        try:
            self.bridge.update_device_data(data)

        except Exception as e:
            logger.exception("Error processing callback data: %s", e)
    
    def log_message(self, format, *args):
        """Override to use our logger instead of stderr"""
        logger.debug("Nuki callback server: %s", format % args)


class NukiBridge(Connector):
    def __init__(self, nuki: 'Nuki', ip: str, token: str, localport = 18080, listen_for_buttons = False):
        super().__init__(name=f"NukiBridge<{ip}>")  # Initialize with no value
        self._value = True
        self.nuki = nuki
        self.ip = ip
        self.localport = localport
        self.token = token
        self.devices = {}
        self.states = {}        # nuki id -> NukiBridgedState
        self.device_types = {}  # nuki id -> deviceType (the bridge wants it with each action)

        if listen_for_buttons:
            logger.info("Starting Nuki Bridge listener for %s:8080", self.ip)
            self.listener = ShellListener(f"(while true; do curl -sS 'http://{ip}:8080/auth' && echo '' || (echo 'nuki bridge error' >& 2; sleep 5;); sleep 1; done)")
            self.buttonListener = self.listener.filter("(true)")
            self.buttonListener.register(self.on_press)
            self.listener.start()

        
        # Start callback server and register with bridge
        self._start_callback_server()
        
        self.update_data_loop()
    
    def _get_local_ip(self):
        """Get the local IP address on the same network as the bridge"""
        try:
            # Connect to the bridge to determine which interface to use
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                # Connect doesn't actually send data, just determines routing
                s.connect((self.ip, 8080))
                local_ip = s.getsockname()[0]
            finally:
                s.close()
            return local_ip
        except Exception as e:
            logger.warning("Could not determine local IP, using 0.0.0.0: %s", e)
            return "0.0.0.0"
    
    def _start_callback_server(self):
        """Start HTTP server to receive callbacks from the bridge"""
        try:
            local_ip = self._get_local_ip()
            callback_url = f"http://{local_ip}:{self.localport}/nuki"
            
            # Create handler factory that includes bridge reference
            def handler_factory(*args, **kwargs):
                return NukiCallbackHandler(self, *args, **kwargs)
            
            # Create a custom server class with socket timeout
            class TimeoutHTTPServer(ThreadingHTTPServer):
                """HTTP server with socket timeout to prevent hanging connections"""
                def server_bind(self):
                    self.socket.settimeout(30)  # 30 second timeout
                    super().server_bind()
            
            # Start HTTP server in a separate thread
            # Use ThreadingHTTPServer to handle concurrent requests better
            self.http_server = TimeoutHTTPServer((local_ip, self.localport), handler_factory)
            self.http_server_thread = threading.Thread(
                target=self.http_server.serve_forever,
                daemon=True,
                name=f"NukiCallbackServer-{self.ip}"
            )
            self.http_server_thread.start()
            
            logger.info("Started callback server on %s:%d", local_ip, self.localport)
            
            # Register callback with bridge
            self._register_callback(callback_url)
            
        except Exception as e:
            logger.exception("Failed to start callback server: %s", e)
    
    def _register_callback(self, callback_url):
        """Register callback URL with the Nuki bridge if not already registered"""
        try:
            # First, check existing callbacks using /callback/list endpoint
            list_url = f"http://{self.ip}:8080/callback/list"
            params = {"token": self.token}
            
            response = requests.get(list_url, params=params, timeout=5)
            response.raise_for_status()
            result = response.json()
            
            # Check if callback is already registered
            callbacks = result.get("callbacks", [])
            for callback in callbacks:
                if callback.get("url") == callback_url:
                    logger.info("Callback URL already registered: %s (id: %s)", callback_url, callback.get("id"))
                    return
            
            # Callback not found, register it
            register_url = f"http://{self.ip}:8080/callback/add"
            params = {
                "url": callback_url,
                "token": self.token
            }
            
            response = requests.get(register_url, params=params, timeout=5)
            response.raise_for_status()
            result = response.json()
            
            if result.get("success"):
                logger.info("Successfully registered callback URL: %s", callback_url)
            else:
                logger.warning("Failed to register callback: %s", result.get("message", "Unknown error"))
                
        except Exception as e:
            logger.exception("Failed to register callback with bridge: %s", e) 

    def update_data_loop(self):
        logger.info(f"Updating data for {self.name}")
        try:
            # logger.info(f"doorsensorState")
            response = requests.get(f"http://{self.ip}:8080/list?token={self.token}", timeout=5)
            response.raise_for_status()
            data = response.json()
            for d in data:
                self.update_device_data(d)

        except Exception as e:
            logger.exception(f"Exception in update_data_loop: {e}")
            for st in self.states.values():
                st.update({"connected": False})
        finally:
            # schedule next call after 5 minutes
            threading.Timer(5*60, self.update_data_loop).start()            
        
    
    def device(self, nuki_id: str, name = None) -> NukiBridgedDevice:
        nuki_id = str(nuki_id)
        if nuki_id in self.devices and name is None:
            name = self.devices[nuki_id][0].get_name()
        device = NukiBridgedDevice(self, nuki_id, name)

        if nuki_id not in self.devices: 
            self.devices[nuki_id] = []
        else:
            # logger.warning(f"Device {nuki_id} already exists, copying data from existing device {self.devices[nuki_id][0].get_name()}")
            device.set(self.devices[nuki_id][0].get(), act=False)
            device._sensor.set(self.devices[nuki_id][0]._sensor.get(), act=False)

        self.devices[nuki_id].append(device)
        return device
    
    def state_of(self, nuki_id) -> NukiBridgedState:
        nuki_id = str(nuki_id)
        if nuki_id not in self.states:
            self.states[nuki_id] = NukiBridgedState(nuki_id)
            # bindings are made after the bridge's first list: read it again once they're in place
            threading.Timer(3, self.refresh_once).start()
        return self.states[nuki_id]

    def refresh_once(self) -> None:
        try:
            r = requests.get(f"http://{self.ip}:8080/list", params={"token": self.token}, timeout=10)
            r.raise_for_status()
            for d in r.json():
                self.update_device_data(d)
        except Exception as e:
            logger.error("Nuki bridge list failed: %s", str(e).replace(self.token, "<token>"))
            for st in self.states.values():
                st.update({"connected": False})

    def lock_action(self, nuki_id: str, action: str) -> None:
        """Ask the bridge to lock/unlock; the new state comes back through its callback."""
        params = {"nukiId": nuki_id, "action": action, "nowait": 1, "token": self.token}
        if nuki_id in self.device_types:
            params["deviceType"] = self.device_types[nuki_id]
        try:
            r = requests.get(f"http://{self.ip}:8080/lockAction", params=params, timeout=30)
            r.raise_for_status()
            logger.info("Nuki %s: action %s sent through the bridge: %s", nuki_id, action, r.json())
        except Exception as e:
            logger.error("Nuki %s: action %s failed: %s", nuki_id, action, str(e).replace(self.token, "<token>"))

    def update_device_data(self, data: dict):
        nuki_id = str(data.get("nukiId"))
        if data.get("deviceType") is not None:
            self.device_types[nuki_id] = data["deviceType"]
        if nuki_id in self.states:
            last = {**(data.get("lastKnownState") or {}), **{k: v for k, v in data.items() if k != "lastKnownState"}}
            self.states[nuki_id].update({"connected": True, **{k: last[k] for k in
                ("state", "doorsensorState", "batteryChargeState", "batteryCritical") if k in last}})
        lock_state = data.get("state", data.get("lastKnownState", {}).get("state"))
        door_sensor_state = data.get("doorsensorState", data.get("lastKnownState", {}).get("doorsensorState"))
        name = data.get("name")

        if nuki_id not in self.devices: 
            #create a device cache for this nuki_id
            self.device(nuki_id, name)

        for device in self.devices[nuki_id]:
            device.set_name(name)
            # Update device state: state 1 = locked, state 3 = unlocked
            # We map: locked (1) -> False, unlocked (3) -> True
            device.set(lock_state != 1) # state != 1 means unlocked (True)
            # Update door sensor state if available
            # doorsensorState 2 = closed, 3 = opened
            # We map: closed (2) -> False, opened (3) -> True
            if door_sensor_state is not None:
                device._sensor.set(door_sensor_state != 2)
    
    def on_press(self, line, match):
        self.notify_set()
        # threading.Timer(5, lambda: self.set(False)).start()
        
        
class Nuki(Service):
    def __init__(self, api_key: str, token: str, listen_for_buttons = False, bridge_ip=None):
        logger.info(f"Nuki service created {api_key=} {token=}")
        super().__init__()
        self.api_key = api_key
        self.token = token
        self.bridges = {}
        self.default_bridge_ip = bridge_ip
        self.listen_for_buttons = listen_for_buttons

    
    def CMD(self,cmd=""):
        return 

    def device(self, nuki_id: str) -> NukiDevice:
        return NukiDevice(self,nuki_id)

    def bridge(self,bridge_ip=None):
        if bridge_ip is None:
            bridge_ip = self.default_bridge_ip
        if bridge_ip not in self.bridges:
            self.bridges[bridge_ip] = NukiBridge(self, bridge_ip, self.token, listen_for_buttons=self.listen_for_buttons)
        return self.bridges[bridge_ip]

    def reduct(self,x):
        return x.replace(self.api_key,"<API_KEY>")
