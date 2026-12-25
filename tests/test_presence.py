"""UserPresense's going-out rule, on readings shaped like recorded ones (25 Dec 2026).
Run: /opt/connector/bin/python -m unittest discover tests"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import mqtt as presence


class FakeListener:
    def filter(self, *args, **kwargs):
        return self

    def register(self, callback):
        pass


class FakeMQTT:
    def __init__(self):
        self.topics = set()
        self.listener = FakeListener()

    def send(self, **kwargs):
        pass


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
