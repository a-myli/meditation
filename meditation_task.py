"""Self-paced meditation task with DSI recording and serial trigger markers.

SPACE: start meditation, then press again to stop. ESC: end the session.
Triggers: 1 = meditation start, 2 = meditation stop, 3 = interrupted meditation.
Place this script beside dsi_recorder.py. Use the same environment as mi_task.py.
The event CSV uses software timestamps; use recorded hardware triggers to
align meditation boundaries to EEG samples.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import time
import traceback

import serial
import serial.tools.list_ports
from psychopy import core, visual
from psychopy.hardware import keyboard

from dsi_recorder import DSIRecorder


@dataclass(frozen=True)
class StimConfig:
    meditation_start_code: int = 1
    meditation_stop_code: int = 2
    meditation_abort_code: int = 3


@dataclass(frozen=True)
class SerialConfig:
    vid: int = 0x2341
    pid: int = 0x8037
    baudrate: int = 115200
    pulse_width_s: float = 0.01


class TriggerPort:
    """Send one-byte trigger pulses, followed by zero to reset the hub."""

    def __init__(self, port: str, config: SerialConfig):
        self.port = port
        self.config = config
        self.ser: serial.Serial | None = None

    def open(self) -> None:
        self.ser = serial.Serial(self.port, self.config.baudrate, timeout=1,
                                 write_timeout=1)
        time.sleep(0.05)

    def pulse(self, code: int) -> None:
        if self.ser is None:
            raise RuntimeError("Trigger port is not open")
        self.ser.write(bytes([code]))
        self.ser.flush()
        try:
            core.wait(self.config.pulse_width_s)
        finally:
            self.ser.write(bytes([0]))
            self.ser.flush()

    def close(self) -> None:
        if self.ser is not None:
            try:
                self.ser.write(bytes([0]))
                self.ser.flush()
            finally:
                self.ser.close()
                self.ser = None


def find_port_by_vid_pid(vid: int, pid: int) -> str:
    for port in serial.tools.list_ports.comports():
        if port.vid == vid and port.pid == pid:
            return port.device
    raise RuntimeError(
        f"No trigger hub found for VID:PID {vid:#06x}:{pid:#06x}. "
        "Connect the device or pass --port explicitly."
    )


def sanitize_participant_name(raw_name: str) -> str:
    cleaned = "_".join(raw_name.strip().lower().split())
    return "".join(ch for ch in cleaned if ch.isalnum() or ch == "_").strip("_")


def run_task(port: str, fullscreen: bool, events_path: Path,
             stim_cfg: StimConfig, ser_cfg: SerialConfig) -> None:
    trig = TriggerPort(port, ser_cfg)
    win = None
    try:
        trig.open()
        win = visual.Window(size=(1200, 700), color=(-0.1, -0.1, -0.1),
                            units="norm", fullscr=fullscreen)
        message = visual.TextStim(win, text="", height=0.065, wrapWidth=1.7,
                                  color=(0.9, 0.9, 0.9))
        kb = keyboard.Keyboard()
        kb.clearEvents()
        kb.clock.reset()
        active = False
        completed = False
        armed = True

        # Flush each marker so an interrupted session keeps its event history.
        with events_path.open("x", newline="", encoding="utf-8") as events_file:
            writer = csv.writer(events_file)
            writer.writerow(["event", "trigger_code", "key_press_s",
                             "trigger_request_s", "wall_time"])

            def mark(name: str, code: int, key_time=None) -> None:
                # These times are relative to the keyboard clock, not EDF onset.
                request_time = kb.clock.getTime()
                wall_time = datetime.now().astimezone().isoformat()
                writer.writerow([name, code, key_time, request_time, wall_time])
                events_file.flush()
                trig.pulse(code)
                print(f"[MARKER] {name}: code={code}, task_time={request_time:.3f}s")

            try:
                while True:
                    if active:
                        message.text = "+\n\nPress SPACE when you stop meditating."
                    elif completed:
                        message.text = (
                            "Meditation complete.\n\n"
                            "Remain seated for any post-meditation recording.\n"
                            "Press ESC to finish and save."
                        )
                    else:
                        message.text = (
                            "Meditation session\n\n"
                            "EEG recording is running.\n"
                            "Press and release SPACE when you start meditating.\n"
                            "Press SPACE again when you stop meditating.\n\n"
                            "Press ESC to end the session."
                        )
                    message.draw()
                    win.flip()

                    if kb.getKeys(keyList=["escape"], waitRelease=False):
                        break

                    # Keep each press until its release has been observed. This
                    # prevents a held start button from also stopping meditation.
                    if not armed:
                        if kb.getKeys(keyList=["space"], waitRelease=True, clear=True):
                            armed = True
                    else:
                        presses = kb.getKeys(keyList=["space"],
                                             waitRelease=False, clear=False)
                        if presses:
                            armed = False
                            if not completed:
                                key_time = presses[0].rt
                                if not active:
                                    active = True
                                    mark("meditation_start",
                                         stim_cfg.meditation_start_code, key_time)
                                else:
                                    active = False
                                    completed = True
                                    mark("meditation_stop",
                                         stim_cfg.meditation_stop_code, key_time)
            finally:
                # An early exit must not be mistaken for a normal stop press.
                if active:
                    mark("meditation_aborted", stim_cfg.meditation_abort_code)
    finally:
        try:
            trig.close()
        finally:
            if win is not None:
                win.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Self-paced meditation EEG task")
    parser.add_argument("--participant", default=None)
    parser.add_argument("--port", default=None, help="Trigger hub serial port")
    parser.add_argument("--headset-port", default="COM5")
    parser.add_argument(
        "--dsi-dir",
        default=r"C:\Users\Owner\Desktop\BCI\Neurotech-BCI-Wheelchair\Dsi_api",
        help="Path to your DSI API folder",
    )
    parser.add_argument("--output-dir", type=Path, default=Path("meditation_data"))
    parser.add_argument("--fullscreen", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    participant = sanitize_participant_name(
        args.participant or input("Enter participant name: ")
    )
    if not participant:
        raise ValueError("Participant name cannot be empty")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    session = f"{datetime.now():%Y_%m_%d_%H%M%S_%f}_{participant}_meditation"
    edf_path = args.output_dir / f"{session}.edf"
    events_path = args.output_dir / f"{session}_events.csv"
    ser_cfg = SerialConfig()
    port = args.port or find_port_by_vid_pid(ser_cfg.vid, ser_cfg.pid)
    recorder = DSIRecorder(args.headset_port, args.dsi_dir)
    started = False
    try:
        recorder.connect()
        recorder.start()
        started = True
        print(f"[SESSION] {session}")
        run_task(port, args.fullscreen, events_path, StimConfig(), ser_cfg)
    except KeyboardInterrupt:
        print("[SESSION] Interrupted by user")
    finally:
        if started:
            try:
                recorder.stop()
            finally:
                # Still attempt to save if stopping the recorder raises an error.
                recorder.save_edf(edf_path, patient_code=participant)
                print(f"[SESSION] Saved EDF+: {edf_path.resolve()}")
                print(f"[SESSION] Event log: {events_path.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
