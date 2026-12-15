"""Измерение точности и полноты подсказок. Только размеченные тексты, без доступа к архиву."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from mailarchiver import insight_language, insight_text

LABELS = ("complaint", "urgent", "promise", "unresolved", "leaving")
DEFAULT = Path(__file__).with_name("insight_labels.json")


def _predict(row):
    text, body = insight_language.message_text(row.get("subject"), row.get("body"))
    message = dict(card_id=1, id=1, account_id=1, folder="INBOX", ts=1, dir=1, subject=row.get("subject"),
                   body=body, owner="", waiting_since=None, state="new")
    result = insight_text._annotate(message, text, 1, timezone.utc)
    return {label for label in LABELS if result["promises" if label == "promise" else label]}


def evaluate(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Нужен непустой массив примеров.")
    scores = {k: {"tp": 0, "fp": 0, "fn": 0} for k in LABELS}
    mistakes = []
    for index, row in enumerate(rows, 1):
        if (not isinstance(row, dict) or not isinstance(row.get("labels"), list)
                or any(label not in LABELS for label in row["labels"])
                or any(not isinstance(row.get(field, ""), str) for field in ("subject", "body"))
                or not (row.get("subject") or row.get("body"))):
            raise ValueError(f"Неверная разметка примера №{index}.")
        expected, predicted = set(row["labels"]), _predict(row)
        if predicted != expected:
            mistakes.append({"row": index, "missing": sorted(expected - predicted), "extra": sorted(predicted - expected)})
        for k in expected | predicted:
            scores[k]["tp" if k in predicted and k in expected else "fp" if k in predicted else "fn"] += 1
    result = {}
    for name, score in scores.items():
        positives = score["tp"] + score["fp"]
        relevant = score["tp"] + score["fn"]
        result[name] = {**score, "precision": round(score["tp"] / positives, 4) if positives else None,
                        "recall": round(score["tp"] / relevant, 4) if relevant else None}
    return {"samples": len(rows), "scores": result, "mistakes": mistakes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("samples", nargs="?", type=Path, default=DEFAULT)
    args = parser.parse_args()
    print(json.dumps(evaluate(json.loads(args.samples.read_text(encoding="utf-8"))), indent=2))
