"""Проверка локального ONNX Runtime без загрузки весов и без доступа к переписке."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper
from tokenizers import Tokenizer, models, pre_tokenizers

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from mailarchiver import insight_text


def run(folder):
    # Три вектора с заданным сходством проверяют усреднение с маской и сортировку.
    tok = Tokenizer(models.WordLevel({"[PAD]": 0, "[UNK]": 1, "счёт": 2, "оплата": 3, "поезд": 4,
                                     "накладная": 5}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.save(str(folder / "tokenizer.json"))
    weights = np.array([[7, 7], [0, 0], [1, 0], [1, 0], [0, 1], [1, 1]], dtype=np.float32)
    graph = helper.make_graph(
        [helper.make_node("Gather", ["weights", "input_ids"], ["embeddings"])],
        "qa",
        [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["N", "S"])],
        [helper.make_tensor_value_info("embeddings", TensorProto.FLOAT, ["N", "S", 2])],
        initializer=[numpy_helper.from_array(weights, name="weights")])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=8)
    onnx.checker.check_model(model)
    onnx.save_model(model, folder / "model.onnx")
    os.environ["MAILARCHIVER_INSIGHTS_MODEL"] = str(folder)
    docs = ["оплата", "поезд", "накладная", "оплата поезд"]*7
    docs.append("счёт " * 256 + "поезд " * 256)
    method, scores = insight_text._semantic("счёт", docs)
    assert method == "onnx" and len(scores) == len(docs)
    np.testing.assert_allclose(scores, [1, 0, 2**-0.5, 2**-0.5]*7 + [1], atol=1e-6)
    insight_text._model.cache_clear()
    print("OK: local ONNX, pooling, padding, truncation, 3 batches, cosine scores")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ma-onnx-") as tmp:
        run(Path(tmp))
