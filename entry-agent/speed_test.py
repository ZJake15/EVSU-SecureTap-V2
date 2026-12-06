"""The automatic speed test - how fast the real gate answers real people.

Switched on and off with the "Speed test" button in the gate monitor's
status bar (ui.py). While it's on, every face that comes into view on the
entrance or exit camera gets its own stopwatch:

    starts  - the first photo the gate took that had this face in it (its
              capture moment). Faces beyond Settings' "Ignore faces farther
              than" never reach the gate monitor, so far-away passers-by
              never start one.
    stops   - the answer for this face that is FINAL, as it reaches the
              gate monitor just before it's drawn (the screen redraws every
              ~66 ms): a name (Recognized), Unknown, Spoof, Not enrolled, or
              "tap your card". Same rule as the capstone test mode
              (test_mode._outcome): a record number came back, i.e. the
              voting agreed, or a card tap was asked for.
    no result - no final answer within TIME_LIMIT_SECONDS, or the face left
              the camera's view before one came. Counted on its own, never
              in the average.

Unlike the capstone test mode it only watches: the gate's frames are NOT
marked as test frames, so every entry is a real entry (attendance counts).

One row per face goes to a CSV in data folder/gate-speed-test/<start time>/,
with a small photo of the face (photos/) so whoever runs the test can check
afterwards whether the name was right. The photos stay on this computer.

Faces are followed from photo to photo much as the backend does it
(backend/logs/motion.py): each face is paired with the nearest face of the
same camera's earlier photos, if it's within MAX_JUMP_WIDTHS face widths
and about the same size.

on_frame is called from the scan threads (one per camera), tick / start /
stop / snapshot from the Tk thread - all under one lock. The CSV and photos
are written on a thread of their own, so the scan never waits on the disk.
"""

import csv
import math
import queue
import statistics
import threading
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path

TIME_LIMIT_SECONDS = 10.0
# A face not seen for this long has left (a photo or two can miss a face that
# turns away for a moment).
LOST_AFTER_SECONDS = 1.5
# The furthest a face can move between two photos and still be the same face,
# and how much its size may change. Stricter than the backend's 3 widths: in a
# queue, the next person often steps up where the last one stood moments
# after they left, and must get a stopwatch of their own.
MAX_JUMP_WIDTHS = 1.5
MAX_SIZE_CHANGE = 1.5  # bigger / smaller width
# A face seen in fewer photos than this that leaves without an answer isn't
# counted - one stray photo (a poster, a reflection) isn't a person.
MIN_PHOTOS_FOR_NO_RESULT = 2
PHOTO_SIZE = 160  # the longest side of each saved face photo, in pixels

CAMERA_NAMES = {"entry": "Entrance", "exit": "Exit"}
NO_RESULT = "No result"

FIELDS = [
    "number", "date", "time", "camera", "result", "seconds", "name", "id_number",
    "already_logged_earlier", "photos_checked", "last_message", "why_no_result", "photo",
]


def outcome(item):
    """The final result an answer carries for a face, or None while it's
    still being decided - the same rule as test_mode._outcome, in plain
    words."""
    if item.get("tiebreak_required"):
        return "Card tap asked"
    if item.get("retry") or item.get("log_id") is None:
        return None
    if item.get("success"):
        return "Recognized"
    if item.get("spoof_suspected"):
        return "Spoof"
    if item.get("refused") == "not_enrolled":
        return "Not enrolled"
    return "Unknown"


def _message(item):
    """What the gate showed on this face's box while still deciding."""
    if item.get("occlusion_suspected"):
        return "Please uncover your face"
    return item.get("hint") or "Checking..."


def _who(item):
    """Who an answer is about: the ID number of a recognized person, else
    the record number (an Unknown or Spoof keeps its record while the same
    face stays in view)."""
    person = item.get("student_or_employee_id")
    if person and (item.get("success") or item.get("refused") == "not_enrolled"):
        return ("person", person)
    if item.get("log_id") is not None:
        return ("record", item.get("log_id"))
    return None


