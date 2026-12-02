#!/usr/bin/env python3
"""
Mock TCP server with simple tkinter UI: log sent/received, send hex bytes.
No extra deps (uses standard library tkinter).
"""

import socket
import time
import threading
import tkinter as tk
from tkinter import ttk
from pathlib import Path
import sys

# Allow importing protocol.py from the project root regardless of cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import protocol

from sensor_simulator import SENSOR_IDS, SensorSimulator
from mock_microcontroller import (
    MockMicrocontroller,
    THRESHOLDS,
    STATE_STOP,
    STATE_READY,
    STATE_RUNNING,
    STATE_NAMES,
    REASON_BOOTUP,
    REASON_ESTOP,
    REASON_SOFTWARE_STOP,
    REASON_CRITICAL_SENSOR,
    REASON_COMM_FAIL,
    REASON_READY,
    REASON_RUNNING,
)

# Map (state, reason) → protocol encoder for outbound state_transition frames.
# READY and RUNNING are reason-agnostic; STOP carries the reason that caused it.
_STOP_ENCODERS = {
    REASON_BOOTUP:          protocol.encode_bootup,
    REASON_ESTOP:           protocol.encode_estop,
    REASON_SOFTWARE_STOP:   protocol.encode_software_stop,
    REASON_CRITICAL_SENSOR: protocol.encode_critical_sensor,
    REASON_COMM_FAIL:       protocol.encode_comm_fail,
}

# Display label and unit for each sensor (for GUI)
SENSOR_LABELS: dict[str, tuple[str, str]] = {
    "temp_1": ("Temp 1", "°C"),
    "temp_2": ("Temp 2", "°C"),
    "temp_3": ("Temp 3", "°C"),
    "temp_4": ("Temp 4", "°C"),
    "gas_1": ("Gas", "%LEL"),
    "muck_pressure_1": ("Muck Press 1", "PSI"),
    "muck_pressure_2": ("Muck Press 2", "PSI"),
    "cooling_temp_1": ("Cooling Temp", "°F"),
    "soil_pressure_2": ("Soil Press 2", "PSI"),
    "current_1": ("Current 1", "A"),
    "current_2": ("Current 2", "A"),
    "rpm": ("RPM", ""),
    "voltage_1": ("480 V input", "V"),
    "current_3": ("480 V current", "A"),
    "voltage_2": ("VFD cap bank", "V"),
    "supply_temp_1": ("22 kW drive", "°C"),
    "supply_temp_2": ("0.4 kW drive", "°C"),
    "linear_disp_1": ("Linear disp", "ft"),
    "deviation_1": ("Deviation", "°"),
    "jack_disp_1": ("Jack disp", "in"),
    "hpu_pressure_1": ("HPU inlet", "bar"),
}

ESTOP_HOLD_MS = 3000  # hold time required to unlatch E-Stop


def parse_hex(line: str) -> bytes | None:
    line = line.strip().replace(" ", "").replace(",", "")
    if not line:
        return None
    try:
        return bytes.fromhex(line)
    except ValueError:
        return None


class ServerThread:
    def __init__(self, host: str, port: int, on_connected, on_received,
                 on_client_disconnected, on_stopped, on_listening=None):
        self.host = host
        self.port = port
        self.on_connected = on_connected
        self.on_received = on_received
        self.on_client_disconnected = on_client_disconnected
        self.on_stopped = on_stopped
        # on_listening(host, port) fires once the server is actually bound and
        # accepting. on_stopped(err: str | None) carries the bind error when
        # startup failed, None on a clean stop.
        self.on_listening = on_listening
        self._running = True
        self._conn = None
        self._server = None
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        if self._conn:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        if self._server:
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None
        if self._thread:
            self._thread.join(timeout=1.5)

    def _run(self):
        try:
            self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._server.bind((self.host, self.port))
            self._server.listen(1)
            self._server.settimeout(0.5)
        except Exception as e:
            self.on_stopped(f"Bind failed: {e}")
            return
        if self.on_listening:
            self.on_listening(self.host, self.port)
        while self._running:
            try:
                conn, addr = self._server.accept()
            except socket.timeout:
                continue
            except Exception:
                break
            self._conn = conn
            self.on_connected(conn)
            conn.settimeout(0.2)
            while self._running and self._conn:
                try:
                    data = conn.recv(4096)
                    if not data:
                        break
                    self.on_received(data)

                except socket.timeout:
                    continue
                except (OSError, ConnectionResetError, BrokenPipeError):
                    break
                except Exception:
                    break
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None
            # Only fire the callback when the client dropped; not when we
            # deliberately stopped the server (self._running will be False then).
            if self._running:
                self.on_client_disconnected()
        try:
            if self._server:
                self._server.close()
        except Exception:
            pass
        self._server = None
        self.on_stopped(None)


