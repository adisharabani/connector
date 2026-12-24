#!/usr/bin/python3

import sys
import time
import threading
import socket
import re

from typing import List, Optional

from .connector import Connector
from .service import Service
from logger import get_logger

# Get logger for this module
logger = get_logger(__name__)

class LutronConnector(Connector):
    """Base class for Lutron-specific connectors that need to process events."""
    
    def process_event(self, line: str) -> None:
        pass

    def safely_process_event(self, line: str) -> bool:
        try:
            return self.process_event(line)
        except Exception as e:
            import traceback
            logger.error(f"Error processing event in {self.name}: {str(e)}\n{traceback.format_exc()}")
            return False


class LutronDevice(LutronConnector):
    def __init__(self, lutron: 'Lutron', device_id: int):
        super().__init__(name=f"LutronDevice<{device_id}>")  # Initialize with no value
        self.lutron = lutron
        self.device_id = device_id
        self.lutron.register_handler(self)
    
    def _set_action(self, value: float) -> None:
        """Override _set_action to send Lutron command when value changes"""
        # Convert from our 0-1 range to Lutron's 0-100 range
        self.lutron.send_command(f"#OUTPUT,{self.device_id},1,{(value * 100):.2f}")

    def process_event(self, line: str) -> None:
        """Process OUTPUT events for this device."""
        # OUTPUT event: ~OUTPUT,device_id,1,value
        if m := re.match(rf"~OUTPUT,{self.device_id},1,(\d+)", line):
            value = int(m.group(1))
            self.set(value / 100.0, act=False)
            return True

class LutronSysvar(LutronConnector):
    """A Lutron integration variable (e.g. 310 = Disable Auto Lock).

    A processor restart (e.g. after a programming transfer) puts every variable back to its default
    without an event: it drops our connection first. So on reconnecting we ask again, and if we were
    away for at most RESTORE_GAP seconds and the variable now reads differently, we write our value
    back instead of taking the reset (nothing bound to it acts). After a longer outage we take the
    new value as real. lutron-mqtt does the same for the variables it follows; both writing the same
    value back is harmless. On Connector's own start nothing is asked (binding a first value would act)."""
    RESTORE_GAP = 15 * 60
    RESTORE_WINDOW = 60

    def __init__(self, lutron: 'Lutron', sysvar_id: int):
        super().__init__(name=f"LutronSysvar<{sysvar_id}>")  # Initialize with no value
        self.lutron = lutron
        self.sysvar_id = sysvar_id
        self._restore_until = 0.0
        self.lutron.register_handler(self)
    
    def _set_action(self, value: int) -> None:
        """Override _set_action to send Lutron command when value changes"""
        self.lutron.send_command(f"#SYSVAR,{self.sysvar_id},1,{value}")

    def on_connect(self) -> None:
        if self._value is None:
            return
        gap = self.lutron.offline_seconds()
        self._restore_until = time.monotonic() + self.RESTORE_WINDOW if gap is not None and gap <= self.RESTORE_GAP else 0.0
        self.lutron.send_command(f"?SYSVAR,{self.sysvar_id},1")
      
    def process_event(self, line: str) -> None:
        """Process SYSVAR events for this sysvar."""
        # SYSVAR event: ~SYSVAR,sysvar_id,1,value
        if m := re.match(rf"~SYSVAR,{self.sysvar_id},1,(\d+)", line):
            value = int(m.group(1))
            if self._restore_until:
                restore, self._restore_until = time.monotonic() <= self._restore_until, 0.0
                if restore and self._value is not None and value != self._value:
                    logger.warning("%s reads %s after Lutron reconnected (was %s): restoring it", self.name, value, self._value)
                    self.lutron.send_command(f"#SYSVAR,{self.sysvar_id},1,{self._value}")
                    return True
            self.set(value, act=False)
            return True

class LutronKeypad(LutronConnector):
    def __init__(self, lutron: 'Lutron', keypad_id: int, button_id: int, click_type=3):
        # Click types: 3=press, 4=release, 5=long press, 6=double press
        super().__init__(name=f"LutronKeypad<{keypad_id}, {button_id}, {click_type}>")  # Initialize with no value
        self.lutron = lutron
        self.keypad_id = keypad_id
        self.button_id = button_id
        self.click_type = click_type
        self._value = False

        self.lutron.register_handler(self)
        
    def _set_action(self, value: bool) -> None:
        """Override _set_action to send Lutron command when value changes"""
        if value:  # Only send command on press (True)
            cmd = f"#DEVICE,{self.keypad_id},{self.button_id},{self.click_type}"
            logger.debug("Running command: %s", cmd)
            self.lutron.send_command(cmd)
            self._value = False

    def process_event(self, line: str) -> None:
        """Process DEVICE events for this keypad button."""
        # DEVICE event: ~DEVICE,keypad_id,button_id,event_type
        if m := re.match(rf"~DEVICE,{self.keypad_id},{self.button_id},{self.click_type}", line):
            self.set(True, act=False)
            return True