def _shape(box):
    return (box["left"] + box["right"]) / 2.0, (box["top"] + box["bottom"]) / 2.0, max(1.0, box["right"] - box["left"])


def _seconds(value):
    return f"{value:.2f}"


class SpeedTest:
    def __init__(self, folder):
        self.folder = Path(folder)
        self._lock = threading.Lock()
        self.running = False
        self.session_folder = None
        self._tracks = {}  # camera -> [track, ...]
        self._writes = None
        self._writer = None
        self._reset_counts()

    def _reset_counts(self):
        self._number = 0
        self._times = []  # seconds, answered faces only
        self._times_by_camera = {}
        self._results = Counter()
        self._no_result_why = Counter()
        self._last = None  # (seconds or None, result, camera) of the newest row
        self._started_at = None

    # -- switching on and off (Tk thread) -------------------------------------------
    def start(self):
        """Raises OSError if the results folder can't be made."""
        with self._lock:
            if self.running:
                return
            started = datetime.now()
            folder = self.folder / started.strftime("%Y-%m-%d_%H-%M-%S")
            (folder / "photos").mkdir(parents=True, exist_ok=True)
            with open(folder / "speed_test.csv", "w", newline="", encoding="utf-8-sig") as file:
                csv.DictWriter(file, fieldnames=FIELDS).writeheader()
            self.session_folder = folder
            self._reset_counts()
            self._started_at = started
            self._tracks = {}
            self._writes = queue.Queue()
            self._writer = threading.Thread(target=self._write_loop, args=(folder, self._writes), daemon=True)
            self._writer.start()
            self.running = True

    def stop(self):
        """Switches it off and returns the summary (see summary_lines). Faces
        still being decided when it's switched off aren't counted - the test
        ended, not the gate."""
        with self._lock:
            if not self.running:
                return None
            self.running = False
            self._tracks = {}
            writes, writer = self._writes, self._writer
            summary = self._summary(datetime.now())
        writes.put(None)
        writer.join(timeout=5)
        self._write_summary_file(summary)
        return summary

    # -- photos from the scan loops (scan threads) ----------------------------------
    def on_frame(self, camera, t_frame, t_answer, response, image_bytes):
        """One answer from the backend for one camera's photo. t_frame: when
        the photo was taken, t_answer: when its answer arrived (both
        time.perf_counter)."""
        if not self.running:
            return
        items = [item for item in response.get("results", []) if item.get("box")]
        with self._lock:
            if not self.running:
                return
            tracks = self._tracks.setdefault(camera, [])
            self._expire(camera, tracks, t_answer)
            unclaimed = list(tracks)
            for item in items:
                x, y, width = _shape(item["box"])
                nearby = [t for t in unclaimed
                          if math.hypot(t["x"] - x, t["y"] - y) / max(width, t["width"]) <= MAX_JUMP_WIDTHS
                          and max(width, t["width"]) / min(width, t["width"]) <= MAX_SIZE_CHANGE]
                track = min(nearby, key=lambda t: math.hypot(t["x"] - x, t["y"] - y), default=None)
                if track is None:
                    track = {"start": t_frame, "photos": 0, "done": False, "message": ""}
                    tracks.append(track)
                else:
                    unclaimed.remove(track)
                track.update(x=x, y=y, width=width, seen=t_answer, image=image_bytes, box=item["box"])
                result = outcome(item)
                if track["done"]:
                    self._after_answer(camera, track, item, result, t_frame, t_answer)
                    continue
                track["photos"] += 1
                if result is None:
                    track["message"] = _message(item)
                    if t_answer - track["start"] >= TIME_LIMIT_SECONDS:
                        self._record(camera, track, None, t_answer, "waited 10 s")
                    continue
                self._record(camera, track, item, t_answer)

    def _after_answer(self, camera, track, item, result, t_frame, t_answer):
        """A face whose answer is already written, still in view - usually the
        same person standing there. But the next person in a queue can step
        into the very spot moments after the last one left: once this spot
        goes back to "Checking...", that moment is remembered, and an answer
        for a DIFFERENT person gets its own row, timed from it. (If that
        newcomer never gets an answer, nothing is written - it can't be told
        from the first person turning their head.)"""
        if result is None:
            newcomer = track.setdefault("newcomer", {"start": t_frame, "photos": 0, "done": False, "message": ""})
            newcomer["photos"] += 1
            newcomer["message"] = _message(item)
            return
        who = _who(item)
        newcomer = track.pop("newcomer", None)
        if who is None or who == track.get("who"):
            return  # the same person
        newcomer = newcomer or {"start": t_frame, "photos": 0, "done": False, "message": ""}
        newcomer.update(photos=newcomer["photos"] + 1, image=track["image"], box=track["box"])
        if t_answer - newcomer["start"] < TIME_LIMIT_SECONDS:
            self._record(camera, newcomer, item, t_answer)
        track["who"] = who

    def tick(self):
        """Called by the gate monitor a few times a second: faces that left,
        or waited past the time limit, are written - even while a camera
        sends nothing."""
        now = time.perf_counter()
        with self._lock:
            if not self.running:
                return
            for camera, tracks in self._tracks.items():
                self._expire(camera, tracks, now)

    def _expire(self, camera, tracks, now):
        for track in list(tracks):
            if not track["done"] and now - track["start"] >= TIME_LIMIT_SECONDS:
                self._record(camera, track, None, now, "waited 10 s")
            if now - track["seen"] > LOST_AFTER_SECONDS:
                tracks.remove(track)
                if not track["done"] and track["photos"] >= MIN_PHOTOS_FOR_NO_RESULT:
                    self._record(camera, track, None, now, "left the camera view")

    def _record(self, camera, track, item, t_end, why=""):
        """One finished face - called under the lock."""
        track["done"] = True
        if item is not None:
            track["who"] = _who(item)
        self._number += 1
        result = outcome(item) if item is not None else NO_RESULT
        seconds = t_end - track["start"] if item is not None else None
        self._results[result] += 1
        if seconds is None:
            self._no_result_why[why] += 1
        else:
            self._times.append(seconds)
            self._times_by_camera.setdefault(camera, []).append(seconds)
        self._last = (seconds, result, CAMERA_NAMES.get(camera, camera))
        now = datetime.now()
        item = item or {}
        named = result in ("Recognized", "Not enrolled")
        photo = f"photos/{self._number:04d}.jpg"
        row = {
            "number": self._number,
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "camera": CAMERA_NAMES.get(camera, camera),
            "result": result,
            "seconds": _seconds(seconds) if seconds is not None else "",
            "name": (item.get("person_name") or "") if named else "",
            "id_number": (item.get("student_or_employee_id") or "") if named else "",
            "already_logged_earlier": ("yes" if item.get("deduped") else "no") if item else "",
            "photos_checked": track["photos"],
            "last_message": track["message"] if result == NO_RESULT else "",
            "why_no_result": why,
            "photo": photo,
        }
        self._writes.put((row, track.get("image"), track.get("box")))

    # -- what the screen shows (Tk thread) ------------------------------------------
    def snapshot(self):
        """For the corner box: {"count", "average", "last", "no_result"}."""
        with self._lock:
            return {
                "count": self._number,
                "average": statistics.fmean(self._times) if self._times else None,
                "last": self._last,
                "no_result": self._results[NO_RESULT],
            }

    def _summary(self, ended):
        times = sorted(self._times)
        return {
            "folder": str(self.session_folder),
            "started": self._started_at,
            "ended": ended,
            "people": self._number,
            "answered": len(times),
            "no_result": self._results[NO_RESULT],
            "no_result_why": dict(self._no_result_why),
            "average": statistics.fmean(times) if times else None,
            "median": statistics.median(times) if times else None,
            "fastest": times[0] if times else None,
            "slowest": times[-1] if times else None,
            "within_1s": sum(1 for t in times if t <= 1.0),
            "within_2s": sum(1 for t in times if t <= 2.0),
            "within_3s": sum(1 for t in times if t <= 3.0),
            "results": dict(self._results),
            "by_camera": {CAMERA_NAMES.get(camera, camera): (len(values), statistics.fmean(values))
                          for camera, values in self._times_by_camera.items() if values},
        }

    # -- the disk (writer thread) ------------------------------------------------------
    def _write_loop(self, folder, writes):
        while True:
            job = writes.get()
            if job is None:
                return
            row, image_bytes, box = job
            try:
                if not self._save_photo(folder / row["photo"], image_bytes, box):
                    row["photo"] = ""
                with open(folder / "speed_test.csv", "a", newline="", encoding="utf-8-sig") as file:
                    csv.DictWriter(file, fieldnames=FIELDS).writerow(row)
            except Exception:
                traceback.print_exc()  # a row lost is better than the gate monitor stopping

    @staticmethod
    def _save_photo(path, image_bytes, box):
        if not image_bytes or not box:
            return False
        try:
            import cv2
            import numpy as np

            image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                return False
            height, width = image.shape[:2]
            margin_x = (box["right"] - box["left"]) * 0.3
            margin_y = (box["bottom"] - box["top"]) * 0.3
            left, top = max(0, int(box["left"] - margin_x)), max(0, int(box["top"] - margin_y))
            right, bottom = min(width, int(box["right"] + margin_x)), min(height, int(box["bottom"] + margin_y))
            if right <= left or bottom <= top:
                return False
            face = image[top:bottom, left:right]
            scale = PHOTO_SIZE / max(face.shape[:2])
            if scale < 1:
                face = cv2.resize(face, (max(1, round(face.shape[1] * scale)), max(1, round(face.shape[0] * scale))),
                                  interpolation=cv2.INTER_AREA)
            return bool(cv2.imwrite(str(path), face, [cv2.IMWRITE_JPEG_QUALITY, 85]))
        except Exception:
            traceback.print_exc()
            return False

    def _write_summary_file(self, summary):
        try:
            Path(summary["folder"], "summary.txt").write_text("\n".join(summary_lines(summary)) + "\n",
                                                              encoding="utf-8")
        except (OSError, KeyError):
            traceback.print_exc()


