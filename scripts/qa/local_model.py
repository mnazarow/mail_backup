"""Проверка локального ONNX Runtime без загрузки весов и без доступа к переписке."""
from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
from copy import deepcopy
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper
from tokenizers import Tokenizer, models, pre_tokenizers

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from mailarchiver import attachtext, insight_text, search, semantic
from mailarchiver.config import DEFAULTS, Config
from mailarchiver.errors import ValidationError
from mailarchiver.models import Account
from mailarchiver.service import Services


def _model(folder, *, changed=False):
    # Три вектора с заданным сходством проверяют усреднение с маской и сортировку.
    tok = Tokenizer(models.WordLevel({"[PAD]": 0, "[UNK]": 1, "счёт": 2, "оплата": 3, "поезд": 4,
                                     "накладная": 5, "PAYMENT": 6}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    if not changed:
        tok.save(str(folder / "tokenizer.json"))
    weights = np.array([[7, 7], [0, 0], [1, 0], [1, 0], [0, 1], [1, 1], [1, 0]], dtype=np.float32)
    if changed:
        weights[3] = [0, 1]
    graph = helper.make_graph(
        [helper.make_node("Gather", ["weights", "input_ids"], ["embeddings"])],
        "qa",
        [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["N", "S"])],
        [helper.make_tensor_value_info("embeddings", TensorProto.FLOAT, ["N", "S", 2])],
        initializer=[numpy_helper.from_array(weights, name="weights")])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=8)
    onnx.checker.check_model(model)
    onnx.save_model(model, folder / "new.onnx")
    (folder / "new.onnx").replace(folder / "model.onnx")


def _insert(svc, aid, uid, subject, text, attachment=None):
    msg = EmailMessage()
    msg["Subject"], msg["From"] = subject, "qa@example.test"
    msg["Message-ID"] = f"<{aid}.{uid}@example.test>"
    msg.set_content(text)
    if attachment:
        data, kind, ext = attachment
        msg.add_attachment(data, maintype=kind, subtype=ext, filename="scan." + ext)
    path, sha, size = svc.store.store_message(aid, "INBOX", "/", uid, msg.as_bytes())
    svc.db.add_message_index_batch([(aid, "INBOX", 1, uid, msg["Message-ID"], size, "2026-01-01T00:00:00+00:00",
                                     "", path, sha, subject, msg["From"], int(bool(attachment)))])


def _ocr(svc):
    import font_roboto
    from PIL import Image, ImageDraw, ImageFont

    if not all(attachtext.ocr_available().values()):
        raise RuntimeError("Для --ocr нужны tesseract (eng) и pdftoppm")
    # И в PNG, и в PDF искомое слово есть только в пикселях.
    aid = svc.db.create_account(Account(name="OCR", host="example.test", username="ocr"))
    with Image.new("RGB", (1200, 400), "white") as img:
        ImageDraw.Draw(img).text((100, 100), "PAYMENT", "black", font=ImageFont.truetype(font_roboto.Roboto, 120))
        for uid, (kind, ext) in enumerate((("image", "png"), ("application", "pdf")), 1):
            data = io.BytesIO()
            img.save(data, format=ext.upper(), resolution=200)
            _insert(svc, aid, uid, ext, "document", (data.getvalue(), kind, ext))
    assert search.index_pending(svc)["indexed"] == 2
    assert semantic.index(svc) == 2
    items = semantic.find(svc, "счёт", account_id=aid)["items"]
    assert sorted(x["subject"] for x in items) == ["pdf", "png"], items
    assert all(x["field"] == "attach" and "PAYMENT" in x["excerpt"] and x["score"] == 1 for x in items)
    print("OK: real Tesseract + pdftoppm → PNG and scanned PDF in ONNX results")


