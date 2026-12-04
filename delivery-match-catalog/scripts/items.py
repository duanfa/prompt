#!/usr/bin/env python3
"""第 1 步：检查项落盘与机械校验。

模型负责"提取"（拆句、分 V/T、标关键项、摘原文），本脚本负责"接住"：
编号、校验 quote 可在原文中逐字找到、T 项上限、fileId 唯一、空要求禁止硬凑、
拒绝把数量写进画面项（画面只核有无，数量交备注核）。

用法（三种等价写法，平台没有 stdin 时用后两种）
    items.py --rid <requestId> --input <任务 input.json> [--work work] [--threshold 80]
    stdin = {"items":[...]}                         # --input 给文件，items 走 stdin
    stdin = {"input":{...},"items":[...]}            # input 与 items 都走 stdin，不用落文件
    items.py --items-json '{"input":{...},"items":[...]}   # 全部内联，不依赖 stdin
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    DEFAULT_THRESHOLD,
    ITEMS_FILE,
    KIND_VALUES,
    MAX_TEXT_ITEMS,
    Reject,
    invoke,
    is_note_requirement,
    is_visual_requirement,
    load_payload,
    media_kind,
    norm,
    out,
    sentence_around,
    sentences_of,
    vouchers_of,
    work_dir,
    write_json,
)


# 任何数量都不进画面项：画面只核"有没有这个东西"，数量交备注核。
# 两条理由都实测过——视觉模型数数不可靠（公开基准 4 个以内约 85~91%、7 个掉到 48~56%，
# 真值超约 4 个后还倾向迎合提示里的数字），而且一张照片通常只拍得到眼前这一角：
# 交十份只拍得到三份，数字留在画面项里就会被判成不符。真机里「完成 10 个包裹的扫描」
# 配一张工位照判了 MISMATCH，整单从通过翻成驳回，就是这条路径。
# 只认"数字 + 计数单位"，所以「二楼门头」「A4 纸」「5S 标识」「24 小时」「2026 年」
# 这类非数量的数字不会被误杀。
COUNT_UNITS = "张份个台件单条名人位处间套辆箱页块根支把面只批组项段座部本瓶盒袋包"
COUNT_PATTERN = re.compile(
    rf"(?:[0-9０-９]+|[一二三四五六七八九十百千两]+)\s*[{COUNT_UNITS}]"
)


def check_text_item(demand: str, quote: str, pos: int) -> None:
    """T 项的两道门禁：只能摘交付要求，且不许把画面要求塞进 T。

    0.3.21 起 T 项是兜底：拆不出 V 的要求都能立 T，包括「本班次要求滤网已经更换」
    这类实质要求。所以这里不再要求「必须有备注字样」——旧门闩挡住了模型偷懒，
    也把实质要求逼成了静默丢弃（真机 11-17 那单：要求换滤网、备注说没换，
    系统只看到「备注写明是否已更换」，照样给备注 100%）。

    改成守另一头：**带画面线索的句子不许进 T**。否则模型可以把该看图的项塞进来
    逃避看图，整单只剩备注分（T 项不核「真做到」）。
    """
    flat_demand = norm(demand)
    flat_quote = norm(quote)
    at = flat_demand.find(flat_quote)
    if at < 0:
        raise Reject(
            "T_QUOTE_NOT_IN_DEMAND",
            f"第 {pos} 个文字检查项的 quote 不在交付要求里：{quote}"
            "（T 项只能摘交付要求里的句子，不能摘项目内容里「要干什么活」的描述）",
        )
    # quote 本身就是画面要求（摘的是「照片需包含门口」这种），直接拒——不看整句，
    # 免得句子后半句恰好有「说明」两个字就把它放进来。
    if is_visual_requirement(flat_quote) and not is_note_requirement(flat_quote):
        raise Reject(
            "T_ITEM_IS_VISUAL",
            f"第 {pos} 个文字检查项摘的是画面要求：{quote}"
            "（提到画面/照片/拍摄/可见的，拆成 V 项去看图，不要放进 T）",
        )
    sentence = sentence_around(flat_demand, at, len(flat_quote))
    if is_note_requirement(sentence):
        return
    if is_visual_requirement(sentence):
        raise Reject(
            "T_ITEM_IS_VISUAL",
            f"第 {pos} 个文字检查项的原文要求看画面：{sentence[:40]}"
            "（这句里提到画面/照片/拍摄/可见，应当拆成 V 项；"
            "T 项是兜底，只收不需要看画面的事：要求写备注的，以及要求做到但没画面要求的）",
        )


def check_visual_item(requirement: str, pos: int) -> None:
    """V 项不得带任何数量：画面只核"有没有这个东西"，数量交备注核。

    模型在画面里数数不可靠，而且一张照片往往只拍得到一部分（交十份只拍到三份），
    数字留在 V 项不是让分母虚增，而是直接判出一条假的不符。检测到就拒，让模型把数量
    挪到 T 项核备注（实质型 T 项，见 check_text_item），不要留在 V 项。
    """
    if not COUNT_PATTERN.search(norm(requirement)):
        return
    raise Reject(
        "VISUAL_COUNT_ITEM_INVALID",
        f"第 {pos} 个视觉项带了数量：{requirement}"
        "（画面只核「有没有这个东西」，数量不归画面判——模型数数不准，一张照片也常只拍得到一角）"
        "——V 项去掉数字，只写对象/场景/动作/成果的有无；这句还对备注提了要求时另立一条 T 项核数量"
        "（如「备注写明完成包裹扫描 10 件」）；没提备注要求也照样立一条 T 项（实质型："
        "核备注里有没有说反，不许判命中，备注自认没做到才判不符并摘原句）",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="items.py", description="检查项落盘与校验")
    parser.add_argument("--rid", default=None, help="requestId；缺省取 input 里的 requestId")
    parser.add_argument(
        "--input", default=None, help="任务 input JSON 路径；省略时从载荷里取 input"
    )
    parser.add_argument("--items-json", default=None, help="内联载荷 JSON（平台不支持 stdin 时用）")
    parser.add_argument(
        "--force",
        action="store_true",
        help="覆盖同一 requestId 已落盘的检查项（默认禁止，避免静默改口径）",
    )
    parser.add_argument("--work", default="work")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not 0 < args.threshold <= 100:
        raise Reject("THRESHOLD_INVALID", "匹配阈值必须在 0~100 之间")

    body = load_payload(args.items_json)
    if args.input:
        try:
            envelope = json.loads(Path(args.input).read_text(encoding="utf-8"))
        except OSError as exc:
            raise Reject("INPUT_UNREADABLE", f"读不到任务 input：{exc}") from exc
        except ValueError as exc:
            raise Reject("INPUT_NOT_JSON", f"任务 input 不是合法 JSON：{exc}") from exc
        if not isinstance(envelope, dict):
            raise Reject("INPUT_NOT_OBJECT", "任务 input 顶层必须是对象")
        request = envelope.get("input", envelope)
        rid_source = envelope.get("requestId")
    else:
        request = body.get("input")
        rid_source = body.get("requestId")
        if request is None:
            raise Reject(
                "INPUT_NOT_OBJECT",
                "没有拿到任务 input：给 --input 文件，或在载荷里带 input 对象",
            )
    if not isinstance(request, dict):
        raise Reject("INPUT_NOT_OBJECT", "input 字段必须是对象")
    rid = str(args.rid or rid_source or "").strip()
    if not rid:
        raise Reject("REQUEST_ID_MISSING", "无法确定 requestId")

    project = str(request.get("projCont") or "")
    demand = str(request.get("delivDemd") or "")
    remark = str(request.get("remark") or "")
    vouchers = vouchers_of(request, allow_empty=True)
    file_ids = [v["fileId"] for v in vouchers]
    kinds = {
        kind: sum(1 for v in vouchers if media_kind(v) == kind)
        for kind in ("image", "video", "pdf")
    }

    submitted = body.get("items", [])
    if not isinstance(submitted, list):
        raise Reject("ITEMS_NOT_LIST", "items 必须是数组")

    items: list[dict[str, Any]] = []
    if not norm(demand):
        if submitted:
            raise Reject(
                "EMPTY_DELIVERY_REQUIREMENT",
                "交付要求为空时不得提交检查项（禁止用项目内容补造标准）",
            )
    else:
        sources = [demand, project]
        seen_requirements: set[str] = set()
        for pos, item in enumerate(submitted, start=1):
            if not isinstance(item, dict):
                raise Reject("ITEM_NOT_OBJECT", f"第 {pos} 个检查项必须是对象")
            requirement = str(item.get("requirement") or "").strip()
            quote = str(item.get("quote") or "").strip()
            kind = item.get("kind")
            if not requirement:
                raise Reject("ITEM_REQUIREMENT_EMPTY", f"第 {pos} 个检查项缺 requirement")
            if norm(requirement) in seen_requirements:
                raise Reject(
                    "ITEM_DUPLICATE",
                    f"第 {pos} 个检查项与前面重复：{requirement}（重复项会稀释分母，只保留一条）",
                )
            seen_requirements.add(norm(requirement))
            if not quote:
                raise Reject(
                    "ITEM_QUOTE_EMPTY",
                    f"第 {pos} 个检查项缺 quote（必须摘交付要求或项目内容原文片段）",
                )
            if not any(norm(quote) in norm(source) for source in sources if norm(source)):
                raise Reject(
                    "ITEM_NOT_IN_SOURCE",
                    f"第 {pos} 个检查项的 quote 不在交付要求/项目内容原文中：{quote}",
                )
            if kind not in KIND_VALUES:
                raise Reject("ITEM_KIND_INVALID", f"第 {pos} 个检查项 kind 必须是 V 或 T")
            if kind == "T":
                check_text_item(demand, quote, pos)
            else:
                check_visual_item(requirement, pos)
            if not isinstance(item.get("isKey"), bool):
                raise Reject("ITEM_ISKEY_INVALID", f"第 {pos} 个检查项 isKey 必须是布尔")
            items.append(
                {
                    "id": f"I{len(items) + 1:02d}",
                    "requirement": requirement,
                    "quote": quote,
                    "kind": kind,
                    "isKey": item["isKey"],
                    "evidenceHint": str(item.get("evidenceHint") or ""),
                }
            )
        text_count = sum(1 for item in items if item["kind"] == "T")
        if text_count > MAX_TEXT_ITEMS:
            raise Reject(
                "TOO_MANY_TEXT_ITEMS",
                f"文字回应项 {text_count} 个，上限 {MAX_TEXT_ITEMS}"
                "（备注仅 200 字，分母过大必然虚低）",
            )
        # 全 T 是合法出口：交付要求整份只对备注提要求时（「备注须写明到岗 2 人、
        # 服务时段…」），本来就提不出画面项。早先这里要求「有检查项就必须有 V 项」，
        # 把这种单子判成拆项失败，模型只能按报错文案交空 items —— 结果连备注项一起丢，
        # 两个百分数全空（真机 11-17 那单：备注三项全对，却什么都没核）。
        # 防「模型偷懒把该看图的项全拆成 T」靠的是另一道门禁：quote 那句话里提到
        # 画面/照片/拍摄/可见的，一律拒（T_ITEM_IS_VISUAL），画面要求进不了 T。
        # 是否被滥用看产出即可：visualTotal=0 且 textTotal>0 的单子占比。

    state = {
        "requestId": rid,
        "thresholdPercent": float(args.threshold),
        "project": project,
        "demand": demand,
        "remark": remark,
        "fileIds": file_ids,
        "noDeliveryRequirement": not norm(demand),
        "items": items,
    }
    target = work_dir(Path(args.work), rid) / ITEMS_FILE
    if target.exists() and not args.force:
        raise Reject(
            "STATE_EXISTS",
            f"{rid} 已有检查项落盘，换个 requestId 重跑，或确认要覆盖时加 --force"
            "（覆盖会让后面的观察结果对不上新口径）",
        )
    write_json(target, state)
    visual = sum(1 for item in items if item["kind"] == "V")
    text = sum(1 for item in items if item["kind"] == "T")
    keys = sum(1 for item in items if item["isKey"])
    out(f"ITEMS visual={visual} text={text} key={keys} files={len(file_ids)}")
    out(f"MEDIA image={kinds['image']} video={kinds['video']} pdf={kinds['pdf']}")
    if state["noDeliveryRequirement"]:
        out(
            "NOTE 未收到交付要求（delivDemd 为空）：不提检查项，最终判 UNCERTAIN。"
            "不是失败，也别用 projCont 补造要求"
        )
    if not file_ids:
        out(
            "NOTE 未提供交付素材（deliveryVouchers 为空）：跳过第 2 轮，"
            "视觉项按 UNCERTAIN 计入，score.py 会判 MANUAL"
        )
    if text and not visual:
        out(
            "NOTE 本次只有文字项、没有视觉项：交付要求里没有画面要求。"
            "第 2 轮整轮跳过，交付匹配度置空，结论由文字项决定"
            "（实质要求被备注自己否掉时整单判 MISMATCH）"
        )
    # 0.3.22：逐句自查有没有整条要求被漏掉。真机 10247 的病根就是"相邻两句只用了前一句"——
    # 要求写「备注须写明排烟滤网是否已更换。本班次要求滤网已经更换。」，只拆了前一句，
    # 后一句（实质型，唯一能核"换没换"的那条）被静默吞掉，备注写「未更换」也算 100%。
    # 这里只提示、不拦：空话句、提交形式句、附件个数句本来就该丢弃，硬拦一定误伤。
    if items and demand:
        quotes = [norm(item["quote"]) for item in items if norm(item["quote"])]
        uncovered = [
            sentence
            for sentence in sentences_of(demand)
            if not any(quote in norm(sentence) or norm(sentence) in quote for quote in quotes)
        ]
        if uncovered:
            shown = "；".join(f"「{s.rstrip('。！？!?')[:30]}」" for s in uncovered[:3])
            more = f"（另有 {len(uncovered) - 3} 句）" if len(uncovered) > 3 else ""
            out(
                f"NOTE 有 {len(uncovered)} 句交付要求没有被任何检查项覆盖：{shown}{more}"
                "——逐句确认：确实无可核内容（空话、提交形式、附件个数）才可丢弃；"
                "里面若有「要求做到什么」的，补一条实质型 T（红线 15：说明型与实质型各立一条）"
            )
    if kinds["pdf"]:
        pdf_ids = [v["fileId"] for v in vouchers if media_kind(v) == "pdf"]
        out("NOTE 本期不处理 PDF，相关检查项应判 UNCERTAIN：" + ",".join(pdf_ids))
    out(f"WORK {target.parent.as_posix()}")


if __name__ == "__main__":
    invoke(main)
