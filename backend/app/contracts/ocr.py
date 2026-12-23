"""扫描页 OCR：把没有文本层的 PDF 页读回文字行（批次四 T021）。

扫描件（手机拍照、打印后扫描）没有文本层，pdfplumber 抽不出字，整份合同就只能被
拒收。这里补上最后一环：把抽不出文字的页栅格化成图片，交给本地 OCR 识别，再把
识别出的行按 PDF 点坐标喂回解析器——条款切分、编号识别、原文高亮全部复用同一条
链路，不另起一套「扫描件专用」的结构。

选型 RapidOCR（onnxruntime 版）：

- 模型随 wheel 一起安装，装完离线可用，不需要运行时下载；
- 纯 pip 依赖，没有外部二进制（Tesseract 要装系统包，LibreOffice 更大），
  换台机器 ``pip install`` 就能跑；
- CPU 推理够用，单页 200dpi 一般在秒级。

没装这个包时本模块整体降级：``available()`` 返回 False，解析器维持原来的
``SCANNED_PDF`` 拒收，不假装能识别。

坐标约定与解析器一致：bbox 为 PDF 点，原点左上、y 向下（pdfplumber 的 top/bottom），
这样前端的高亮框不需要为 OCR 页另写一套换算。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any

ENGINE_NAME = "rapidocr-onnxruntime"
DEFAULT_DPI = 200
DEFAULT_MIN_SCORE = 0.6

# 同一行的判定容差（PDF 点）：行高的一半左右，识别框上下抖动不该把一行拆成两行
_ROW_TOLERANCE = 6.0


class OcrUnavailable(RuntimeError):
    """OCR 引擎不可用（没装依赖，或模型初始化失败）。"""


@dataclass(frozen=True)
class OcrLine:
    """一行识别结果。``bbox`` 是 PDF 点，原点左上、y 向下。"""

    text: str
    bbox: tuple[float, float, float, float]
    score: float


_LOCK = threading.Lock()
_ENGINE: Any | None = None
_ENGINE_ERROR: str | None = None

# 全角数字/字母与全角句点一律折回半角：编号是条款切分的命门，全角「１．１」认不出来。
# 用 str.maketrans 而不是手写 dict——str.translate 只认「ordinal → 替换」的表，
# 直接传字符键会静默什么都不做。
_WIDTH_FIX = str.maketrans(
    {chr(0xFF10 + index): str(index) for index in range(10)}
    | {chr(0xFF21 + index): chr(0x41 + index) for index in range(26)}
    | {chr(0xFF41 + index): chr(0x61 + index) for index in range(26)}
    | {"．": "."}
)

_SPACE_RE = re.compile(r"[ \t　]+")
_CJK_SPACE_RE = re.compile(r"(?<=[^\x00-\x7f]) (?=[^\x00-\x7f])")

# 只动行首的编号形态，正文里的数字、标点一律不碰
_NUMBERING_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # 「第一条」的「一」常被识别成破折号
    (re.compile(r"^第[—－―-]条"), "第一条"),
    # 条款号里的 1 被识别成 l / I / |：「1.l」应当读成「1.1」
    (re.compile(r"^(\d{1,2})\.\s*[lI|丨](?!\d)"), r"\1.1"),
    # 小数点被识别成逗号
    (re.compile(r"^(\d{1,2})[,，](\d{1,2})(?=\D|$)"), r"\1.\2"),
    # 编号与正文之间丢了空格（已经有空格的不能再补，否则会多出一个空格）
    (re.compile(r"^(\d{1,2}\.\d{1,2})(?![\d\s])"), r"\1 "),
    (re.compile(r"^(\d{1,2})[、.](?!\d)(?=\S)"), r"\g<0> "),
)


def available() -> bool:
    """依赖是否装好。只看能不能导入，不初始化模型（初始化要几秒）。"""
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception:  # noqa: BLE001 - 缺依赖、缺 onnxruntime 都算不可用
        return False
    return True


def engine_error() -> str | None:
    """最近一次初始化失败的原因；没失败过返回 None。"""
    return _ENGINE_ERROR


def reset_engine() -> None:
    """丢掉已初始化的引擎（测试里换桩用）。"""
    global _ENGINE, _ENGINE_ERROR
    with _LOCK:
        _ENGINE = None
        _ENGINE_ERROR = None


def _engine() -> Any:
    global _ENGINE, _ENGINE_ERROR
    with _LOCK:
        if _ENGINE is None:
            try:
                from rapidocr_onnxruntime import RapidOCR

                _ENGINE = RapidOCR()
                _ENGINE_ERROR = None
            except Exception as exc:
                _ENGINE_ERROR = f"{type(exc).__name__}: {exc}"
                raise OcrUnavailable(
                    f"OCR 引擎不可用（{_ENGINE_ERROR}），安装 {ENGINE_NAME} 后可识别扫描页"
                ) from exc
        return _ENGINE


def normalize_text(raw: str) -> str:
    """把识别出的一行整理成解析器能用的文本。

    只做三件事：折半角、压缩空白、修补行首编号的常见误识。正文不改写——
    OCR 出来的文字本来就不是原文，改得越多越难核对。
    """
    text = (raw or "").translate(_WIDTH_FIX)
    text = _SPACE_RE.sub(" ", text).strip()
    # OCR 会在汉字之间塞空格：「甲方 应 当」；汉字之间的空格没有语义，直接去掉
    text = _CJK_SPACE_RE.sub("", text)
    for pattern, replacement in _NUMBERING_RULES:
        text = pattern.sub(replacement, text, count=1)
    return text.strip()


def order_lines(lines: list[OcrLine]) -> list[OcrLine]:
    """按阅读顺序排序：先按行（自上而下），同一行内再从左到右。"""
    ordered: list[OcrLine] = []
    row: list[OcrLine] = []
    row_top = 0.0
    for line in sorted(lines, key=lambda item: (item.bbox[1], item.bbox[0])):
        if row and line.bbox[1] - row_top > _ROW_TOLERANCE:
            ordered.extend(sorted(row, key=lambda item: item.bbox[0]))
            row = []
        if not row:
            row_top = line.bbox[1]
        row.append(line)
    ordered.extend(sorted(row, key=lambda item: item.bbox[0]))
    return ordered


def recognize_page(
    page: Any, *, dpi: int = DEFAULT_DPI, min_score: float = DEFAULT_MIN_SCORE
) -> list[OcrLine]:
    """识别一页，返回按阅读顺序排好的文字行。

    ``page`` 是 pdfplumber 的 Page。像素框按 ``页面点宽 / 图片像素宽`` 换算回 PDF 点，
    和文本层抽出的 bbox 落在同一个坐标系里。
    """
    import numpy as np

    image = page.to_image(resolution=dpi).original.convert("RGB")
    scale_x = float(page.width) / float(image.width)
    scale_y = float(page.height) / float(image.height)

    # RapidOCR 按 BGR 读图
    array = np.asarray(image, dtype=np.uint8)[:, :, ::-1]
    output = _engine()(array)
    result = output[0] if isinstance(output, tuple) else output

    lines: list[OcrLine] = []
    for item in result or []:
        try:
            box, text, score = item[0], str(item[1]), float(item[2])
        except (IndexError, TypeError, ValueError):
            continue
        if score < min_score:
            continue
        text = normalize_text(text)
        if not text:
            continue
        try:
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
        except (IndexError, TypeError, ValueError):
            continue
        lines.append(
            OcrLine(
                text=text,
                bbox=(
                    round(min(xs) * scale_x, 1),
                    round(min(ys) * scale_y, 1),
                    round(max(xs) * scale_x, 1),
                    round(max(ys) * scale_y, 1),
                ),
                score=round(score, 3),
            )
        )
    return order_lines(lines)
