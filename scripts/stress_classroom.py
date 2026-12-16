"""Accelerated controlled measurement. No devices, no persistent database."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import time
import json
from unittest.mock import Mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from attendance_agent.classroom import Classroom
from attendance_agent.registry import StudentRegistry
from attendance_agent.vision.detector import Detection


def peak_mib():
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576 if sys.platform == "darwin" else 1024)


def run(seconds, root, measure=False):
    registry = StudentRegistry(root / "test.db")
    registry.create_first_instructor_account("Synthetic Host", "local", "fixture-passphrase")
    assert registry.login("instructor", "local", "fixture-passphrase")
    class Detector:
        def detect(self, frame):
            return [Detection((10,10,40,40),"frontal"), Detection((160,10,40,40),"profile")]

    state = {}
    room = Classroom(registry, root, True, state.update, Detector())
    room.mic.start = Mock(return_value=True)
    room.begin()
    initial = peak_mib() if measure else 0
    before = time.perf_counter()
    max_obs = 0
    for i in range(seconds * 5):
        if i % 50 == 0:
            # Periodic audio and explicit losses, not a continuous audio benchmark.
            room._audio(np.zeros(160000, np.float32), room.start + i/5 + 10, i % 600 != 0)
        if i % 1200 in (501,502,503):
            continue
        room.observe(i/5, None)
        max_obs = max(max_obs, len(room.tracker.observations))
    capture = peak_mib() if measure else 0
    room.close()
    start = datetime.now()
    room.finish(start, start+timedelta(seconds=seconds), 30, {}, {}, {}, set())
    assert len(room.result.class_timeline) == seconds // 10
    assert max_obs <= 100 and len(state["trend"]) <= 12
    assert not room.tracker.observations and not room.blocks
    assert len(room.result.attendance) == 2
    return dict(simulated_seconds=seconds, elapsed_s=round(time.perf_counter()-before, 3),
                windows=len(room.result.class_timeline), peak_window_observations=max_obs,
                start_peak_MiB=round(initial,2), capture_peak_MiB=round(capture,2),
                final_peak_MiB=round(peak_mib(),2) if measure else None,
                **room.result.summary["timing"])


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(run(int(sys.argv[1]),Path(tmp),True)))
