"""Private, single-owner quiz service. Bind only to loopback behind Tailscale Serve."""
from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from urllib.parse import urlsplit

WEB = Path(__file__).resolve().parent
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"), "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/quiz.js": ("quiz.js", "text/javascript; charset=utf-8"), "/quiz.css": ("quiz.css", "text/css; charset=utf-8"),
          "/editor.html": ("editor.html", "text/html; charset=utf-8")}
CLASSES = {"next", "arrival", "announcement", "door_open", "door_close", "door_warning", "melody", "running",
           "conversation", "other", "no_identifiable_sound"}
ANNOUNCEMENTS = {"next", "arrival", "announcement"}
TYPES = {"classify", "station", "transcript", "event", "compare"}
RESOLVED = {"answered", "unheard", "skipped"}
EVENT_TIME = {"stop", "departure", "door_open", "door_close"}


class Conflict(Exception):
    def __init__(self, current):
        self.current = current


def now():
    return datetime.now(timezone.utc).isoformat()


def text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("invalid text")
    return value.strip()


def public_question(q):
    def clip(p):
        span = p["end_s"] - p["start_s"]
        context = p.get("context")
        return {"url": "./clip/" + p["id"] + ".m4a", "seconds": round(span, 3),
                "context": "./clip/" + context["id"] + ".m4a" if context else None}
    return {"id": q["id"], "type": q["type"], "parts": [clip(p) for p in q["parts"]],
            "event": q.get("event"), "timed": q.get("event") in EVENT_TIME,
            "canCompareText": q["type"] == "transcript" and bool(q["prediction"].get("text")),
            "canShowSensor": bool(q.get("sensor"))}


def normalized(q, payload, prior, reveal=False):
    if not isinstance(payload, dict):
        raise ValueError("invalid answer")
    st = payload.get("status")
    raw = payload.get("answer", {})
    conf = payload.get("confidence")
    if not isinstance(raw, dict) or conf not in (None, "certain", "likely", "unclear"):
        raise ValueError("invalid confidence or answer")
    used_context = prior.get("used_context", False) or payload.get("used_context") is True
    seen_sensor = prior.get("seen_sensor", False) or payload.get("seen_sensor") is True
    exposed = prior.get("exposed", False)
    blind = prior.get("independent")
    kind = q["type"]
    received = payload.get("listened_s", [])
    if not isinstance(received, list) or len(received) > len(q["parts"]) or any(
            type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in received):
        raise ValueError("invalid listening progress")
    old_times = prior.get("listened_s", [])
    spans = [part["end_s"] - part["start_s"] for part in q["parts"]]
    listened = [round(min(span, max(received[i] if i < len(received) else 0,
                                   old_times[i] if i < len(old_times) else 0)), 3)
                for i, span in enumerate(spans)]
    full = all(amount >= span - .451 for amount, span in zip(listened, spans))
    if (reveal or st == "answered") and min(listened) < .4:
        raise ValueError("play each short clip before answering")
    if reveal:
        if kind != "transcript" or not q["prediction"].get("text"):
            raise ValueError("no suggested text")
        if exposed:
            return {k: prior[k] for k in ("status", "answer", "confidence", "used_context", "seen_sensor", "exposed", "independent", "listened_s")}
        first = text(raw.get("heard", ""), 420)
        return {"status": "draft", "answer": {"heard": first}, "confidence": None,
                "used_context": used_context, "seen_sensor": seen_sensor, "exposed": True,
                "independent": {"status": "heard" if first else "unheard", "text": first}, "listened_s": listened}

    if st not in {"answered", "unheard", "skipped", "deferred"}:
        raise ValueError("invalid status")
    answer = {}
    if st == "answered":
        if kind == "classify":
            labels = raw.get("labels")
            if not isinstance(labels, list) or not labels or any(not isinstance(x, str) or x not in CLASSES for x in labels):
                raise ValueError("select at least one sound")
            labels = sorted(set(labels))
            if "no_identifiable_sound" in labels and (len(labels) > 1 or not full):
                raise ValueError("incompatible choices")
            answer = {"labels": labels}
            if ANNOUNCEMENTS & set(labels):
                answer.update(station=text(raw.get("station", ""), 60), heard=text(raw.get("heard", ""), 180))
        elif kind == "station":
            station = text(raw.get("station", ""), 60)
            if not station:
                raise ValueError("station is empty")
            answer = {"station": station}
        elif kind == "transcript":
            heard = text(raw.get("heard", ""), 420)
            checked = text(raw.get("checked", ""), 420)
            if not heard and not (exposed and checked):
                raise ValueError("transcript is empty")
            if not exposed:
                blind = {"status": "heard", "text": heard}
            answer = {"heard": blind["text"], "checked": checked if exposed else "",
                      "full": raw.get("full") is True}
        elif kind in {"event", "compare"}:
            decision = raw.get("decision")
            if decision not in (("yes", "no") if kind == "event" else ("same", "different")):
                raise ValueError("invalid decision")
            if kind == "event" and decision == "no" and not full:
                raise ValueError("finish the clip before recording a negative")
            answer = {"decision": decision}
            offset = raw.get("offset_s")
            if offset is not None:
                part = q["parts"][0]
                if kind != "event" or decision != "yes" or q["event"] not in EVENT_TIME or (
                        type(offset) not in (int, float) or not math.isfinite(offset) or
                        not 0 <= offset <= part["end_s"] - part["start_s"] + .001):
                    raise ValueError("invalid event time")
                answer.update(offset_s=round(offset, 3), at_s=round(part["start_s"] + offset, 3))
        else:
            raise ValueError("invalid question type")
    elif kind == "transcript" and st == "unheard" and not exposed:
        blind = {"status": "unheard", "text": ""}
    return {"status": st, "answer": answer, "confidence": conf if st == "answered" else None,
            "independent": blind, "exposed": exposed, "used_context": used_context, "seen_sensor": seen_sensor, "listened_s": listened}