class ToggleCommand(LutronConnector):
    def __init__(self,lutron,cmd_on=None, cmd_off=None):
        super().__init__(name=f"ToggleCommand<{cmd_on}, {cmd_off}>")  # Initialize with no value
        self.cmd_on = cmd_on
        self.cmd_off = cmd_off
        self.lutron=lutron

    def _set_action(self, value):
        cmd = self.cmd_on if value else self.cmd_off
        if cmd is not None:
            self.lutron.send_command(cmd)

class LutronPattern(LutronConnector):
    def __init__(self, lutron: 'Lutron', pattern: str):
        super().__init__(name=f"LutronPattern<{pattern}>")  # Initialize with no value
        self.lutron = lutron
        self.pattern = pattern
        self.name = f"LutronPattern<{pattern}>"
        self.lutron.register_handler(self)
          
    def process_event(self, line: str) -> None:
        """Process Lutron events for this pattern."""
        # SYSVAR event: ~SYSVAR,sysvar_id,1,value
        if m := re.match(self.pattern, line):
            value = m.groups()[0] if m.groups() else m.string
            self.set(value, act=False)
            return True
        
class LutronPulse(LutronConnector):
    """Momentary output: any set() switches the output on, then off again after `seconds`.

    Used for the gate door (device 329). Homebridge also re-locks it after 5 s (offtimer); doing it
    here as well means the gate never stays unlocked if Homebridge is down."""
    def __init__(self, lutron: 'Lutron', device_id: int, seconds: float = 5):
        super().__init__(name=f"LutronPulse<{device_id}, {seconds}s>", process_same_value_events=True)
        self.lutron = lutron
        self.device_id = device_id
        self.seconds = seconds
        self._timer: Optional[threading.Timer] = None

    def _set_action(self, value) -> None:
        logger.info("Pulsing Lutron device %s for %ss", self.device_id, self.seconds)
        if self._timer:
            self._timer.cancel()
        self.lutron.send_command(f"#OUTPUT,{self.device_id},1,100")
        self._timer = threading.Timer(self.seconds, self._off)
        self._timer.daemon = True
        self._timer.start()

    def _off(self) -> None:
        self._timer = None
        try:
            self.lutron.send_command(f"#OUTPUT,{self.device_id},1,0")
        except Exception as e:
            logger.error("Could not switch Lutron device %s off again: %s", self.device_id, e)


class LutronKeypadSwitch(LutronConnector):
    """A keypad button that toggles something, with its LED showing the state (e.g. 'Keep Gate
    Unlocked'). set(True/False) presses the button only if the LED isn't already in that state;
    the value follows the LED (~DEVICE,<keypad>,<led>,9,<0|1>)."""
    def __init__(self, lutron: 'Lutron', keypad_id: int, button_id: int, led_id: int):
        super().__init__(name=f"LutronKeypadSwitch<{keypad_id}, {button_id}, led {led_id}>")
        self.lutron = lutron
        self.keypad_id = keypad_id
        self.button_id = button_id
        self.led_id = led_id
        self.lutron.register_handler(self)

    def _set_action(self, value) -> None:
        logger.info("Pressing keypad %s button %s to turn %s", self.keypad_id, self.button_id, "on" if value else "off")
        self.lutron.send_command(f"#DEVICE,{self.keypad_id},{self.button_id},3")
        self.lutron.send_command(f"#DEVICE,{self.keypad_id},{self.button_id},4")

    def on_connect(self) -> None:
        # ask for the LED's current state; the answer comes back as a normal LED event
        self.lutron.send_command(f"?DEVICE,{self.keypad_id},{self.led_id},9")

    def process_event(self, line: str) -> None:
        if m := re.match(rf"~DEVICE,{self.keypad_id},{self.led_id},9,(\d)", line):
            self.set(m.group(1) == "1", act=False)
            return True


class LutronSwitch(LutronConnector):
    """An on/off output (e.g. a floor-heating outlet). Its value is always what the repeater last
    reported (asked again on every connect): set() only sends the command, and the change comes back
    as an ~OUTPUT event, so whatever is bound to it sees the real state, never just a request."""
    def __init__(self, lutron: 'Lutron', device_id: int):
        super().__init__(name=f"LutronSwitch<{device_id}>")
        self.lutron = lutron
        self.device_id = device_id
        self.lutron.register_handler(self)

    def set(self, value, act=True) -> bool:
        if not act:
            return super().set(value, act=False)
        on = value in (True, 1, "true", "1", "on")
        logger.info("Turning output %s %s", self.device_id, "on" if on else "off")
        self.lutron.send_command(f"#OUTPUT,{self.device_id},1,{100 if on else 0}")
        return True

    def on_connect(self) -> None:
        self.lutron.send_command(f"?OUTPUT,{self.device_id},1")

    def process_event(self, line: str) -> None:
        if m := re.match(rf"~OUTPUT,{self.device_id},1,([\d.]+)", line):
            super().set(float(m.group(1)) > 0, act=False)
            return True


