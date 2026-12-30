"""The latest processing report for a document."""

import json
from collections import Counter
from datetime import datetime, timezone
from time import monotonic

MAX_IMAGE_DETAILS = 100


class ProcessingReport:
    def __init__(self):
        self.started = monotonic()
        self.stage_started = self.started
        self.last_checkpoint = self.started
        self.last_image_count = 0
        self.data = {
            "status": "processing", "stage": "reading",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "stages_ms": {}, "text_characters": 0, "text_chunks": 0,
            "image_references": 0, "image_total": 0, "images": {},
            "vectors": {"target": 0, "text": 0, "image": 0},
            "storage": {"mysql": False, "qdrant": None},
        }

    def enter(self, stage):
        now = monotonic()
        self.data["stages_ms"][self.data["stage"]] = round((now - self.stage_started) * 1000)
        self.data["stage"] = stage
        self.stage_started = now

    def images(self, outcomes):
        counts = Counter(item.status for item in outcomes)
        self.data["images"] = {
            "success": counts["success"], "failed": counts["failed"], "skipped": counts["skipped"],
            "pending": self.data["image_total"] - len(outcomes),
        }
        issues = sorted((item for item in outcomes if item.reason), key=lambda item: item.number)
        self.data["image_errors"] = [
            {"number": item.number, "section": item.ref.section[:500], "stage": item.stage, "reason": item.reason}
            for item in issues[:MAX_IMAGE_DETAILS]
        ]
        self.data["image_errors_omitted"] = max(0, len(issues) - MAX_IMAGE_DETAILS)

    def image_checkpoint_due(self, count):
        now = monotonic()
        if count - self.last_image_count < 5 and now - self.last_checkpoint < 10:
            return False
        self.last_image_count = count
        self.last_checkpoint = now
        return True

    def finish(self, status, message):
        stage = self.data["stage"]
        self.enter(stage)
        now = monotonic()
        self.data.update(
            status=status, message=message,
            finished_at=datetime.now(timezone.utc).isoformat(),
            duration_ms=round((now - self.started) * 1000),
        )

    def encode(self):
        return json.dumps(self.data, ensure_ascii=False)


def report_summary(row):
    raw = row.pop("process_report")
    report = json.loads(raw) if raw else None
    row["process"] = ({key: report.get(key) for key in ("status", "stage", "image_total", "images", "vectors")}
                      if report else None)


def save_checkpoint(store, doc, report):
    with store.transaction() as cur:
        cur.execute("""
            UPDATE document SET process_report = %s
            WHERE id = %s AND lease_token = %s AND lease_until > UTC_TIMESTAMP(6)
        """, (report.encode(), doc["id"], doc["lease"]))
