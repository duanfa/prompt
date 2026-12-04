"""交付匹配脚本的共用部分：常量、输入输出、拒绝语义。

四个脚本（items / observe / score / summary）都从这里取同一套：
    - 同一个 Reject 语义（REJECT <CODE> + 退出码 2）
    - 同一个工作目录布局 <work>/<requestId>/
    - 同一套 JSON 读写与归一化比对

只用标准库，Python 3.10+ 可直接跑。
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_THRESHOLD = 80.0
MAX_TEXT_ITEMS = 5
# 附件个数【没有】常量、也不设上限：数量由上游（灵工）把控，本侧只负责「给几个看几个」。
# 原来的 MAX_MEDIA_ITEMS = 5 已在 0.3.11 删除——上游放宽时本侧无需同步改，避免两处维护。
KIND_VALUES = ("V", "T")
IMAGE_RESULTS = ("MATCH", "MISMATCH", "UNCERTAIN")
TEXT_RESULTS = ("HIT", "MISS", "UNCERTAIN")
CONCLUSIONS = ("MATCH", "MISMATCH", "UNCERTAIN", "MANUAL")
EXIT_REJECT = 2

# 「这句话在对备注/文字说明提要求」的判据词表。刻意不收「提供/附上/体现/列出」——
# 它们多数时候跟图片、资料连用（「提交现场照片需同时体现…」），拿来当判据会把
# 纯图片要求误判成备注要求。
NOTE_REQUIREMENT_WORDS = ("备注", "说明", "注明", "写明", "写清", "标注", "载明", "填写", "文字")

# 「这句话要求看画面」的线索词。0.3.21 起 T 项成了兜底：拆不出 V 的要求都能立 T，
# 但**带画面线索的句子不许进 T**——否则模型可以把该看图的项塞进 T 逃避看图，
# 让整单只剩备注分。这条替代了原来「必须有备注字样才能立 T」的门闩：
# 旧门闩挡住了偷懒，也把「本班次要求滤网已经更换」这类实质要求逼成了丢弃
# （真机 11-17 那单：要求换滤网、备注说没换，系统照样给备注 100%）。
VISUAL_WORDS = (
    "画面", "照片", "图片", "拍摄", "拍到", "可见", "镜头", "视频", "图像", "影像", "截图",
)

# 切句只认句号/问号/叹号。分号不切——「备注需说明：1) 到岗人数；2) 服务时段」是一句话，
# 按分号切开会让后半段丢掉「说明」这个关键词，合法项被误杀。
SENTENCE_BREAKS = "。！？!?"

ITEMS_FILE = "items.json"
OBSERVATIONS_FILE = "observations.json"
TEXT_OBSERVATIONS_FILE = "text-observations.json"
RESULT_FILE = "result.json"
FINAL_FILE = "final.json"


class Reject(Exception):
    """校验不通过：必须由模型修正后重跑，不允许绕过。"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code} {detail}")
        self.code = code
        self.detail = detail


def norm(text: str) -> str:
    """比对用归一化：去空白、全角转半角括号，其余逐字。"""
    text = text.replace("（", "(").replace("）", ")").replace("　", " ")
    return re.sub(r"\s+", "", text)


def sentence_around(text: str, at: int, length: int) -> str:
    """取 at 处片段所在的句子，用于判断这句到底在对谁提要求。"""
    left = 0
    for ch in SENTENCE_BREAKS:
        idx = text.rfind(ch, 0, at)
        if idx >= 0 and idx + 1 > left:
            left = idx + 1
    right = len(text)
    for ch in SENTENCE_BREAKS:
        idx = text.find(ch, at + length)
        if idx >= 0 and idx < right:
            right = idx
    return text[left:right]


def sentence_of(text: str, fragment: str) -> str:
    """fragment 在 text 里所在的那一句；找不到时返回空串。"""
    flat_text = norm(text)
    flat_fragment = norm(fragment)
    at = flat_text.find(flat_fragment)
    if at < 0:
        return ""
    return sentence_around(flat_text, at, len(flat_fragment))


def sentences_of(text: str) -> list[str]:
    """按句号/问号/叹号切句，去掉空句与过短的编号碎片。

    0.3.22 用来自查"有没有整句要求没落成检查项"：句号是要求的天然边界，
    而模型漏拆最常见的形态就是**相邻两句只用了前一句**（真机 10247：
    「备注须写明排烟滤网是否已更换。本班次要求滤网已经更换。」只立了前一句）。
    """
    parts: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in SENTENCE_BREAKS:
            parts.append(buf)
            buf = ""
    if buf.strip():
        parts.append(buf)
    return [p.strip() for p in parts if len(norm(p)) >= 4]


def is_note_requirement(sentence: str) -> bool:
    """这句话是不是在对备注/文字说明提要求。"""
    return any(word in sentence for word in NOTE_REQUIREMENT_WORDS)


def is_visual_requirement(sentence: str) -> bool:
    """这句话是不是要求看画面。"""
    return any(word in sentence for word in VISUAL_WORDS)