class Lutron(Service):
    def __init__(self, host: str, port: int, username: str, password: str):
        """Initialize a Lutron connection."""
        logger.info("Creating Lutron service (%s@%s:%s)", username, host, port)
        super().__init__()
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.sock: Optional[socket.socket] = None
        
        # Single list of all handlers
        self._handlers: List[LutronConnector] = []
        self._down_since: Optional[float] = None   # when the connection was lost (monotonic)
        self._offline: Optional[float] = None      # how long the last outage lasted, while reconnecting


    def start(self):
        logger.info(f"Starting Lutron listener for {self.username}@{self.host}:{self.port}")
        # Connect and start listening
        self.connect()
        self._start_listener()

    def connect(self) -> bool:
        """Establish connection to the Lutron system."""
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.connect((self.host, self.port))
            self.sock.settimeout(60*10)  # 10 minutes timeout
            
            # Handle authentication
            self._read_prompt()  # Username prompt
            self.send_command(self.username, secret=True)
            self._read_prompt()  # Password prompt
            self.send_command(self.password,secret=True)
            self._read_prompt()  # Login success
            
            # Enable monitoring for sysvars
            self.send_command("#MONITORING,10,1")
            self._offline = None if self._down_since is None else time.monotonic() - self._down_since
            self._down_since = None
            for handler in self._handlers:
                if hasattr(handler, "on_connect"):
                    handler.on_connect()
            return True
        except Exception as e:
            logger.error("Failed to connect: %s", e)
            self.connection_lost()
            return False

    def connection_lost(self) -> None:
        if self._down_since is None:
            self._down_since = time.monotonic()

    def offline_seconds(self) -> Optional[float]:
        """How long the outage before the current connection lasted (None: none, e.g. at start)."""
        return self._offline
    
    def _read_prompt(self) -> str:
        """Read and return server prompt."""
        try:
            data = self.sock.recv(1024).decode('utf-8')
            if data:
                logger.debug("Server prompt: %s", data.strip())
        except Exception as e:
            logger.error("Error reading prompt: %s", e)
    
    def send_command(self, cmd: str, secret = False) -> None:
        """Send a command to the Lutron system."""
        if not secret: logger.debug("Running command: %s", cmd)
        if not self.sock:
            raise ConnectionError("Not connected to Lutron system")
        self.sock.send(f"{cmd}\r\n".encode())
    
    def _start_listener(self):
        """Start the listener thread for processing events."""
        self.running = True
        self.thread = threading.Thread(target=self._listen_loop)
        self.thread.daemon = True
        self.thread.start()
    
    def _listen_loop(self):
        """Main listening loop that processes incoming events."""
        while self.running:
            try:
                data = self.sock.recv(1024).decode('utf-8')
                if not data:
                    logger.warning("Connection closed by server. Reconnecting...")
                    self.connection_lost()
                    time.sleep(5)
                    self.connect()
                    continue
                
                for line in data.strip().split("\r\n"):
                    self._process_event(line)
                    
            except socket.timeout:
                continue
            except Exception as e:
                logger.error("Error in listen loop: %s", e)
                self.connection_lost()
                time.sleep(5)
                self.connect()
    
    def register_handler(self, handler: LutronConnector):
        """Register a handler for Lutron events."""
        self._handlers.append(handler)

    def _process_event(self, line: str):
        """Process a single event line by passing it to all handlers."""
        # logger.debug("Processing Line: %s", line)

        # Pass the event to all handlers - they'll decide if they want to handle it
        had_positive_handler = False
        if any([handler.safely_process_event(line) is not None for handler in self._handlers]):
            logger.debug("Processed Line: %s", line)
            return True
    
    def device(self, device_id: int) -> LutronDevice:
        """Create and return a new LutronDevice instance for the given device ID."""
        return LutronDevice(self, device_id)
    
    def sysvar(self, sysvar_id: int) -> LutronSysvar:
        """Create and return a new LutronSysvar instance for the given sysvar ID."""
        return LutronSysvar(self, sysvar_id)
    
    def keypad(self, keypad_id: int, button_id: int) -> LutronKeypad:
        """Create and return a new LutronKeypad instance for the given keypad and button IDs."""
        return LutronKeypad(self, keypad_id, button_id)
    
    def pulse(self, device_id: int, seconds: float = 5) -> LutronPulse:
        return LutronPulse(self, device_id, seconds)

    def keypad_switch(self, keypad_id: int, button_id: int, led_id: int) -> LutronKeypadSwitch:
        return LutronKeypadSwitch(self, keypad_id, button_id, led_id)

    def switch(self, device_id: int) -> LutronSwitch:
        return LutronSwitch(self, device_id)

    def toggle(self,cmd_on,cmd_off):
        return ToggleCommand(self,cmd_on,cmd_off)

    def keypad(self, id: int, button: int, action: int = 1):
        return self.toggle(f'#DEVICE,{id},{button},9,{action}', f'#DEVICE,{id},{button},9,0')
    
    def pattern(self, pattern: str):
        return LutronPattern(self, pattern)

    def stop(self):
        """Stop the listener and clean up resources."""
        self.running = False
        if self.sock:
            self.sock.close()