def _archive(svc, folder, ocr):
    a, b = [svc.db.create_account(Account(name=u, host="example.test", username=u)) for u in ("one", "two")]
    _insert(svc, a, 1, "Документ", "слово " * 1300 + "оплата")
    _insert(svc, a, 2, "поезд", "расписание")
    _insert(svc, b, 1, "накладная", "доставка")
    assert search.index_pending(svc)["indexed"] == 3
    assert semantic.needs_pass(svc) and semantic.index(svc) == 3
    assert not semantic.needs_pass(svc) and semantic.index(svc) == 0
    assert semantic.status(svc)["method"] == "ONNX"
    svc.db.close_all()
    insight_text._model.cache_clear()
    result = semantic.find(svc, "счёт")
    assert result["examined"] == 3
    first, second = result["items"]
    assert first["field"] == "body" and first["excerpt"].endswith("оплата")
    assert second["field"] == "subject" and second["excerpt"] == "накладная"
    np.testing.assert_allclose([first["score"], second["score"]], [1, 2**-0.5], atol=1e-6)
    assert semantic.find(svc, "счёт", account_id=b)["items"] == [second]
    assert not semantic.find(svc, "неизвестно")["items"]
    dense = "x " * 260 + "оплата " + "x " * 120
    _insert(svc, a, 3, "Граница", dense)
    assert search.index_pending(svc)["indexed"] == semantic.index(svc) == 1
    assert insight_text._semantic("счёт", [dense]) == ("onnx", [1.0])
    for fast in (False, True):
        hits = semantic.find(svc, "счёт", hybrid=fast)["items"]
        assert any(hit["subject"] == "Граница" and "оплата" in hit["excerpt"] for hit in hits)
    if ocr:
        _ocr(svc)
    # Замена весов под тем же именем должна сбросить и индекс, и кэш ONNX Runtime.
    _model(folder, changed=True)
    # Другой процесс мог уже сбросить индекс, но не кэш этого процесса.
    assert insight_text._semantic("счёт", ["оплата"]) == ("onnx", [0.0])
    try:
        semantic.find(svc, "счёт")
    except ValidationError:
        pass
    else:
        raise AssertionError("Старая версия индекса доступна после замены модели")
    assert semantic.index(svc) == svc.db.count_messages()
    assert not semantic.find(svc, "счёт", account_id=a)["items"]
    assert semantic.find(svc, "счёт", account_id=b)["items"] == [second]
    print("OK: persistent ONNX search, excerpts, account scope, model replacement")


def _run(folder, ocr):
    _model(folder)
    settings = deepcopy(DEFAULTS)
    settings["paths"]["data_dir"] = str(folder / "archive")
    settings["search"].update(enabled=True, semantic=True, ocr=ocr, ocr_lang="eng")
    cfg = Config(settings)
    if cfg.db_url:
        raise RuntimeError("Для проверки нужна временная SQLite")
    cfg.ensure_dirs()
    docs = ["оплата", "поезд", "накладная", "оплата поезд"]*7
    docs.append("счёт " * 256 + "поезд " * 256)
    method, scores = insight_text._semantic("счёт", docs)
    assert method == "onnx" and len(scores) == len(docs)
    np.testing.assert_allclose(scores, [1, 0, 2**-0.5, 2**-0.5]*7 + [1], atol=1e-6)
    insight_text._model.cache_clear()
    print("OK: local ONNX, pooling, padding, truncation, 3 batches, cosine scores")
    svc = Services(cfg)
    try:
        svc.setup()
        _archive(svc, folder, ocr)
    finally:
        svc.stop()


def run(folder, *, ocr=False):
    folder = Path(folder).resolve()
    with patch.dict(os.environ, MAILARCHIVER_INSIGHTS_MODEL=str(folder), MAILARCHIVER_DATABASE_URL="", MA_TEST_PG=""):
        try:
            _run(folder, ocr)
        finally:
            insight_text._model.cache_clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ocr", action="store_true", help="Проверить OCR. Нужны Tesseract (eng) и pdftoppm.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ma-onnx-") as tmp:
        run(Path(tmp), ocr=args.ocr)
