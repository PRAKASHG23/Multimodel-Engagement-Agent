"""Read-only checks against the most recent pair of CLI outputs. Run from repo root."""
import csv
import json
from pathlib import Path

root = Path("verification_output")
for mode in ("demo", "vision_only"):
    folder = max((root / mode).glob("session_*/manifest.json"), key=lambda p:p.stat().st_mtime_ns).parent
    def read(name):
        return json.loads((folder / name).read_text())
    def rows(name):
        with (folder / name).open() as f:
            return list(csv.DictReader(f))
    manifest = read("manifest.json")
    key = manifest["session_id"]
    assert folder.name == "session_" + key
    assert manifest["status"] == "complete" and manifest["source"] == "synthetic"
    assert set(manifest["artifacts"]) == {p.name for p in folder.iterdir()} - {"manifest.json"}
    assert (folder / "audio_metrics.csv").exists() == (mode == "demo")
    assert read("summary.json")["session_id"] == key
    for name in manifest["artifacts"]:
        if name.endswith(".csv") or name in ("suggestions.json", "student_analytics.json"):
            data = rows(name) if name.endswith(".csv") else read(name)
            assert all(r["session_id"] == key for r in data)
            print(mode, name, len(data))
    assert len(rows("attendance.csv")) == 5 and len(rows("class_timeline.csv")) == 60
    assert all(s["evidence"] and s["why"] and s["time_range"] for s in read("suggestions.json"))
    learners = read("student_analytics.json")
    assert len(learners) == 5
    assert any(s["engagement"] and s["engagement"]["timeline"] and s["notes"] for s in learners)
    assert not any(word in json.dumps(learners).lower() for word in ("leaderboard", "rank", "grade", "percentile"))
    scores = rows("participant_engagement.csv")
    weights = read("config_used.json")["weights_with_audio" if mode == "demo" else "weights_visual_only"]
    assert {r["level"] for r in scores} == {"low","moderate","high"}
    for row in scores:
        components = json.loads(row["components"])
        score = float(row["engagement"])
        assert 0 <= score <= 100 and set(components) == set(weights)
        assert abs(100 * sum(weights[k]*v for k,v in components.items()) - score) < .11
    print(folder.name, "PASS: identity, modality, labels, evidence, summaries and recomputed scores")

