"""The MQTT password must never be on a command line (every user can read those in the process list)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from services import mqtt


class Login(unittest.TestCase):
    def test_password_only_in_a_private_file(self):
        with tempfile.TemporaryDirectory() as d:
            login = Path(d) / "mosquitto"
            env = mqtt.write_login("me", "s3cret", login)
            self.assertEqual(env["XDG_CONFIG_HOME"], str(login))
            for client in ("mosquitto_sub", "mosquitto_pub"):
                self.assertEqual((login / client).read_text(), "-u me\n-P s3cret\n")
                self.assertEqual((login / client).stat().st_mode & 0o077, 0)
            with mock.patch.object(mqtt, "write_login", return_value=env), \
                    mock.patch.object(mqtt.subprocess, "run") as run:
                service = mqtt.MQTT("localhost", "me", "s3cret")
                service.send("a/b", 'say "$HOME"', retain=True)
                service.topics.add("a")
                with mock.patch.object(service.listener, "start"):
                    service.start()
            self.assertEqual(run.call_args.args[0],
                             ["mosquitto_pub", "-h", "localhost", "-t", "a/b", "-m", 'say "$HOME"', "-r"])
            self.assertNotIn("s3cret", service.listener.shell_command)


if __name__ == "__main__":
    unittest.main()