def summary_lines(summary):
    """The summary in plain lines - for summary.txt and the summary window."""
    def secs(value):
        return f"{value:.2f} s" if value is not None else "-"

    answered = summary["answered"]

    def share(count):
        return f"{count} of {answered} ({round(100 * count / answered)}%)" if answered else "-"

    started, ended = summary["started"], summary["ended"]
    lines = [
        "SecureTap gate speed test",
        f"From {started:%Y-%m-%d %H:%M:%S} to {ended:%H:%M:%S}",
        "",
        f"People timed:      {summary['people']}",
        f"Got an answer:     {answered}",
        f"No result:         {summary['no_result']}",
    ]
    for why, count in sorted(summary["no_result_why"].items()):
        lines.append(f"   {why}: {count}")
    lines += [
        "",
        f"Average time:      {secs(summary['average'])}",
        f"Middle time:       {secs(summary['median'])}",
        f"Fastest:           {secs(summary['fastest'])}",
        f"Slowest:           {secs(summary['slowest'])}",
        f"Within 1 second:   {share(summary['within_1s'])}",
        f"Within 2 seconds:  {share(summary['within_2s'])}",
        f"Within 3 seconds:  {share(summary['within_3s'])}",
        "",
        "Answers:",
    ]
    for result, count in sorted(summary["results"].items(), key=lambda pair: -pair[1]):
        lines.append(f"   {result}: {count}")
    if summary["by_camera"]:
        lines.append("")
        lines.append("By camera (answered only):")
        for camera, (count, average) in summary["by_camera"].items():
            lines.append(f"   {camera}: {count} people, average {secs(average)}")
    lines += [
        "",
        "Time = from the first photo the gate took with the face in it, to the final",
        "answer reaching the gate screen. Middle time = half were faster, half slower.",
    ]
    return lines