class MockApp:
    def __init__(self, root: tk.Misc | None = None, simulator: SensorSimulator | None = None):
        self.root = root if root is not None else tk.Tk()
        self.root.title("Mock microcontroller — TCP server")
        self.root.minsize(480, 360)
        self.root.geometry("560x520")
        self.server_thread = None
        self.conn = None
        self.mcu = MockMicrocontroller(simulator=simulator)
        self.mcu.start()
        self._sensor_tick_id: str | None = None
        self._health_check_id: str | None = None
        self.sensor_vars: dict[str, tk.StringVar] = {}
        self._stream_parser = protocol.StreamParser()
        self._last_rx_time: float | None = None
        self._connection_healthy: bool = True
        self.respondAck = True
        self.ack_count = 0

        # Track which sensors are faulted to log transitions
        self._sensor_faulted: dict[str, bool] = {sid: False for sid in SENSOR_IDS}
        # Ping-tracking — independent of the 2 Hz sensor-receive path; used
        # to detect the operator going silent for 3 heartbeat cycles.
        self._last_ping_time: float | None = None
        self._heartbeat_healthy: bool = True
        self._heartbeat_check_id: str | None = None

        # The state machine itself lives on MockMicrocontroller. The GUI only
        # owns the 3-second hold timer used to gate the E-Stop unlatch action.
        self.estop_hold_job: str | None = None
        self.mcu.add_state_listener(self._on_state_changed)

        # Server
        srv = ttk.LabelFrame(self.root, text="Server", padding=6)
        srv.pack(fill=tk.X, padx=6, pady=6)
        row = tk.Frame(srv)
        row.pack(fill=tk.X)
        ttk.Label(row, text="Bind:").pack(side=tk.LEFT, padx=(0, 4))
        self.host_var = tk.StringVar(value="0.0.0.0")
        self.host_edit = ttk.Entry(row, textvariable=self.host_var, width=14)
        self.host_edit.pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(row, text="Port:").pack(side=tk.LEFT, padx=(0, 4))
        self.port_var = tk.IntVar(value=8080)
        self.port_spin = ttk.Spinbox(row, from_=1, to=65535, width=6, textvariable=self.port_var)
        self.port_spin.pack(side=tk.LEFT, padx=(0, 12))
        self.start_btn = ttk.Button(row, text="Start", width=6, command=self.on_start)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.stop_btn = ttk.Button(row, text="Stop", width=6, command=self.on_stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 6))

        # Ack toggle — label reflects current state.
        self.toggle_btn = ttk.Button(row, text="Ack On", width=6, command=self.toggle_ack)
        self.toggle_btn.pack(side=tk.LEFT, padx=(0, 6))

        # System state row: labels + hardware-start + E-Stop button
        sys_f = ttk.LabelFrame(self.root, text="System", padding=6)
        sys_f.pack(fill=tk.X, padx=6, pady=(0, 6))
        sys_row = tk.Frame(sys_f)
        sys_row.pack(fill=tk.X)
        bold = ("TkDefaultFont", 10, "bold")
        ttk.Label(sys_row, text="State:").pack(side=tk.LEFT)
        self.state_var = tk.StringVar(value=STATE_NAMES[self.mcu.get_state()])
        ttk.Label(sys_row, textvariable=self.state_var, width=10, font=bold).pack(side=tk.LEFT, padx=(4, 16))
        ttk.Label(sys_row, text="E-Stop:").pack(side=tk.LEFT)
        self.estop_var = tk.StringVar(value="LATCHED" if self.mcu.is_estop_latched() else "UNLATCHED")
        ttk.Label(sys_row, textvariable=self.estop_var, width=12, font=bold).pack(side=tk.LEFT, padx=(4, 16))
        hw_start_state = (
            tk.NORMAL
            if self.mcu.get_state() == STATE_STOP and not self.mcu.is_estop_latched()
            else tk.DISABLED
        )
        self.hw_start_btn = ttk.Button(
            sys_row, text="Hardware Start", command=self.on_hardware_start, state=hw_start_state
        )
        self.hw_start_btn.pack(side=tk.LEFT, padx=(0, 6))
        # E-Stop button: 3-second hold to unlatch (STOP→READY); single press to latch (READY/RUNNING→STOP).
        self.estop_btn = ttk.Button(sys_row, text="E-Stop", width=8)
        self.estop_btn.pack(side=tk.LEFT)
        self.estop_btn.bind("<ButtonPress-1>", self.estop_press)
        self.estop_btn.bind("<ButtonRelease-1>", self.estop_release)

        # Sensors (random state simulator) — 3 columns to use horizontal space
        sens_f = ttk.LabelFrame(self.root, text="Sensors", padding=6)
        sens_f.pack(fill=tk.X, padx=6, pady=6)
        for i, sid in enumerate(SENSOR_IDS):
            row, col = i // 3, i % 3
            cell = ttk.Frame(sens_f)
            cell.grid(row=row, column=col, sticky=tk.NW, padx=(0, 14), pady=2)
            label_text, unit = SENSOR_LABELS.get(sid, (sid, ""))
            ttk.Label(cell, text=f"{label_text}:").pack(anchor=tk.W)
            var = tk.StringVar(value="—")
            self.sensor_vars[sid] = var
            val_row = ttk.Frame(cell)
            val_row.pack(anchor=tk.W)
            ttk.Label(val_row, textvariable=var, width=10).pack(side=tk.LEFT)
            if unit:
                ttk.Label(val_row, text=unit).pack(side=tk.LEFT, padx=(2, 0))

        # Log
        ttk.Label(self.root, text="Log (sent / received):").pack(anchor=tk.W, padx=6, pady=(6, 0))
        log_frame = tk.Frame(self.root)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        self.log_text = tk.Text(log_frame, wrap=tk.WORD, state=tk.DISABLED, height=12)
        scroll = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # Send
        send_row = tk.Frame(self.root)
        send_row.pack(fill=tk.X, padx=6, pady=6)
        ttk.Label(send_row, text="Hex bytes:").pack(side=tk.LEFT, padx=(0, 6))
        self.hex_var = tk.StringVar()
        self.hex_edit = ttk.Entry(send_row, textvariable=self.hex_var, width=30)
        self.hex_edit.pack(side=tk.LEFT, padx=(0, 6))
        self.hex_edit.bind("<Return>", lambda e: self.send_hex())
        self.send_btn = ttk.Button(send_row, text="Send", command=self.send_hex, state=tk.DISABLED)
        self.send_btn.pack(side=tk.LEFT)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._tick_sensors()

    def _tick_sensors(self) -> None:
        """Refresh sensor display from the mock microcontroller (reschedules itself)."""
        snap = self.mcu.get_readings()
        for sid in SENSOR_IDS:
            val = snap.get(sid, 0)
            _, unit = SENSOR_LABELS.get(sid, (sid, ""))
            if sid == "rpm":
                text = f"{val:.0f}"
            # Show temperatures (°C and °F) with 1 decimal place
            elif unit in ("°C", "°F"):
                text = f"{val:.1f}"
            else:
                text = f"{val:.2f}"
            self.sensor_vars[sid].set(text)

        # Threshold alerts (logs on error and recovery). When the machine is
        # armed (READY/RUNNING) and any sensor goes out of range, drive STOP
        # with reason=critical_sensor.
        any_out_of_range = False
        for sid in SENSOR_IDS:
            val = snap.get(sid, 0.0)
            out = not self.mcu.is_in_range(sid)
            if out:
                any_out_of_range = True
            was_faulted = self._sensor_faulted[sid]

            if out and not was_faulted:
                label, unit = SENSOR_LABELS.get(sid, (sid, ""))
                unit_str = f" {unit}" if unit else ""
                lo, hi = THRESHOLDS[sid]
                self.log(
                    f"THRESHOLD EXCEEDED — {label}: "
                    f"{val:.3g}{unit_str} "
                    f"(nominal {lo:.3g}–{hi:.3g}{unit_str})"
                )
                self._sensor_faulted[sid] = True

            elif not out and was_faulted:
                label, _ = SENSOR_LABELS.get(sid, (sid, ""))
                self.log(f"RECOVERED — {label}: back in range ({val:.3g})")
                self._sensor_faulted[sid] = False

        if any_out_of_range and self.mcu.get_state() in (STATE_READY, STATE_RUNNING):
            self.mcu.critical_sensor_fault()


        # Send all sensor readings to the connected operator.
        if self.conn:
            payload = b"".join([
                protocol.encode_temperature(1, snap["temp_1"]),
                protocol.encode_temperature(2, snap["temp_2"]),
                protocol.encode_temperature(3, snap["temp_3"]),
                protocol.encode_temperature(4, snap["temp_4"]),
                protocol.encode_gas(1, snap["gas_1"]),
                # Muck pressure can be negative: send as signed 16-bit (two's complement).
                # This lets negative muck pressure values show up on the operator GUI
                # (protocol.encode_muck_pressure would clamp them to 0).
                protocol.build_sensor(protocol.MSG_MUCK_PRESSURE, 1, round(snap["muck_pressure_1"] * 100) & 0xFFFF),
                protocol.build_sensor(protocol.MSG_MUCK_PRESSURE, 2, round(snap["muck_pressure_2"] * 100) & 0xFFFF),
                protocol.encode_cooling_temp(1, snap["cooling_temp_1"]),
                protocol.encode_soil_pressure(2, snap["soil_pressure_2"]),
                protocol.encode_current(1, snap["current_1"]),
                protocol.encode_current(2, snap["current_2"]),
                protocol.encode_rpm(1, snap["rpm"]),
                protocol.encode_voltage(1, snap["voltage_1"]),
                protocol.encode_current(3, snap["current_3"]),
                protocol.encode_voltage(2, snap["voltage_2"]),
                protocol.encode_supply_temp(1, snap["supply_temp_1"]),
                protocol.encode_supply_temp(2, snap["supply_temp_2"]),
                protocol.encode_linear_disp(1, snap["linear_disp_1"]),
                protocol.encode_deviation(1, snap["deviation_1"]),
                protocol.encode_jack_disp(1, snap["jack_disp_1"]),
                protocol.encode_hpu_pressure(1, snap["hpu_pressure_1"]),
            ])
            self._send_bytes(payload)

        self._sensor_tick_id = self.root.after(500, self._tick_sensors)

    def _send_bytes(self, data: bytes) -> None:
        """Send raw bytes to the connected client (main thread only)."""
        if not self.conn:
            return
        try:
            self.conn.sendall(data)
        except Exception as e:
            self.log(f"Send error: {e}")
            self.conn = None
            self.send_btn.configure(state=tk.DISABLED)

    def _check_connection_health(self) -> None:
        """Warn once when no data has been received for >5 s; clear warning when it recovers."""
        if self.conn and self._last_rx_time is not None:
            age = time.time() - self._last_rx_time
            if age > 5.0 and self._connection_healthy:
                self._connection_healthy = False
                self.log(f"No data from client for {age:.0f} s — connection may be lost.")
            elif age <= 5.0 and not self._connection_healthy:
                self._connection_healthy = True
                self.log("Connection health restored.")
        self._health_check_id = self.root.after(2000, self._check_connection_health)

    def _check_heartbeat_health(self) -> None:
        """Fault once when no ping has arrived for >3 s (3 heartbeat cycles).

        Heartbeat cycle is 1 Hz on the operator side, so 3 cycles = 3 s.
        If the machine is armed (READY/RUNNING), a heartbeat fault drives
        the MCU to STOP with reason=comm_fail.
        """
        if self.conn and self._last_ping_time is not None:
            age = time.time() - self._last_ping_time
            if age > 3.0 and self._heartbeat_healthy:
                self._heartbeat_healthy = False
                self.log(f"HEARTBEAT FAULT: no ping from operator for {age:.1f} s.")
                if self.mcu.get_state() in (STATE_READY, STATE_RUNNING):
                    self.mcu.comm_fail()
            elif age <= 3.0 and not self._heartbeat_healthy:
                self._heartbeat_healthy = True
                self.log("Heartbeat recovered.")
        self._heartbeat_check_id = self.root.after(1000, self._check_heartbeat_health)

    def log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def send(self, text: str):
            if not self.conn:
                return
            try:
                self.conn.sendall(text.encode("ascii"))
                self.log(f"Sent: {text}")
            except Exception as e:
                self.log(f"Send error: {e}")
                self.conn = None

    def on_start(self):
        host = self.host_var.get().strip() or "0.0.0.0"
        try:
            port = int(self.port_var.get())
        except tk.TclError:
            port = 8080

        def on_connected(conn):
            self.conn = conn
            self._stream_parser.reset()
            self._last_rx_time = None
            self._connection_healthy = True
            # Seed ping-tracking so the 3 s counter starts now, not from
            # whatever stale time the previous client left behind.
            self._last_ping_time = time.time()
            self._heartbeat_healthy = True
            def on_main():
                self.send_btn.configure(state=tk.NORMAL)
                self.log("Client connected.")
                # Announce current MCU state to the freshly-connected operator.
                # Does NOT call bootup() — that would reset the latch on every
                # reconnect, clearing a real physical E-stop event.
                frame = self._encode_state_frame(
                    self.mcu.get_state(), self.mcu.get_reason(), is_ack=False
                )
                if frame is not None:
                    self._send_bytes(frame)
            self.root.after(0, on_main)

        def on_received(data: bytes):
            # Parse on the server thread; dispatch decoded results to main thread.
            msgs = self._stream_parser.feed(data)
            hex_str = data.hex(" ")
            self._last_rx_time = time.time()

            def update(h=hex_str, m=msgs):
                self.log(f"Recv ({len(h.replace(' ', '')) // 2} B): {h}")
                for msg in m:
                    desc = protocol.describe(msg)
                    mtype = msg.get("type")
                    if mtype == "ping":
                        self._last_ping_time = time.time()
                        if self.respondAck:
                            self._send_bytes(protocol.build_ping())
                            self.log(f"  → {desc}  (pong sent)")
                        else:
                            self.log(f"  → {desc}  (ack off, no pong)")
                    elif mtype == "state_transition":
                        self._handle_operator_command(msg)
                        self.log(f"  → {desc}")
                    else:
                        self.log(f"  → {desc}")
            self.root.after(0, update)

        def on_client_disconnected():
            def update():
                self.conn = None
                self._last_ping_time = None
                self._heartbeat_healthy = True
                self.send_btn.configure(state=tk.DISABLED)
                self.log("Client disconnected.")
                # If the operator drops while the machine is armed, fail-safe to STOP.
                if self.mcu.get_state() in (STATE_READY, STATE_RUNNING):
                    self.mcu.comm_fail()
            self.root.after(0, update)

        def on_stopped(err: str | None = None):
            self.conn = None
            self.root.after(0, lambda: self._on_stopped(err))

        def on_listening(h, p):
            self.root.after(0, lambda: self.log(f"Listening on {h}:{p}."))

        self.server_thread = ServerThread(
            host, port, on_connected, on_received, on_client_disconnected,
            on_stopped, on_listening=on_listening,
        )
        self.server_thread.start()
        self._check_connection_health()
        self._check_heartbeat_health()
        self.start_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.host_edit.configure(state=tk.DISABLED)
        self.port_spin.configure(state=tk.DISABLED)

    def _on_stopped(self, err: str | None = None):
        self.conn = None
        self.send_btn.configure(state=tk.DISABLED)
        self.start_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        self.host_edit.configure(state=tk.NORMAL)
        self.port_spin.configure(state=tk.NORMAL)
        self.server_thread = None
        if err:
            self.log(f"Server failed to start: {err}")
        else:
            self.log("Server stopped.")

    def on_stop(self):
        if self.server_thread:
            self.server_thread.stop()
            self.server_thread = None
        self.conn = None
        self.send_btn.configure(state=tk.DISABLED)
        self.start_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        self.host_edit.configure(state=tk.NORMAL)
        self.port_spin.configure(state=tk.NORMAL)
        self.log("Server stopped.")

    def send_hex(self):
        if not self.conn:
            return
        raw = parse_hex(self.hex_var.get())
        if raw is None:
            self.log("Invalid hex.")
            return
        try:
            self.conn.sendall(raw)
            self.log(f"Sent: {raw.hex(' ')}")
            self.hex_var.set("")
        except Exception as e:
            self.log(f"Send error: {e}")
            self.conn = None
            self.send_btn.configure(state=tk.DISABLED)

    def on_close(self):
        if self._sensor_tick_id is not None:
            self.root.after_cancel(self._sensor_tick_id)
            self._sensor_tick_id = None
        if self._health_check_id is not None:
            self.root.after_cancel(self._health_check_id)
            self._health_check_id = None
        if self._heartbeat_check_id is not None:
            self.root.after_cancel(self._heartbeat_check_id)
            self._heartbeat_check_id = None
        if self.estop_hold_job is not None:
            self.root.after_cancel(self.estop_hold_job)
            self.estop_hold_job = None
        self.on_stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()

    def toggle_ack(self):
        self.ack_count = 0
        self.respondAck = not self.respondAck
        if self.respondAck:
            self.toggle_btn.config(text="Ack On")
        else:
            self.toggle_btn.config(text="Ack Off")


    # ----- State machine view -----------------------------------------------
    #
    # All transitions are decided by MockMicrocontroller. The GUI only owns
    # the 3-second E-Stop hold timer (a UI affordance) and reacts to state
    # changes via the listener below.

    def _on_state_changed(self, new_state: int, latched: bool, reason: str, is_ack: bool) -> None:
        """Listener registered with the MCU. Updates UI and notifies the operator."""
        def update():
            self.state_var.set(STATE_NAMES[new_state])
            self.estop_var.set("LATCHED" if latched else "UNLATCHED")
            self.hw_start_btn.configure(
                state=tk.NORMAL if new_state == STATE_STOP and not latched else tk.DISABLED
            )
            ack_tag = " [ack]" if is_ack else ""
            self.log(
                f"State: {STATE_NAMES[new_state]} ({reason}){ack_tag}  "
                f"E-Stop {'LATCHED' if latched else 'UNLATCHED'}"
            )
            if self.conn:
                frame = self._encode_state_frame(new_state, reason, is_ack)
                if frame is not None:
                    self._send_bytes(frame)
        # Listeners may be invoked from any thread; marshal onto the main thread.
        self.root.after(0, update)

    def _encode_state_frame(self, state: int, reason: str, is_ack: bool) -> bytes | None:
        """Pick the protocol encoder matching (state, reason). Returns None if no mapping."""
        if state == STATE_READY:
            return protocol.encode_ready(is_ack=is_ack)
        if state == STATE_RUNNING:
            return protocol.encode_running(is_ack=is_ack)
        if state == STATE_STOP:
            encoder = _STOP_ENCODERS.get(reason, protocol.encode_estop)
            return encoder(is_ack=is_ack)
        return None

    def estop_press(self, event):
        if self.mcu.is_estop_latched():
            # Latched → require 3 s hold to unlatch (STOP → READY)
            self.estop_hold_job = self.root.after(ESTOP_HOLD_MS, self._estop_unlatch)
        else:
            # Unlatched → instant latch (any state → STOP)
            self.mcu.latch_estop()

    def estop_release(self, event):
        if self.estop_hold_job is not None:
            self.root.after_cancel(self.estop_hold_job)
            self.estop_hold_job = None

    def _estop_unlatch(self):
        self.estop_hold_job = None
        self.mcu.unlatch_estop()

    def on_hardware_start(self):
        self.mcu.hardware_start()

    # ----- Inbound operator commands ---------------------------------------

    def _handle_operator_command(self, msg: dict) -> None:
        """Dispatch a decoded state_transition frame as an operator command.

        Ignores ack frames (those are the MCU's own echoes coming back) and
        only acts on the two commands the operator is allowed to issue.
        """
        if msg.get("is_ack"):
            return
        reason = msg.get("reason")
        if reason == "running":
            if not self.mcu.software_start():
                self.log(f"  Rejected software_start: state={STATE_NAMES[self.mcu.get_state()]}")
        elif reason == "software stop":
            if not self.mcu.software_stop():
                self.log(f"  Rejected software_stop: state={STATE_NAMES[self.mcu.get_state()]}")
        elif reason == "comm fail":
            if not self.mcu.comm_fail(is_ack=True):
                self.log(f"  Rejected comm_fail: state={STATE_NAMES[self.mcu.get_state()]}")
        else:
            self.log(f"  Ignored operator state frame: reason={reason}")


def main():
    app = MockApp()
    app.run()


if __name__ == "__main__":
    main()
