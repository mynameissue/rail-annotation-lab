"""Compare detector forecasts against independent, held-out quiz answers."""
from argparse import ArgumentParser
from collections import Counter, defaultdict
import csv
from itertools import chain
import json
import math
from pathlib import Path
import re
from statistics import median
import unicodedata

from study_server import ANNOUNCEMENTS, CLASSES, EVENT_TIME


def read_jsonl(path):
    with path.open(encoding="utf-8-sig") as src:
        for line in src:
            if line.strip():
                yield json.loads(line)


def index_answers(rows):
    answers, membership = {}, {}
    for row in rows:
        key, split = row["question_id"], row["split"]
        if key in answers or split not in {"train", "eval", "quarantine"}:
            raise ValueError("Duplicate question or invalid split")
        answers[key] = row
        if split == "quarantine":
            continue
        for part in row["sources"]:
            for field in ("recording_sha256", "ride_group"):
                identity = (field, part[field])
                if membership.setdefault(identity, split) != split:
                    raise ValueError("Recording or ride group crosses the train/eval split")
    return answers


def blind_answer(row):
    if row["status"] != "answered" or row["ground_truth"] != "human_blind":
        return None
    human = row["human"]
    if human["confidence"] == "unclear" or any(human.get(flag) for flag in ("used_context", "seen_sensor", "exposed")):
        return None
    return human["answer"]


def station(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"\s+", "", value).removesuffix("駅")


def labels_for(row, answer, forecast):
    kind = row["type"]
    shown = row["sources"][0]
    if kind == "classify":
        heard = set(answer["labels"])
        parts = row["human"].get("listened_s", [])
        full = bool(parts) and parts[0] >= shown["end_s"] - shown["start_s"] - .451
        # Incomplete playback and unclear sound cannot turn missed selections into negatives.
        negative_known = full and "no_identifiable_sound" not in heard
        flags = forecast.get("labels", {})
        present = {name for name, value in flags.items() if value is True}
        absent = {name for name, value in flags.items() if value is False}
        for name in sorted((present | absent) & (CLASSES - {"no_identifiable_sound"})):
            if name in heard or negative_known:
                yield name, name in heard, name in present, None
        for name, group in (("any_announcement", ANNOUNCEMENTS), ("any_door", {"door_open", "door_close", "door_warning"})):
            positive = bool(heard & group)
            if (positive or negative_known) and (present & group or group <= absent):
                yield name, positive, bool(present & group), None
    if kind in {"station", "classify"} and answer.get("station") and "station" in forecast:
        predicted = forecast["station"]
        if predicted is not None and (not isinstance(predicted, str) or not station(predicted)):
            raise ValueError("A station forecast requires a name or an explicit null abstention")
        same = bool(predicted) and station(predicted) == station(answer["station"])
        yield "station_name", True, same, None
        if predicted and not same:
            # A wrong name misses the reference and adds a spurious name.
            yield "station_name", False, True, None
    if kind == "event" and forecast.get("decision") in {"yes", "no"}:
        target, guess = answer["decision"] == "yes", forecast["decision"] == "yes"
        human_at, predicted_at = answer.get("at_s"), forecast.get("at_s")
        delay = None
        if target and guess and human_at is not None and predicted_at is not None:
            if (type(predicted_at) not in (int, float) or not math.isfinite(predicted_at)
                    or not shown["start_s"] <= predicted_at <= shown["end_s"]):
                raise ValueError("Predicted event time must be inside the source clip")
            delay = predicted_at - human_at
        yield "event_" + row["event"], target, guess, delay
    if kind == "compare" and forecast.get("decision") in {"same", "different"}:
        yield "same_acoustic_pattern", answer["decision"] == "same", forecast["decision"] == "same", None


def evaluate(answers, forecasts):
    references = {q: a for q, row in answers.items() if row["split"] == "eval" and (a := blind_answer(row)) is not None}
    stats, delays, offered = defaultdict(Counter), defaultdict(list), defaultdict(set)
    seen = set()
    for item in forecasts:
        method, key = item["method"], item["question_id"]
        if not isinstance(method, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", method):
            raise ValueError("Method IDs must use short, anonymous names")
        if (method, key) in seen or key not in answers:
            raise ValueError("Duplicate forecast or unknown question")
        seen.add((method, key))
        recorded = item.get("labels", {})
        if not isinstance(recorded, dict) or any(k not in CLASSES or type(v) is not bool for k, v in recorded.items()):
            raise ValueError("Label forecasts must be explicit true/false values")
        if key not in references:
            continue
        offered[method].add(key)
        row = answers[key]
        for metric, actual, predicted, delay in labels_for(row, references[key], item):
            for selection in ("all", row["selection"]):
                slot = method, selection, metric
                stats[slot][("tp" if predicted else "fn") if actual else ("fp" if predicted else "tn")] += 1
                if delay is not None:
                    delays[slot].append(delay)
    results = []
    for (method, selection, metric), counts in sorted(stats.items()):
        tp, fp, fn, tn = (counts[k] for k in ("tp", "fp", "fn", "tn"))
        lag = delays[(method, selection, metric)]
        results.append({"method": method, "selection": selection, "metric": metric,
                        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
                        "precision": tp / (tp + fp) if tp + fp else None,
                        "recall": tp / (tp + fn) if tp + fn else None,
                        "timed_matches": len(lag),
                        "median_delay_s": round(median(lag), 3) if lag else None,
                        "median_abs_delay_s": round(median(map(abs, lag)), 3) if lag else None})
    return {"held_out_blind_answers": len(references),
            "held_out_blind_by_selection": dict(Counter(answers[key]["selection"] for key in references)),
            "question_coverage_by_method": {m: len(qs) for m, qs in sorted(offered.items())},
            "metrics": results}


def export_events(answers, out):
    groups = defaultdict(set)
    for row in answers.values():
        if row["split"] == "quarantine" or row["event"] not in EVENT_TIME:
            continue
        answer = blind_answer(row)
        if answer and answer.get("decision") == "yes" and "at_s" in answer:
            recording = row["sources"][0]["recording_id"]
            if not re.fullmatch(r"r-[0-9a-f]{16}", recording):
                raise ValueError("Invalid recording ID")
            groups[(row["split"], recording)].add((answer["at_s"], row["event"]))
    for (split, recording), events in groups.items():
        folder = out / split
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / (recording + ".csv")).open("w", newline="", encoding="utf-8") as target:
            writer = csv.writer(target)
            writer.writerow(["kind", "offset_s"])
            writer.writerows((kind, time) for time, kind in sorted(events))
    return sum(map(len, groups.values()))


def main():
    cmd = ArgumentParser(description=__doc__)
    cmd.add_argument("answers", type=Path)
    cmd.add_argument("--predictions", type=Path, action="append", default=[])
    cmd.add_argument("--events-dir", type=Path, help="New private directory for recording-level event CSVs")
    args = cmd.parse_args()
    try:
        answers = index_answers(read_jsonl(args.answers))
        summary = evaluate(answers, chain.from_iterable(read_jsonl(p) for p in args.predictions))
        if args.events_dir:
            args.events_dir.mkdir(parents=True, exist_ok=False)
            summary["exported_timed_events"] = export_events(answers, args.events_dir)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        cmd.exit(2, f"Evaluation could not read or validate its inputs ({type(exc).__name__}).\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