def ordered_questions(questions, answers):
    counts = Counter(q["theme"] for q in questions if answers.get(q["id"], {}).get("status") == "answered" and
                     q.get("split") == "train")
    drafts, deferred, random_pool, priority = [], [], [], []
    for q in questions:
        mode = answers.get(q["id"], {}).get("status")
        if mode in RESOLVED or q.get("split") == "quarantine":
            continue
        if mode == "draft":
            drafts.append(q)
        elif mode == "deferred":
            deferred.append(q)
        elif q["selection"] == "random":
            random_pool.append(q)
        else:
            priority.append(q)
    random_pool.sort(key=lambda q: q["id"])
    priority.sort(key=lambda q: (-(q["priority"] - 0.45 * counts[q["theme"]] if q["split"] == "train"
                                  else q["priority"]), q["id"]))
    result = drafts[:]
    # Start with an informative question; the second and then every fourth come from random sampling.
    selected = 0
    while priority or random_pool:
        prefer_random = selected % 4 == 1 or not priority
        pool = random_pool if prefer_random and random_pool else priority
        result.append(pool.pop(0))
        selected += 1
    return [q["id"] for q in result + deferred]


class Study:
    def __init__(self, folder):
        self.folder = folder
        self.db = folder / "answers.sqlite3"
        self.lock = threading.RLock()
        self.cached = None
        with closing(self.open()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS answers (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS revisions (id TEXT, revision INTEGER, body TEXT NOT NULL, "
                         "PRIMARY KEY (id, revision))")
            conn.commit()

    def open(self):
        return sqlite3.connect(self.db, timeout=5)

    def deck(self):
        path = self.folder / "deck.json"
        stamp = path.stat().st_mtime_ns
        if self.cached is None or self.cached[0] != stamp:
            d = json.loads(path.read_text(encoding="utf-8"))
            record = d["recordings"]
            qs = {}
            clips = set()
            for q in d["questions"]:
                splits = {record[p["recording"]]["split"] for p in q["parts"]}
                if q["type"] not in TYPES or len(splits) != 1:
                    continue
                q["split"] = next(iter(splits))
                qs[q["id"]] = q
                for part in q["parts"]:
                    clips.add(part["id"])
                    if part.get("context"):
                        clips.add(part["context"]["id"])
            self.cached = (stamp, d, qs, clips)
        return self.cached[1:]

    @staticmethod
    def current(conn):
        return {key: json.loads(value) for key, value in conn.execute("SELECT id, body FROM answers")}

    def state(self):
        with self.lock, closing(self.open()) as conn:
            d, qs, _ = self.deck()
            saved = self.current(conn)
            for key, answer in saved.items():
                if answer.get("exposed") and key in qs and qs[key]["type"] == "transcript":
                    answer["suggestion"] = qs[key]["prediction"].get("text", "")
            return {"schema": 1, "generated": d["generated_at"], "questions": [public_question(q) for q in qs.values()],
                    "saved": saved, "order": ordered_questions(list(qs.values()), saved)}

    def record(self, payload, reveal=False):
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or type(payload.get("revision")) is not int:
            raise ValueError("invalid request")
        with self.lock, closing(self.open()) as conn:
            _, qs, _ = self.deck()
            q = qs[payload["id"]]
            row = conn.execute("SELECT body FROM answers WHERE id=?", (q["id"],)).fetchone()
            prior = json.loads(row[0]) if row else {"revision": 0}
            value = normalized(q, payload, prior, reveal)
            same = row and all(prior.get(k) == v for k, v in value.items())
            if prior["revision"] != payload["revision"] and not same:
                raise Conflict(prior)
            if not same:
                saved = {**value, "revision": prior["revision"] + 1, "answered_at": now()}
                body = json.dumps(saved, ensure_ascii=False)
                with conn:
                    conn.execute("INSERT INTO answers VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                                 (q["id"], body))
                    conn.execute("INSERT INTO revisions VALUES (?,?,?)", (q["id"], saved["revision"], body))
            else:
                saved = prior
            try:
                self.export(conn)
                exported = True
            except OSError:
                exported = False
            ret = {**saved, "snapshot_ok": exported}
            if ret.get("exposed") and q["type"] == "transcript":
                ret["suggestion"] = q["prediction"].get("text", "")
            return ret

    def export(self, conn=None):
        with self.lock:
            if conn is None:
                with closing(self.open()) as connection:
                    return self.export(connection)
            deck, qs, _ = self.deck()
            saved = self.current(conn)
            path = self.folder / "answers.jsonl"
            temp = path.with_suffix(".jsonl.tmp")
            with temp.open("w", encoding="utf-8", newline="\n") as out:
                for q in qs.values():
                    response = saved.get(q["id"])
                    originals = [
                        {"recording_id": p["recording"], "recording_sha256": deck["recordings"][p["recording"]]["hash"],
                         "ride_group": deck["recordings"][p["recording"]]["group"],
                         "start_s": p["start_s"], "end_s": p["end_s"]}
                        for p in q["parts"]
                    ]
                    item = {"question_id": q["id"], "type": q["type"], "event": q.get("event"),
                            "sources": originals, "split": q["split"],
                            "selection": q["selection"], "method": q["method"], "generator": q["generator"],
                            "ai_prior": q["prediction"], "theme": q["theme"],
                            "human": response, "status": response["status"] if response else "unanswered",
                            "ground_truth": ("human_assisted" if response["exposed"] or response["seen_sensor"] or response["used_context"]
                                             else "human_blind") if response and response["status"] == "answered" else None}
                    out.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
            temp.replace(path)
            return path


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def headers_for(self, code, mime, size, extra=()):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()

    def reply(self, code, value, head=False):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.headers_for(code, "application/json; charset=utf-8", len(body))
        if not head:
            self.wfile.write(body)

    def permitted(self):
        config = self.server.config
        if self.headers.get("Host", "").lower() != config["host"]:
            return False
        if config["local_test"]:
            return True
        logins = self.headers.get_all("Tailscale-User-Login", [])
        return len(logins) == 1 and compare_digest(logins[0].lower().encode(), config["owner"].encode())

    def read_file(self, filename, mime, head, audio=False):
        length = filename.stat().st_size
        start, finish = 0, length - 1
        range_header = self.headers.get("Range") if audio else None
        extra = [("Accept-Ranges", "bytes")] if audio else []
        status = 200
        if range_header:
            match = re.fullmatch(r"bytes=(\d{0,15})-(\d{0,15})", range_header)
            if match and match[1]:
                start = int(match[1])
                finish = min(finish, int(match[2])) if match[2] else finish
            elif match and match[2] and int(match[2]) > 0:
                start = max(0, length - int(match[2]))
            else:
                start = length
            if start > finish or start >= length:
                self.headers_for(416, mime, 0, [("Content-Range", f"bytes */{length}")])
                return
            status = 206
            extra.append(("Content-Range", f"bytes {start}-{finish}/{length}"))
        if filename.name == "answers.jsonl":
            extra.append(("Content-Disposition", 'attachment; filename="answers.jsonl"'))
        self.headers_for(status, mime, finish - start + 1, extra)
        if not head:
            with filename.open("rb") as stream:
                if status == 200:
                    shutil.copyfileobj(stream, self.wfile, 32_768)
                else:
                    stream.seek(start)
                    self.wfile.write(stream.read(finish - start + 1))

    def do_HEAD(self):
        self.get(head=True)

    def do_GET(self):
        self.get(head=False)

    def get(self, head):
        if not self.permitted():
            self.reply(403, {"error": "owner_access_required"}, head)
            return
        study = self.server.study
        path = urlsplit(self.path).path
        try:
            if path in ASSETS:
                file, mime = ASSETS[path]
                self.read_file(WEB / file, mime, head)
            elif path == "/api/study":
                self.reply(200, study.state(), head)
            elif path == "/api/export.jsonl":
                with study.lock:
                    self.read_file(study.export(), "application/x-ndjson; charset=utf-8", head)
            elif clip := re.fullmatch(r"/clip/([0-9a-f]{24})\.m4a", path):
                with study.lock:
                    _, _, allowed = study.deck()
                if clip[1] not in allowed:
                    raise KeyError(path)
                folder = (study.folder / "clips").resolve()
                file = (folder / (clip[1] + ".m4a")).resolve()
                if file.parent != folder:
                    raise KeyError(path)
                self.read_file(file, "audio/mp4", head, audio=True)
            elif sensor := re.fullmatch(r"/api/sensor/(q-[0-9a-f]{20})", path):
                with study.lock:
                    _, questions, _ = study.deck()
                    points = questions[sensor[1]].get("sensor", [])
                self.reply(200, {"estimated": True, "points": points}, head)
            else:
                raise KeyError(path)
        except (KeyError, FileNotFoundError):
            self.reply(404, {"error": "not_found"}, head)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self):
        if not self.permitted() or self.headers.get("Origin") != self.server.config["origin"] or (
                self.headers.get_content_type() != "application/json" or self.headers.get("X-Rail-Quiz") != "1"):
            self.reply(403, {"error": "owner_origin_required"})
            return
        path = urlsplit(self.path).path
        if path not in {"/api/answer", "/api/reveal"}:
            self.reply(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16_384:
                raise ValueError("invalid body length")
            payload = json.loads(self.rfile.read(length))
            saved = self.server.study.record(payload, reveal=path == "/api/reveal")
            self.reply(200, saved)
        except KeyError:
            self.reply(404, {"error": "question_not_found"})
        except Conflict as conflict:
            self.reply(409, {"error": "revision_conflict", "current": conflict.current})
        except (ValueError, UnicodeError):
            self.reply(400, {"error": "invalid_answer"})
        except (BrokenPipeError, ConnectionResetError):
            return


def watch(source, dest):
    from make_deck import fingerprint, generate, load
    previous = None
    while True:
        time.sleep(45)
        try:
            index = fingerprint(source)
            current = load(dest / "deck.json", {}) or {}
            if index == previous and index != current.get("fingerprint"):
                generate(source, dest)
            previous = index
        except (OSError, ValueError, RuntimeError):
            # A file can be arriving. Keep serving the last complete manifest.
            previous = None


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--watch", type=Path, metavar="PRIVATE_SOURCE")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    port = int(config["port"])
    parsed = urlsplit(config["origin"])
    config["host"] = parsed.netloc.lower()
    config["local_test"] = config.get("local_test") is True
    if config["local_test"]:
        if config["origin"] != f"http://127.0.0.1:{port}":
            parser.error("test origin must be loopback")
    elif parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".ts.net") or (
            not config.get("owner") or parsed.path or parsed.username):
        parser.error("expected a private Tailscale HTTPS origin and authorizing owner")
    config["owner"] = config.get("owner", "").lower()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.config, server.study = config, Study(args.data.resolve())
    server.study.export()
    if args.watch:
        threading.Thread(target=watch, args=(args.watch.resolve(), args.data.resolve()), daemon=True).start()
    print("Private quiz backend ready.", flush=True)
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
