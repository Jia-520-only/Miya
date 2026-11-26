from io import BytesIO
from unittest.mock import Mock

import pytest

from miya_senses.sensors.screen_aware import ScreenAwareProactive


def test_normalize_ocr_lines_supports_paddle_dict_and_legacy_list():
    polygon = [[0, 0], [100, 0], [100, 20], [0, 20]]
    modern = {
        "rec_polys": [polygon],
        "rec_texts": ["窗口标题"],
        "rec_scores": [0.91],
    }
    assert ScreenAwareProactive._normalize_ocr_lines(modern) == [(polygon, "窗口标题", 0.91)]

    legacy = [[polygon, ("旧版标题", 0.82)]]
    assert ScreenAwareProactive._normalize_ocr_lines(legacy) == [(polygon, "旧版标题", 0.82)]


def test_normalize_ocr_lines_ignores_incomplete_results():
    assert ScreenAwareProactive._normalize_ocr_lines({"rec_texts": ["没有坐标"]}) == []
    assert ScreenAwareProactive._normalize_ocr_lines([{"rec_polys": []}]) == []
    assert ScreenAwareProactive._normalize_ocr_lines(None) == []


def test_ocr_details_handles_missing_score_and_invalid_score(monkeypatch):
    image_module = pytest.importorskip("PIL.Image")
    image = image_module.new("RGB", (120, 40), "white")
    payload = BytesIO()
    image.save(payload, format="PNG")

    engine = Mock()
    engine.predict.return_value = [{
        "rec_polys": [[[0, 0], [100, 0], [100, 20], [0, 20]]],
        "rec_texts": ["测试文字"],
    }]
    sensor = ScreenAwareProactive(ocr_startup_grace_seconds=0)
    sensor._ocr_engine = engine

    text, confidence, blocks = sensor._analyze_with_ocr_details(payload.getvalue())

    assert text == "测试文字"
    assert confidence == 0.0
    assert blocks[0]["box"][1] == [100.0, 0.0]
    engine.predict.assert_called_once()
