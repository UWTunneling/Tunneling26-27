#!/usr/bin/env python3
"""Integration tests for the IO timeout interlock in the operator.

Note: If a critical sensor stops sending readings for IO_TIMEOUT_S seconds,
the operator sends a Software Stop and blocks Start.

Run from the project root:
    python3 tests/test_io_timeout.py
"""

import socket
import sys
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "operator"))

import protocol
import send_messages_gui as gui


# ---------------------------------------------------------------------------
# Mock machine
# ---------------------------------------------------------------------------

# Pretends to be the tunnel machine so the operator has something to talk to.
class MockMachine:

    # Opens the line and waits for the operator to connect.
    def __init__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.conn = None
        self.received = b""
        self.running = True
        threading.Thread(target=self._run, daemon=True).start()

    # Runs in the background: pings to stay alive and records what the operator sends.
    def _run(self):
        try:
            self.conn, _ = self.server.accept()
        except OSError:
            return
        self.conn.settimeout(0.1)
        last_ping = 0
        while self.running:
            if time.time() - last_ping > 0.5:
                self.send(protocol.build_ping())
                last_ping = time.time()
            try:
                data = self.conn.recv(4096)
                if data:
                    self.received += data
            except socket.timeout:
                pass
            except OSError:
                break

    # Sends a message (like a sensor reading) to the operator.
    def send(self, data: bytes):
        try:
            self.conn.sendall(data)
        except (OSError, AttributeError):
            pass

    # Checks if the operator sent us this message (like a Stop).
    def got(self, message: bytes) -> bool:
        return message in self.received

    # Hangs up when the test is done.
    def close(self):
        self.running = False
        for s in (self.conn, self.server):
            if s:
                s.close()


# ---------------------------------------------------------------------------
# IO timeout interlock tests
# ---------------------------------------------------------------------------

class TestIOTimeoutInterlock(unittest.TestCase):

    # Runs before every test: shortens the timeout and connects the operator to the mock machine.
    def setUp(self):
        self.real_timeout = gui.IO_TIMEOUT_S
        gui.IO_TIMEOUT_S = 1.0

        self.machine = MockMachine()
        self.operator = gui.OperatorBackend()
        self.assertTrue(self.operator.connect("127.0.0.1", self.machine.port))

    # Runs after every test: hangs up and puts the timeout back to normal.
    def tearDown(self):
        self.operator.disconnect()
        self.machine.close()
        gui.IO_TIMEOUT_S = self.real_timeout

    # Mock machine sends a normal reading from every critical sensor.
    # Use rpm=False to skip RPM, as if the RPM sensor is broken.
    def send_critical_readings(self, rpm=True):
        for i in (1, 2, 3, 4):
            self.machine.send(protocol.encode_temperature(i, 25.0))
        self.machine.send(protocol.encode_cooling_temp(1, 75.0))
        self.machine.send(protocol.encode_soil_pressure(2, 25.0))
        self.machine.send(protocol.encode_hpu_pressure(1, 7.0))
        self.machine.send(protocol.encode_voltage(1, 450.0))
        self.machine.send(protocol.encode_current(1, 80.0))
        self.machine.send(protocol.encode_voltage(2, 60.0))
        self.machine.send(protocol.encode_supply_temp(1, 80.0))
        self.machine.send(protocol.encode_supply_temp(2, 80.0))
        if rpm:
            self.machine.send(protocol.encode_rpm(1, 100.0))

    # Test 1: Checks that the operator sends Stop when a critical sensor
    # (RPM) stops working while the others keep working.
    def test_broken_sensor_sends_stop(self):
        for _ in range(4):
            self.send_critical_readings()
            time.sleep(0.25)
        self.assertFalse(self.machine.got(protocol.encode_software_stop()))

        for _ in range(8):
            self.send_critical_readings(rpm=False)
            time.sleep(0.25)

        self.assertTrue(self.machine.got(protocol.encode_software_stop()))

    # Test 2: Checks that the operator sends Stop when no sensor
    # readings arrive at all after connecting.
    def test_stop_when_nothing_ever_sent(self):
        time.sleep(2)
        self.assertTrue(self.machine.got(protocol.encode_software_stop()))

    # Test 3: Checks that the operator only sends Stop once a sensor has
    # been broken for more than 10 seconds, not at exactly 10 seconds.
    def test_no_stop_at_exactly_timeout(self):
        gui.IO_TIMEOUT_S = 10.0
        start = float(int(time.monotonic()))
        with self.operator._io_lock:
            self.operator._io_armed_at = start
            for sid in self.operator._io_last_rx:
                self.operator._io_last_rx[sid] = start

        with mock.patch.object(gui.time, "monotonic", return_value=start + 10.0):
            time.sleep(1)
        self.assertFalse(self.machine.got(protocol.encode_software_stop()))

        with mock.patch.object(gui.time, "monotonic", return_value=start + 10.01):
            time.sleep(1)
        self.assertTrue(self.machine.got(protocol.encode_software_stop()))

    # Test 4: Checks that the operator does NOT send Stop when every
    # critical sensor is working, no false alarm.
    def test_no_stop_when_sensors_working(self):
        for _ in range(6):
            self.send_critical_readings()
            self.machine.send(protocol.encode_muck_pressure(1, -5.0))
            time.sleep(0.5)

        self.assertIsNotNone(self.operator.sock)
        self.assertFalse(self.machine.got(protocol.encode_software_stop()))

    # Test 5: Checks that after a Stop, pressing Start does nothing
    # while the sensor is still broken.
    def test_start_blocked_after_stop(self):
        time.sleep(2)
        self.assertTrue(self.machine.got(protocol.encode_software_stop()))

        self.operator.software_start()
        time.sleep(0.3)
        self.assertFalse(self.machine.got(protocol.encode_running()))

    # Test 6: Checks that Start is still blocked even after the broken
    # sensor starts working again.
    def test_start_blocked_after_sensor_returns(self):
        time.sleep(2)
        self.assertTrue(self.machine.got(protocol.encode_software_stop()))

        for _ in range(3):
            self.send_critical_readings()
            time.sleep(0.3)

        self.operator.software_start()
        time.sleep(0.3)
        self.assertFalse(self.machine.got(protocol.encode_running()))

    # Test 7: Checks that disconnecting and reconnecting resets the
    # interlock, so Start works again.
    def test_reconnect_resets_interlock(self):
        time.sleep(2)
        self.assertTrue(self.machine.got(protocol.encode_software_stop()))

        self.operator.disconnect()
        self.machine.close()
        self.machine = MockMachine()
        self.assertTrue(self.operator.connect("127.0.0.1", self.machine.port))

        self.send_critical_readings()
        time.sleep(0.3)
        self.operator.software_start()
        time.sleep(0.3)
        self.assertTrue(self.machine.got(protocol.encode_running()))

    # Test 8: Checks that the operator doesn't send Stop when a sensor
    # is not critical and breaks.
    def test_non_critical_sensor_broken_no_stop(self):
        self.machine.send(protocol.encode_muck_pressure(1, -5.0))
        for _ in range(6):
            self.send_critical_readings()
            time.sleep(0.5)

        self.assertIsNotNone(self.operator.sock)
        self.assertFalse(self.machine.got(protocol.encode_software_stop()))


if __name__ == "__main__":
    unittest.main()