def is_substantive_text(item: dict[str, Any], demand: str) -> bool:
    """这个 T 项是「实质要求」还是「说明要求」。

    说明型（原文就写着「备注写明 X」）核的是备注有没有写到；
    实质型（原文只讲要做到什么，比如「本班次要求滤网已经更换」）核的是
    备注自述有没有跟要求打架。

    按 quote 所在**整句**判断，不只看 quote 本身：模型常把 quote 摘成
    「到岗 2 人」这种片段，光看片段会把说明型误判成实质型。
    """
    sentence = sentence_of(demand, str(item.get("quote") or ""))
    return not is_note_requirement(sentence or str(item.get("quote") or ""))


# 证据摘句允许的切分符：模型常把备注里几处分句拼成一句（"招聘 2 人；9:00 至 18:00"），
# 卡成整段子串会把这种正常写法当成编造。改写、概括仍然过不了（原文里确实没有那句）。
EVIDENCE_SPLIT = re.compile(r"[。；;，,、]")


def evidence_sourced(evidence: str, remark: str) -> bool:
    """evidence 是不是真的出自 remark：整段命中，或每一处分句都能在备注里找到。"""
    ev = norm(evidence)
    rm = norm(remark)
    if not ev or not rm:
        return False
    if ev in rm:
        return True
    parts = [part for part in EVIDENCE_SPLIT.split(ev) if part]
    return bool(parts) and all(part in rm for part in parts)


def out(line: str) -> None:
    sys.stdout.write(line.rstrip() + "\n")


def read_stdin() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise Reject("STDIN_NOT_JSON", f"stdin 必须是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise Reject("STDIN_NOT_OBJECT", "stdin 顶层必须是对象")
    return data


def load_payload(inline: str | None = None) -> dict[str, Any]:
    """取本次调用的 JSON 载荷：优先命令行内联 JSON，其次 stdin。

    平台的脚本执行器不一定支持 stdin（例如只给 args），所以每个脚本都留了
    内联入口，两种方式解析出的对象完全等价。
    """
    if inline is not None:
        try:
            data = json.loads(inline)
        except ValueError as exc:
            raise Reject("ARG_JSON_INVALID", f"内联 JSON 不合法：{exc}") from exc
        if not isinstance(data, dict):
            raise Reject("ARG_JSON_INVALID", "内联 JSON 顶层必须是对象")
        return data
    return read_stdin()


def work_dir(root: Path, rid: str) -> Path:
    # requestId 直接拼进路径，必须先挡住穿越与绝对路径。
    if not rid or any(ch in rid for ch in ("/", "\\", ":", "..")):
        raise Reject("REQUEST_ID_INVALID", f"requestId 不能为空或包含路径字符：{rid!r}")
    path = root / rid
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise Reject("STATE_MISSING", f"缺少上一步产物：{path.name}，先跑对应脚本")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Reject("STATE_CORRUPT", f"{path.name} 不是合法 JSON：{exc}") from exc


def write_json(path: Path, data: dict[str, Any]) -> None:
    """先写临时文件再原子替换，避免进程中断留下半截 JSON。"""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def vouchers_of(payload: dict[str, Any], allow_empty: bool = False) -> list[dict[str, Any]]:
    """取交付素材清单。

    allow_empty=True 表示"没交素材"是合法输入（返回空列表，由上层判 MANUAL）：
    漏传附件是业务上的证据不足，不是任务失败，不能让它变成技术失败。
    默认仍报 NO_ATTACHMENT，避免别的调用点把漏传当成正常流程。
    """
    raw = payload.get("deliveryVouchers")
    if raw is None or (isinstance(raw, list) and not raw):
        if allow_empty:
            return []
        raise Reject("NO_ATTACHMENT", "deliveryVouchers 为空，无交付物可评估")
    if not isinstance(raw, list):
        raise Reject("NO_ATTACHMENT", f"deliveryVouchers 必须是数组，当前是 {type(raw).__name__}")
    vouchers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise Reject("FILEID_REQUIRED", f"第 {index} 个附件必须是对象且带 fileId")
        file_id = item.get("fileId")
        if not isinstance(file_id, str) or not file_id.strip():
            raise Reject("FILEID_REQUIRED", f"第 {index} 个附件缺少 fileId")
        file_id = file_id.strip()
        if file_id in seen:
            raise Reject("FILEID_DUPLICATE", f"fileId 重复：{file_id}")
        seen.add(file_id)
        vouchers.append(
            {
                "fileId": file_id,
                "order": item.get("order", index),
                "mediaType": str(item.get("mediaType") or ""),
                "fileName": str(item.get("fileName") or ""),
            }
        )
    return vouchers


PDF_SUFFIX = ".pdf"
VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v", ".avi", ".webm", ".mkv")


def media_kind(voucher: dict[str, Any]) -> str:
    """按 mediaType / 扩展名把附件分三类：image、video、pdf。缺失信息时按图片处理。"""
    media_type = voucher.get("mediaType", "").lower()
    file_name = voucher.get("fileName", "").lower()
    if media_type == "application/pdf" or file_name.endswith(PDF_SUFFIX):
        return "pdf"
    if media_type.startswith("video/") or file_name.endswith(VIDEO_SUFFIXES):
        return "video"
    return "image"


def invoke(main_func: Callable[[], None]) -> None:
    """统一入口：把 Reject 变成一行 REJECT 输出 + 退出码 2。"""
    try:
        main_func()
    except Reject as exc:
        out(f"REJECT {exc.code} {exc.detail}")
        raise SystemExit(EXIT_REJECT) from None
