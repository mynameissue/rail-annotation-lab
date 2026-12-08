"""Build a private listening deck from local recordings, ASR and phone traces."""
import argparse
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
from io import BytesIO
import math
from pathlib import Path
import random
import re

import av
import numpy as np
from faster_whisper.vad import VadOptions, get_speech_timestamps

RATE = 16_000
VERSION = "rail-quiz-1.0"
AUDIO = {".m4a", ".wav", ".mp3", ".ogg", ".opus", ".aac", ".flac"}


def load(path, fallback=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return fallback


def write_json(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temp.replace(path)


def digest(value):
    return sha256(value.encode()).hexdigest()


def data_files(root):
    folders = [root / "recordings", *sorted(root.glob("incoming-taildrop-*"))]
    return sorted({file for folder in folders if folder.is_dir() for file in folder.rglob("*")
                   if file.is_file() and (file.suffix.lower() in AUDIO or file.name.startswith("ride-experiment"))})


def fingerprint(root):
    return [[str(p.relative_to(root)), p.stat().st_size, p.stat().st_mtime_ns] for p in data_files(root)]


def traces(paths):
    sessions = {}
    for path in paths:
        if not path.name.startswith("ride-experiment") or path.stat().st_size > 8 * 1024 * 1024:
            continue
        ride = []
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or type(row.get("atMs")) is not int:
                    continue
            except ValueError:
                continue
            if row.get("event") == "start":
                ride = [row]
            elif ride:
                ride.append(row)
                if row.get("event") == "end":
                    if sum(row.get("event") == "sample" for row in ride) >= 20:
                        sessions[ride[0]["atMs"]] = ride
                    ride = []
    return list(sessions.values())


def start_time(path, duration):
    with av.open(str(path), mode="r") as media:
        value = media.metadata.get("creation_time") or next(
            (s.metadata.get("creation_time") for s in media.streams.audio if s.metadata.get("creation_time")), None)
    if not value:
        return None
    try:
        created = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return created.timestamp() - duration if created.tzinfo is not None else None
    except ValueError:
        return None


def decode_audio(path):
    # Match the local analysis pipeline, including PyAV builds without metadata_errors.
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    with BytesIO() as buffer:
        with av.open(str(path), mode="r") as audio:
            for frame in audio.decode(audio=0):
                for output in resampler.resample(frame):
                    buffer.write(output.to_ndarray().tobytes())
            for output in resampler.resample(None):
                buffer.write(output.to_ndarray().tobytes())
        pcm = np.frombuffer(buffer.getvalue(), dtype=np.int16).astype(np.float32)
    return pcm / 32768


def collect(paths):
    recordings = []
    seen = set()
    for path in paths:
        if path.suffix.lower() not in AUDIO:
            continue
        with path.open("rb") as stream:
            sha = sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(chunk)
        key = sha.hexdigest()
        if key in seen:
            continue
        audio = decode_audio(path)
        duration = len(audio) / RATE
        if duration < 3:
            continue
        seen.add(key)
        recordings.append({"id": "r-" + key[:16], "hash": key, "duration": duration,
                           "start": start_time(path, duration), "audio": audio})
    return recordings


def associate(recordings, runs, previous):
    # Nearby pieces are grouped conservatively because a call can split a recording.
    ordered = sorted(recordings, key=lambda r: (r["start"] is None, r["start"] or 0, r["id"]))
    groups, recent_end = [], -math.inf
    for item in ordered:
        start = item["start"]
        if not groups or (start is None) != (groups[-1][0]["start"] is None) or (
                start is not None and start > recent_end + 900):
            groups.append([])
            recent_end = -math.inf
        groups[-1].append(item)
        if start is not None:
            recent_end = max(recent_end, start + item["duration"])
    order = sorted(groups, key=lambda g: digest(g[0]["hash"]))
    default_eval = {g[0]["id"] for g in order[: max(1, len(order) // 4)]} if len(order) > 1 else set()
    prior = previous.get("recordings", {})
    for group in groups:
        histories = [prior[r["id"]] for r in group if r["id"] in prior]
        splits = {r["split"] for r in histories}
        split = "quarantine" if len(splits) > 1 else next(iter(splits), "eval" if group[0]["id"] in default_eval else "train")
        group_id = min((p["group"] for p in histories), default="ride-" + group[0]["hash"][:14])
        for item in group:
            item.update(group=group_id, split=split)
            matches = []
            if item["start"] is not None:
                for ride in runs:
                    overlap = min(item["start"] + item["duration"], ride[-1]["atMs"] / 1000) - max(
                        item["start"], ride[0]["atMs"] / 1000)
                    if overlap >= 10:
                        matches.append((overlap, ride))
            item["trace"] = matches[0][1] if len(matches) == 1 else []


def existing_reviews(root, item):
    reviews = []
    for path in sorted((root / "results").glob(item["hash"][:16] + "-*")):
        rows = load(path / "segments.json", [])
        meta = load(path / "summary.json", {})
        if meta.get("audio_sha256") != item["hash"] or not isinstance(rows, list):
            continue
        reviews.append((meta, [r for r in rows if isinstance(r, dict) and r.get("text") and
                               type(r.get("start")) in (int, float) and type(r.get("end")) in (int, float)]))
    return reviews


def band_rows(root, item):
    for path in sorted((root / "results").glob(item["hash"][:16] + "-*")):
        file = path / "acoustics.csv"
        if not file.is_file():
            continue
        try:
            with file.open(encoding="utf-8-sig", newline="") as handle:
                vals = [(float(row["at_s"]), float(row["rms_dbfs"]), float(row["low_ratio"]),
                         float(row["high_ratio"]), float(row["tone_ratio"]))
                        for row in csv.DictReader(handle)]
            if vals:
                return np.asarray(vals[::2])
        except (ValueError, KeyError):
            continue
    audio = item["audio"]
    width = RATE // 2
    frequencies = np.fft.rfftfreq(width, 1 / RATE)
    w = np.hanning(width)
    rows = []
    for start in range(0, len(audio) - width + 1, width):
        frame = audio[start:start + width]
        p = abs(np.fft.rfft(frame * w)) ** 2
        in_band = p[(frequencies >= 35) & (frequencies < 4000)]
        total = max(float(in_band.sum()), 1e-10)
        rows.append(((start + width / 2) / RATE, 20 * np.log10(max(1e-7, float(np.sqrt(np.mean(frame ** 2))))),
                     p[(frequencies >= 35) & (frequencies < 320)].sum() / total,
                     p[(frequencies >= 1400) & (frequencies < 4000)].sum() / total,
                     p[(frequencies >= 320) & (frequencies < 4000)].max() / total))
    return np.asarray(rows)


def bounds(center, duration, length):
    begin = max(0, min(center - length / 2, duration - length))
    return round(begin, 3), round(min(duration, begin + length), 3)


def clip(item, center, length):
    start, end = bounds(center, item["duration"], length)
    return {"recording": item["id"], "start_s": start, "end_s": end,
            "id": digest(f"{item['hash']}:{start:.3f}:{end:.3f}")[:24]}


def positions(values, amount, distance=10):
    selected = []
    for row in values:
        if all(abs(row[0] - prior[0]) >= distance for prior in selected):
            selected.append(row)
        if len(selected) == amount:
            break
    return selected


def question(item, center, typ, method, *, length=7, priority=1.0, selection="priority",
             event=None, prediction=None, theme=None, second=None):
    main = clip(item, center, length)
    context = clip(item, center, length + 12)
    main["context"] = {k: context[k] for k in ("id", "start_s", "end_s")}
    parts = [main] if second is None else [main, second]
    identity = f"{typ}:{event}:" + ":".join(s["id"] for s in parts)
    value = {"id": "q-" + digest(identity)[:20], "type": typ, "parts": parts, "method": method,
             "priority": round(priority, 3), "selection": selection, "prediction": prediction or {},
             "theme": theme or typ, "event": event, "generator": VERSION}
    if typ == "event" and item["trace"]:
        rows = item["trace"]
        value["sensor"] = [
            [round(row["atMs"] / 1000 - item["start"] - main["start_s"], 2), rms]
            for row in rows if row.get("event") == "sample" and
            main["start_s"] <= row["atMs"] / 1000 - item["start"] <= main["end_s"]
            and isinstance(rms := row.get("motionRmsMps2", row.get("linearAccelerationMps2")), (int, float))
        ]
    return value


def candidates(root, item):
    dur = item["duration"]
    rng = random.Random(item["hash"])
    qs = []
    for i in range(5):
        moment = dur * (i + rng.uniform(.12, .88)) / 5
        qs.append(question(item, moment, "classify", "stratified_uniform", selection="random",
                           priority=.0, length=6, theme="classification"))
    reviews = existing_reviews(root, item)
    ordinary = [s for m, rows in reviews if m.get("station_bias") == "none" and
                m.get("decoder") == "default" for s in rows]
    alternatives = [s for m, rows in reviews if m.get("station_bias") == "none" and
                    m.get("decoder") != "default" for s in rows]
    biased = [s for m, rows in reviews if m.get("station_bias") == "hotwords" for s in rows]
    speech = get_speech_timestamps(item["audio"], VadOptions(threshold=.36, min_speech_duration_ms=450))
    centers = []
    for seg in ordinary + alternatives:
        text = seg["text"].strip()
        center = (seg["start"] + seg["end"]) / 2
        if not text or not 0 <= center <= dur:
            continue
        kind = "next" if re.search(r"次は|次の停車|next station|next stop", text, re.I) else (
            "arrival" if re.search(r"まもなく|到着|arriv", text, re.I) else "announcement")
        disagreement = not any(abs((other["start"] + other["end"]) / 2 - center) < 6 for other in ordinary)
        if biased and not any(abs((other["start"] + other["end"]) / 2 - center) < 9 and
                              other.get("station_matches") == seg.get("station_matches") for other in biased):
            disagreement = True
        evidence = {"class": kind, "text": text[:420], "disagreement": disagreement,
                    "station_candidates": seg.get("station_matches", [])[:6]}
        centers.append((center, "asr_disagreement" if disagreement else "asr_segment",
                        3.8 if disagreement else 3.0, evidence))
    for seg in speech:
        sec = (seg["start"] + seg["end"]) / (2 * RATE)
        if all(abs(sec - entry[0]) > 5 for entry in centers):
            centers.append((sec, "vad_without_transcript", 3.7, {"class": "speech", "asr_failed": True}))
    centers = positions(sorted(centers, key=lambda v: -v[2]), 7)
    for index, (center, method, priority, evidence) in enumerate(centers):
        qs.append(question(item, center, "classify", method, priority=priority, prediction=evidence,
                           theme="announcement", length=8 if index % 2 else 9))
        if index < 3:
            qs.append(question(item, center, "station", method, priority=priority - .35,
                               prediction=evidence, theme="station", length=11))
        if index < 2 and evidence.get("text"):
            qs.append(question(item, center, "transcript", method, priority=priority - .9,
                               prediction=evidence, theme="transcript", length=10))

    features = band_rows(root, item)
    acoustics = []
    if len(features):
        floor = float(np.median(features[:, 1]))
        strongest = []
        for i in range(1, len(features)):
            t, level, low, high, tone = features[i]
            rise = level - features[i - 1, 1]
            if level >= floor + 3 and (rise >= 5 or tone >= .22):
                strongest.append((float(t), float(max(0, rise) + tone * 22), float(tone), float(high)))
        acoustics = positions(sorted(strongest, key=lambda v: -v[1]), 6, 12)
        opts = ("door_warning", "melody", "door_close", "door_open")
        for index, (center, score, tone, high) in enumerate(acoustics):
            kind = "melody" if tone >= .26 and index == 0 else opts[index % len(opts)]
            qs.append(question(item, center, "event", "acoustic_transient_or_tone", length=6,
                               event=kind, priority=2.7, prediction={"possible_event": kind,
                                   "tone_share": round(tone, 3), "high_band_share": round(high, 3)}, theme="acoustic_event"))
        noise = positions(sorted(((float(row[0]), float(row[1])) for row in features
                                  if row[0] > 3 and row[0] < dur - 3), key=lambda v: v[1]), 2, 18)
        for center, _ in noise:
            qs.append(question(item, center, "classify", "low_energy_control", length=6, priority=1.3,
                               prediction={"possible_non_speech": True}, theme="negative_control"))
    for index, row in enumerate(item["trace"]):
        tag = row.get("event")
        if tag not in {"arrival_marker", "stop", "departure"}:
            continue
        sec = row["atMs"] / 1000 - item["start"]
        if not 2 <= sec <= dur - 2:
            continue
        if tag == "arrival_marker":
            for name, delta in (("stop", -2), ("door_open", 2), ("door_close", 8)):
                qs.append(question(item, sec+delta, "event", "arrival_marker_estimated_offset",
                                   length=9, priority=4.2 if name == "stop" else 3.9, event=name,
                                   prediction={"proposed_event": name, "estimated_offset": True}, theme="sensor_audio"))
        elif tag == "departure" or not any(s.get("event") == "arrival_marker" and
                                            abs(s["atMs"]-row["atMs"]) < 30_000 for s in item["trace"]):
            qs.append(question(item, sec, "event", "unconfirmed_phone_motion", priority=4.1, event=tag,
                               prediction={"possible_between_stops": tag == "stop", "estimated_offset": True},
                               length=10, theme="sensor_audio"))
    signal = [(row["atMs"] / 1000 - item["start"], row.get("motionRmsMps2"))
              for row in item["trace"] if row.get("event") == "sample" and not row.get("walkingEvidence")]
    changes = [(signal[i][0], float(signal[i + 1][1] - signal[i - 2][1]))
               for i in range(2, len(signal) - 1)
               if 3 <= signal[i][0] <= dur - 3 and signal[i + 1][0] - signal[i - 2][0] <= 7 and
               all(isinstance(rms, (int, float)) for _, rms in signal[i - 2:i + 2])]
    if changes:
        for event, (center, delta) in (("acceleration", max(changes, key=lambda r: r[1])),
                                        ("deceleration", min(changes, key=lambda r: r[1]))):
            if abs(delta) >= .2 and (delta > 0) == (event == "acceleration"):
                qs.append(question(item, center, "event", "rms_trend", event=event, priority=2.9,
                                   prediction={"rms_delta": round(delta, 2)}, theme="sensor_audio"))
    for first, last in ((0, 1), (1, 2)):
        if len(acoustics) <= last:
            continue
        a, b = acoustics[first], min(acoustics[last:], key=lambda z: abs(z[2] - acoustics[first][2]) + abs(z[3] - acoustics[first][3]))
        p = question(item, a[0], "compare", "band_similarity_pair", priority=2.4, length=5,
                     second=clip(item, b[0], 5), prediction={"similar_by_band": abs(a[2]-b[2]) < .13}, theme="pattern")
        qs.append(p)
    return qs


def encode(item, part, folder):
    path = folder / (part["id"] + ".m4a")
    if path.is_file():
        return
    temp = path.with_suffix(".m4a.tmp")
    samples = item["audio"][round(part["start_s"] * RATE):round(part["end_s"] * RATE)]
    with av.open(str(temp), mode="w", format="mp4", options={"movflags": "faststart"}) as out:
        stream = out.add_stream("aac", rate=RATE)
        stream.layout = "mono"
        stream.bit_rate = 32_000
        frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(samples, dtype=np.float32)[None, :],
                                          format="fltp", layout="mono")
        frame.sample_rate = RATE
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    temp.replace(path)


def generate(root, dest):
    dest.mkdir(parents=True, exist_ok=True)
    clips = dest / "clips"
    clips.mkdir(exist_ok=True)
    before = fingerprint(root)
    previous = load(dest / "deck.json", {}) or {}
    paths = data_files(root)
    recordings = collect(paths)
    if not recordings:
        raise ValueError("No source recordings were ready")
    if before != fingerprint(root):
        raise RuntimeError("Source files changed during the scan")
    associate(recordings, traces(paths), previous)
    lookup = {r["id"]: r for r in recordings}
    saved = dict(previous.get("recordings", {}))
    saved.update({r["id"]: {k: r[k] for k in ("hash", "duration", "group", "split")} for r in recordings})
    qs = {q["id"]: q for q in previous.get("questions", [])}
    for item in recordings:
        for q in candidates(root, item):
            qs[q["id"]] = q
            for part in q["parts"]:
                rec = lookup[part["recording"]]
                encode(rec, part, clips)
                if part.get("context"):
                    encode(rec, part["context"], clips)
    deck = {"schema": 1, "generator": VERSION, "generated_at": datetime.now(timezone.utc).isoformat(),
            "recordings": saved, "questions": list(qs.values()), "fingerprint": before}
    if before != fingerprint(root):
        raise RuntimeError("Source files changed during generation")
    write_json(dest / "deck.json", deck)
    from collections import Counter
    return {"recordings": len(recordings), "questions": len(qs),
            "types": Counter(q["type"] for q in qs.values()),
            "selection": Counter(q["selection"] for q in qs.values()),
            "splits": Counter(r["split"] for r in saved.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(generate(args.source.resolve(), args.data.resolve()), ensure_ascii=False))


if __name__ == "__main__":
    main()
