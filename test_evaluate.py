"""Regression checks for research export, held-out aggregation, and known negatives."""
import unittest

from evaluate import evaluate, index_answers
from study_server import normalized


def row(key, source, group, answer, *, kind="classify", event=None, split="eval",
        status="answered", truth="human_blind", listened=6, selection="random"):
    return {"question_id": key, "split": split, "status": status, "type": kind, "event": event,
            "selection": selection, "ground_truth": truth, "sources": [
                {"recording_id": "r-" + source[:16], "recording_sha256": source, "ride_group": group,
                 "start_s": 10.0, "end_s": 16.0}],
            "human": {"answer": answer, "confidence": None, "listened_s": [listened]}}


def forecast(key, **fields):
    return {"method": "candidate-a", "question_id": key, **fields}


def score(result, metric, selection="all"):
    return next(r for r in result["metrics"] if r["metric"] == metric and r["selection"] == selection)


class EvaluationTests(unittest.TestCase):
    def test_recording_and_ride_groups_cannot_cross_splits(self):
        a = row("a", "a"*64, "ride1", {}, split="train")
        for other in (row("b", "a"*64, "ride2", {}), row("b", "b"*64, "ride1", {})):
            with self.subTest(other=other["sources"]), self.assertRaises(ValueError):
                index_answers([a, other])

    def test_only_independent_confirmed_eval_answers_are_scored(self):
        rows = [row("a", "a"*64, "r1", {"labels": ["next"]}),
                row("b", "b"*64, "r2", {"labels": ["next"]}, split="train"),
                row("c", "c"*64, "r3", {"labels": ["next"]}, truth="human_assisted"),
                row("d", "d"*64, "r4", {}, status="unheard", truth=None),
                row("e", "e"*64, "r5", {}, status="skipped", truth=None),
                row("f", "f"*64, "r6", {"labels": ["next"]}, split="quarantine"),
                row("g", "g"*64, "r7", {"labels": ["next"]})]
        rows[-1]["human"]["confidence"] = "unclear"
        output = evaluate(index_answers(rows), [forecast(r["question_id"], labels={"next": True}) for r in rows])
        self.assertEqual(output["held_out_blind_answers"], 1)
        self.assertEqual(score(output, "next")["tp"], 1)
        self.assertEqual(score(output, "any_announcement", "random")["precision"], 1)

    def test_partial_or_unclear_listening_adds_no_negative_examples(self):
        rows = [row("a", "a"*64, "r1", {"labels": ["running"]}, listened=1.1),
                row("b", "b"*64, "r2", {"labels": ["no_identifiable_sound"]})]
        output = evaluate(index_answers(rows), [forecast(r["question_id"], labels={"next": True, "running": False}) for r in rows])
        self.assertEqual([(r["metric"], r["fn"]) for r in output["metrics"]], [("running", 1), ("running", 1)])

    def test_explicit_negative_is_scored_and_unreported_dimension_is_skipped(self):
        answers = index_answers([row("a", "a"*64, "r1", {"labels": ["running"]}),
                                 row("b", "a"*64, "r1", {"labels": ["next"]}, selection="priority")])
        result = evaluate(answers, [forecast("a", labels={"arrival": True, "next": False}),
                                    forecast("b", labels={"next": False})])
        self.assertEqual(score(result, "next")["fn"], 1)
        self.assertEqual(score(result, "next")["tn"], 1)
        self.assertEqual(score(result, "arrival")["fp"], 1)
        self.assertIsNone(score(result, "arrival")["recall"])
        any_announcement = score(result, "any_announcement")
        self.assertEqual((any_announcement["fp"], any_announcement["fn"]), (1, 0))

    def test_station_normalization_and_wrong_station(self):
        answers = index_answers([row("a", "a"*64, "r1", {"station": "代々木駅"}, kind="station"),
                                 row("b", "a"*64, "r1", {"station": "目白"}, kind="station")])
        result = evaluate(answers, [forecast("a", station=" 代々木 "), forecast("b", station="別の駅")])
        summary = score(result, "station_name")
        self.assertEqual((summary["tp"], summary["fp"], summary["fn"]), (1, 1, 1))

    def test_event_delay_comes_only_from_timed_matches(self):
        answers = index_answers([row("a", "a"*64, "r1", {"decision": "yes", "at_s": 12.0}, kind="event", event="door_open"),
                                 row("b", "a"*64, "r1", {"decision": "no"}, kind="event", event="door_open"),
                                 row("c", "a"*64, "r1", {"decision": "yes"}, kind="event", event="door_open")])
        result = evaluate(answers, [forecast("a", decision="yes", at_s=13.2),
                                    forecast("b", decision="no"), forecast("c", decision="yes")])
        summary = score(result, "event_door_open")
        self.assertEqual((summary["tn"], summary["tp"], summary["timed_matches"], summary["median_delay_s"]), (1, 2, 1, 1.2))
        with self.assertRaises(ValueError):
            evaluate(answers, [forecast("a", decision="yes", at_s=28)])

    def test_empty_labels_and_empty_forecasts_have_no_metrics(self):
        answers = index_answers([row("a", "a"*64, "r1", {}, status="unanswered", truth=None)])
        result = evaluate(answers, [])
        self.assertEqual(result["held_out_blind_answers"], 0)
        self.assertEqual(result["metrics"], [])


class ListeningTests(unittest.TestCase):
    def test_absence_requires_a_nearly_complete_clip(self):
        q = {"type": "event", "event": "stop", "parts": [{"start_s": 10.0, "end_s": 16.0}]}
        payload = {"status": "answered", "answer": {"decision": "no"}, "listened_s": [5.4]}
        with self.assertRaises(ValueError):
            normalized(q, payload, {})
        self.assertEqual(normalized(q, {**payload, "listened_s": [5.6]}, {})["answer"]["decision"], "no")

    def test_suggestion_captures_independent_response_before_revision(self):
        q = {"type": "transcript", "prediction": {"text": "候補"}, "parts": [{"start_s": 10.0, "end_s": 16.0}]}
        exposed = normalized(q, {"answer": {"heard": "独立回答"}, "listened_s": [3.0]}, {}, reveal=True)
        revised = normalized(q, {"status": "answered", "answer": {"heard": "上書き", "checked": "修正"}}, exposed)
        self.assertEqual(revised["answer"], {"heard": "独立回答", "checked": "修正", "full": False})
        self.assertTrue(revised["exposed"])
