"""UserPresense's going-out rule, on readings shaped like recorded ones (25 Dec 2026).
Run: /opt/connector/bin/python -m unittest discover tests"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import mqtt as presence
from shell_listener import FilterAnalyzer


class FakeListener:
    def filter(self, *args, **kwargs):
        return self

    def register(self, callback):
        pass


class FakeMQTT:
    def __init__(self):
        self.topics = set()
        self.listener = FakeListener()
        self.sent = []

    def send(self, topic, message, retain=False):
        self.sent.append((topic, message, retain))


class GoingOut(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        patcher = mock.patch.object(presence.time, "monotonic", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def person(self, **settings):
        return presence.UserPresense(FakeMQTT(), "roni", "entrance", "doorman", outside_distance=2.5, **settings)

    def hear(self, person, room, distance, after=1, name="Roni"):
        self.now += after
        person.parse_esp32_message(room, json.dumps({"name": name, "distance": distance}))

    def at_home(self, **settings):
        person = self.person(**settings)
        self.hear(person, "entrance", 6.0)
        self.assertEqual(person.inside.get(), 1)
        return person

    def test_room_near_the_gate_is_not_going_out(self):
        # Roni's room, 12:04: far from the entrance, then single close readings at the gate
        person = self.at_home(exit_entrance_distance=2.5, exit_entrance_window=300)
        for distance in (2.9, 2.46, 2.8, 2.20):
            self.hear(person, "doorman", distance)
        self.assertEqual(person.inside.get(), 1)
        self.assertFalse(person.outside.get())

    def test_one_close_reading_after_passing_the_entrance_is_going_out(self):
        # Adi, 24 Dec 13:32: past the entrance, then a single reading under the line at the gate
        person = self.at_home(exit_entrance_distance=2.5, exit_entrance_window=300)
        self.hear(person, "entrance", 1.2)
        self.hear(person, "doorman", 2.43, after=40)
        self.assertEqual(person.inside.get(), 0)
        self.assertEqual(person.outside.get(), 1)

    def test_entrance_sighting_expires(self):
        person = self.at_home(exit_entrance_distance=2.5, exit_entrance_window=300)
        self.hear(person, "entrance", 1.2)
        self.hear(person, "doorman", 2.2, after=301)
        self.assertEqual(person.inside.get(), 1)

    def test_another_device_near_the_entrance_does_not_count(self):
        person = self.at_home(exit_entrance_distance=2.5, exit_entrance_window=300)
        self.hear(person, "entrance", 1.2, name="Roni watch")
        self.hear(person, "doorman", 2.2)
        self.assertEqual(person.inside.get(), 1)

    def test_without_the_setting_the_gate_distance_alone_decides(self):
        person = self.at_home()
        self.hear(person, "doorman", 2.2)
        self.assertEqual(person.inside.get(), 0)

    def test_away_person_at_the_gate_is_outside_and_comes_home(self):
        person = self.person(exit_entrance_distance=2.5, exit_entrance_window=300)
        self.hear(person, "doorman", 6.0)
        self.assertEqual(person.outside.get(), 1)
        self.hear(person, "entrance", 7.7)
        self.assertEqual(person.inside.get(), 1)


class GuestDoor(unittest.TestCase):
    """Leaving straight from the guest room: never near the entrance sensor."""
    DOOR = "nuki/774589685/doorsensorState"

    def setUp(self):
        self.now = 1000.0
        for patcher in (mock.patch.object(presence.time, "monotonic", lambda: self.now),
                        mock.patch.object(presence.threading, "Timer")):
            patcher.start()
            self.addCleanup(patcher.stop)
        broker = FakeMQTT()
        broker.listener = self.listener = RecordingListener()
        self.sensors = presence.ESPresense(broker, "entrance", "doorman", outside_reset_time=None, outside_distance=2.5,
                                           exit_entrance_distance=3, exit_entrance_window=300,
                                           exit_doors=[{"topic": self.DOOR, "open": 3}])
        self.assertIn(self.DOOR, broker.topics)
        self.hear("entrance", 8.0)

    def hear(self, room, distance, after=1):
        self.now += after
        self.sensors.device("adi").parse_esp32_message(room, json.dumps({"name": "Adi", "distance": distance}))

    def door(self, state, after=1):
        self.now += after
        self.listener.line(f"{self.DOOR} {state}")

    def home(self):
        return self.sensors.device("adi").inside.get() == 1

    def test_out_by_the_guest_door(self):
        self.door(2)
        self.door(3)
        self.assertTrue(self.home())            # the door alone is nothing: airing the room
        self.hear("doorman", 5.0, after=20)
        self.assertTrue(self.home())
        self.hear("doorman", 2.3)
        self.assertFalse(self.home())
        self.assertEqual(self.sensors.device("adi").outside.get(), 1)

    def test_not_without_the_door_or_long_after(self):
        self.door(2)
        self.hear("doorman", 2.3)
        self.assertTrue(self.home())
        self.door(3)
        self.hear("doorman", 2.3, after=301)
        self.assertTrue(self.home())

    def test_how_it_stands_at_the_start_or_repeated_is_not_opening(self):
        self.door(3)                            # retained: it stood open
        self.hear("doorman", 2.3)
        self.assertTrue(self.home())
        self.door(2)
        self.door(3)
        self.door(3, after=299)                 # said again: still the same opening
        self.hear("doorman", 2.3, after=10)
        self.assertTrue(self.home())


class RecordingListener:
    """The real filters, on lines the test sends."""
    def __init__(self):
        self.filters = []

    def filter(self, pattern, log=True):
        real = FilterAnalyzer(self, pattern, log)
        return real

    def register(self, callback):
        self.filters.append(callback)

    def line(self, text):
        for callback in list(self.filters):
            callback(text, text)


class FakeTimer:
    """threading.Timer that fires when the test says so."""
    waiting = []

    def __init__(self, seconds, action):
        self.seconds, self.action = seconds, action

    def start(self):
        self.waiting.append(self)

    def cancel(self):
        if self in self.waiting:
            self.waiting.remove(self)


class CloseBy(GoingOut):
    """GoingOut's tests hold with closeby on, too: it changes nothing about inside / outside."""
    def setUp(self):
        super().setUp()
        FakeTimer.waiting = []
        patcher = mock.patch.object(presence.threading, "Timer", FakeTimer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def person(self, **settings):
        self.mqtt = FakeMQTT()
        return presence.UserPresense(self.mqtt, "roni", "entrance", "doorman", outside_distance=2.5,
                                     closeby_distance=3, closeby_hold=10, **settings)

    def published(self, where):
        return [m for t, m, retain in self.mqtt.sent if t == f"presense/roni/{where}/closeby" and retain]

    def fire(self, after):
        self.now += after
        timer = FakeTimer.waiting.pop(0)
        timer.action()

    def test_starts_false_over_what_was_retained(self):
        self.person()
        self.assertEqual((self.published("inside"), self.published("outside")), (["false"], ["false"]))

    def test_near_the_gate_while_home_is_not_closeby(self):
        person = self.at_home(exit_entrance_distance=3, exit_entrance_window=300)
        self.hear(person, "doorman", 2.2)
        self.assertEqual(self.published("outside"), ["false"])

    def test_coming_home(self):
        person = self.person(exit_entrance_distance=3, exit_entrance_window=300)
        self.hear(person, "doorman", 6.0)
        self.assertEqual(self.published("outside"), ["false"])
        self.hear(person, "doorman", 2.9)
        self.assertEqual(self.published("outside"), ["false", "true"])
        self.hear(person, "entrance", 7.0)
        self.assertEqual(self.published("inside"), ["false"])
        self.hear(person, "entrance", 2.0)
        self.assertEqual(self.published("inside"), ["false", "true"])
        person.outside.set(0)
        self.assertEqual(self.published("outside"), ["false", "true", "false"])

    def test_going_out_moves_it_from_inside_to_outside(self):
        person = self.at_home(exit_entrance_distance=3, exit_entrance_window=300)
        self.hear(person, "entrance", 2.8)
        self.hear(person, "doorman", 2.4)
        self.assertEqual(self.published("inside"), ["false", "true", "false"])
        self.assertEqual(self.published("outside"), ["false", "true"])

    def test_off_only_after_no_close_reading_for_the_hold(self):
        person = self.at_home()
        self.hear(person, "entrance", 1.0)
        self.hear(person, "entrance", 5.0, after=4)
        self.hear(person, "entrance", 1.0, after=4)
        self.fire(after=2)                       # 10 s after the first, 2 s after the last
        self.assertEqual(self.published("inside")[-1], "true")
        self.fire(after=8)
        self.assertEqual(self.published("inside"), ["false", "true", "false"])
        self.assertEqual(person.inside.get(), 1)

    def test_a_failed_publish_does_not_disturb_the_gate(self):
        person = self.person(exit_entrance_distance=3, exit_entrance_window=300)
        send = self.mqtt.send

        def broken(topic, message, retain=False):
            if topic.endswith("/closeby"):
                raise OSError("no broker")
            send(topic=topic, message=message, retain=retain)
        self.mqtt.send = broken
        self.hear(person, "doorman", 2.0)
        self.assertEqual(person.outside.get(), 1)


class OutsideEnds(CloseBy):
    """Outside is over outside_reset_time after the last reading that counts – at home, one that's going out."""
    def person(self, **settings):
        return super().person(outside_reset_time=10, **settings)

    def tick(self, seconds):
        """Time passes; the timers that are due fire."""
        for _ in range(seconds):
            self.now += 1
            for timer in [t for t in FakeTimer.waiting if self.now >= t.at]:
                timer.cancel()
                timer.action()

    def setUp(self):
        super().setUp()
        test = self
        start = FakeTimer.start

        def timed(timer):
            timer.at = test.now + timer.seconds
            start(timer)
        patcher = mock.patch.object(FakeTimer, "start", timed)
        patcher.start()
        self.addCleanup(patcher.stop)

    def coming_home(self):
        person = self.person(exit_entrance_distance=3, exit_entrance_window=300)
        self.hear(person, "doorman", 6.0)
        self.hear(person, "entrance", 7.0)
        self.assertEqual((person.inside.get(), person.outside.get()), (1, 1))
        return person

    def test_the_gate_sensor_still_hearing_them_indoors_does_not_keep_it_on(self):
        # Roni, 26 Dec 16:02: home, and the doorman went on hearing her from her room for 84 s
        person = self.coming_home()
        for distance in (5.8, 3.6, 5.1):
            self.tick(2)
            self.hear(person, "doorman", distance)
        self.hear(person, "doorman", 2.3, after=0)       # close, but she never passed the entrance
        self.tick(4)
        self.assertEqual((person.inside.get(), person.outside.get()), (1, 0))

    def test_straight_back_out_keeps_it_on(self):
        person = self.coming_home()
        self.hear(person, "entrance", 1.5)
        self.hear(person, "doorman", 2.0, after=5)
        self.assertEqual((person.inside.get(), person.outside.get()), (0, 1))
        for _ in range(4):
            self.tick(6)
            self.hear(person, "doorman", 7.0)
        self.assertEqual(person.outside.get(), 1)
        self.tick(11)
        self.assertEqual(person.outside.get(), 0)


class Groups(unittest.TestCase):
    def test_only_those_listed_count(self):
        with mock.patch.object(presence.threading, "Timer"):
            sensors = presence.ESPresense(FakeMQTT(), "entrance", "doorman", outside_reset_time=None,
                                          groups={"gate": ["Adi", "friend:myca"], "nobody": []})
        sensors.anybody_updates_enabled = True
        gate = []
        sensors.group("gate").outside.on_set(gate.append)
        for friend in ("friend:vicky", "friend:adi", "friend:mycat", "adina"):
            sensors.device(friend).outside.set(1)
        self.assertEqual(sensors.anybody.outside.get(), 1)
        self.assertNotIn(1, gate)
        for listed in ("adi:watch", "adi", "friend:myca"):
            sensors.device(listed).outside.set(1)
            self.assertEqual(gate[-1], 1)
            sensors.device(listed).outside.set(0)
            self.assertEqual(gate[-1], 0)
        self.assertEqual(sensors.group("nobody").outside.get(), 0)

    def test_people_get_closeby_groups_and_anybody_do_not(self):
        broker = FakeMQTT()
        with mock.patch.object(presence.threading, "Timer"):
            sensors = presence.ESPresense(broker, "entrance", "doorman", outside_reset_time=None, closeby_distance=3,
                                          groups={"family": ["adi"]}, publish_groups=["family"])
        sensors.device("adi")
        self.assertEqual(sorted(t for t, _, _ in broker.sent if t.endswith("/closeby")),
                         ["presense/adi/inside/closeby", "presense/adi/outside/closeby"])

    def test_guests_on_the_wifi_count_for_anybody_only(self):
        with mock.patch.object(presence.threading, "Timer"):
            sensors = presence.ESPresense(FakeMQTT(), "entrance", "doorman", outside_reset_time=None, also_home="jarvis/x",
                                          groups={"family": ["adi"]}, publish_groups=["family"])
        sensors.anybody_updates_enabled = True
        family = sensors.group("family").inside
        self.assertEqual(family.topic, "presense/family/inside")
        sensors._on_others_home("", "true")
        self.assertEqual((sensors.anybody.inside.get(), family.get()), (1, 0))
        # what it publishes about the group comes back: not a person called "family"
        sensors._on_presense_init("", {"name": "family", "location": "inside", "state": "true"})
        self.assertNotIn("family", sensors.sensors)
        sensors.device("adi").inside.set(1)
        sensors._on_others_home("", "false")
        self.assertEqual((sensors.anybody.inside.get(), family.get()), (1, 1))
        sensors.device("adi").inside.set(0)
        self.assertEqual((sensors.anybody.inside.get(), family.get()), (0, 0))


if __name__ == "__main__":
    unittest.main()
