#!/usr/bin/env python3
"""第 5 步：生成 reason 并产出最终 JSON。

reason 只报**两个维度的事实**（11-17 起取消建议段，也取消总体定性）：
图片匹配度、备注匹配度各是多少，各自哪些项没通过，最后一句「以上结果供参考」。
给不给结论、转不转人工不由本系统决定，验收由人做。
imageMatchPercent 为空时必须说清**为什么没核对**（没素材 / 读不出 / 本单没有画面项），
否则调用方看到备注分就当成验收通过了。产出前按交付契约做一次整体校验，不合格就 REJECT。

用法（stdin 与 --draft-json 两种写法等价；--draft-json 自 0.3.21 起只做兼容、内容不再采用）
    summary.py --rid <requestId> [--work work]
    summary.py --rid <requestId> --draft-json '{"basis":"..."}'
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
    FINAL_FILE,
    ITEMS_FILE,
    OBSERVATIONS_FILE,
    RESULT_FILE,
    Reject,
    evidence_sourced,
    invoke,
    load_payload,
    norm,
    out,
    read_json,
    work_dir,
    write_json,
)

FINAL_FIELDS = {
    "deliveryMatchPercent",
    "remarkMatchPercent",
    "reason",
    "imageDetails",
    "remarkDetails",
}
# 文字项的对外词表。内部是 HIT/MISS——那是模型写载荷时用的词（AGENT.md 红线 10），
# 对外必须和 imageDetails 的逐项结论用同一套，否则测试同事得在两套词之间换算。
TEXT_RESULT_MAP = {"HIT": "MATCH", "MISS": "MISMATCH", "UNCERTAIN": "UNCERTAIN"}
NO_REMARK_REASON = "备注为空，该文字项未参与计算"
# 模型没给判断说明时脚本补的占位文字。它本身带「未」「说明」，不能参与下面那条矛盾判定——
# 否则每个没写 reason 的命中项都会被判成自相矛盾（P 组用例当场打出来了）。
NO_TEXT_REASON = "未提供判断说明"

# 判了 MATCH，reason 却在说「未说明 / 只提到 / 没有体现」——自相矛盾。
# 真机出过一次：result 写 MATCH，reason 却写「备注只提到现场物料摆放到位，未具体说明物料布置的工作内容」。
# 只认「否定词 + 说明类动词」这个组合，避免误伤「未见异常」「未发现遮挡」这类正常写法。
CONTRADICTED_MATCH_REASON = re.compile(
    r"(?:未|没有|没|无|仅|只)[^。；]{0,6}(?:说明|提及|提到|体现|注明|写明|写出|给出|包含|涉及|覆盖|交代)"
)


# 模型给了结论却没写 reason 时补的中性文案，按结论分开写。
# 原先只有一句「该素材未覆盖该检查项」——那句本是给「整行没提交」用的，结果 MATCH 也套上它，
# 对外就成了「结果=MATCH、说明=该素材未覆盖该检查项」，业务看着像系统算错了。
DEFAULT_ROW_REASON = {
    "MATCH": "画面已覆盖该检查项",
    "MISMATCH": "画面与该检查项要求不符",
    "UNCERTAIN": "该素材无法确认该项",
}


def default_row_reason(row: dict[str, Any], image: dict[str, Any]) -> str:
    """逐图明细缺 reason 时补一句。

    三种缺法必须分开，不能共用一句：
    - 素材读不出（有 errorReason）：说的是「读不到」，与结论无关；
    - 整行都没提交（row 为空）：这个素材确实没判这一项，result 也会兜成 UNCERTAIN，
      此时「该素材未覆盖该检查项」是对的；
    - 交了结论没交说明：按结论给文案，不能拿 UNCERTAIN 的话去配 MATCH。
    """
    if image.get("errorReason"):
        return "未读取到该素材内容"
    if not row:
        return "该素材未覆盖该检查项"
    return DEFAULT_ROW_REASON.get(str(row.get("result")), "该素材无法确认该项")


def image_summary(image: dict[str, Any], visual: list[dict[str, Any]], has_items: bool) -> str:
    """逐图明细的摘要。三种情况必须分开，不能共用一句。

    「未提供素材说明」只能用在**真看过图、模型没写摘要**的时候。第 2 轮整轮跳过时
    （纯备注型，或根本没收到交付要求）`result["images"]` 是空的，main() 会按 fileIds
    造占位条目——此时素材是提供过的、只是没打开。写「未提供素材说明」等于告诉调用方
    「你没交东西」，而 `errorReason` 又空着（读起来像「读了、没问题」），整条记录会被
    当成「这张图查过了、没毛病」（0.3.19 真机 R8/R9 就是这么输出的）。

    - 有视觉项：模型写的摘要，缺了才说「未提供素材说明」；
    - 有检查项但没有视觉项（纯备注型）：本单没有画面要求，该素材未核对；
    - 一个检查项都没有（没收到交付要求）：没收到要求，该素材未核对。
    """
    if visual:
        return image["summary"] or "未提供素材说明"
    if has_items:
        return "本单无画面检查项，未核对该素材"
    return "未收到交付要求，未核对该素材"


def map_text_result(item_id: str, internal: Any) -> str:
    """内部文字结论换成交付契约的结论词。

    内部是 HIT/MISS（模型写载荷时的词，见 AGENT.md 红线 10），对外必须与逐图明细同词表。
    单独抽成函数是为了能被单元测试直接调用——否则「枚举漏映射」这条守护分支永远不会被执行。
    """
    mapped = TEXT_RESULT_MAP.get(str(internal))
    if mapped is None:
        # 内部词表以后加值而映射没跟上时，宁可失败，也不要漏一个陌生枚举给调用方。
        raise Reject(
            "TEXT_RESULT_UNMAPPED",
            f"文字项 {item_id} 的内部结论 {internal!r} 没有对外映射",
        )
    return mapped


def _dist_text(
    total: int,
    matched: int,
    uncertain: int,
    mismatched: int,
    *,
    ok_word: str = "匹配",
    bad_word: str = "不符",
) -> str:
    """「N 项检查」+ 各项分布，拼成一句。全部通过时用「全部 X」，不用列 0 项。"""
    if matched == total:
        return f"{total} 项检查全部{ok_word}"
    bits = []
    if matched:
        bits.append(f"{matched} 项{ok_word}")
    if uncertain:
        bits.append(f"{uncertain} 项无法确认")
    if mismatched:
        bits.append(f"{mismatched} 项{bad_word}")
    return f"{total} 项检查中 " + "、".join(bits)


def _named(rows: list[dict[str, Any]], word: str, *, only: str, limit: int = 3) -> str:
    """把某个结论（only）的项点名列出，最多 limit 条（多了话术会失控）。

    必须按结论分开点名，不能把「无法确认」也算成「未匹配」：两者对交付方的意思完全不同
    （一个是没拍到/看不出来，一个是拍了但不符），混在一句里业务方没法分辨。

    备注侧判不符而又摘了原句的，把原句一并带上——业务方要看的正是
    「要求说了什么」和「备注自己怎么说的」这两句。图片侧证据是对画面的描述，
    与要求不可比，只点名不带原句。
    """
    names: list[str] = []
    for row in rows:
        if row.get("result") != only:
            continue
        requirement = str(row.get("requirement") or "").strip()
        if not requirement:
            continue
        evidence = str(row.get("evidence") or "").strip()
        if only == "MISMATCH" and evidence:
            names.append(f"「{requirement}」（备注写的是「{evidence}」）")
        else:
            names.append(f"「{requirement}」")
    if not names:
        return ""
    shown = "、".join(names[:limit])
    more = f" 等 {len(names)} 项" if len(names) > limit else ""
    return f"；{word}：{shown}{more}"


def build_reason(
    result: dict[str, Any],
    image_details: list[dict[str, Any]],
    remark_details: list[dict[str, Any]],
    *,
    received_media: int = 0,
    remark: str = "",
) -> str:
    """拼 reason：图片、备注各报一次匹配度，并点名没通过的项。

    用户 11-17 定：**不给「匹配 / 不匹配 / 需人工核查」这种总体定性**——那不是
    AI 该下的判断，验收由人做。这里只陈述两个维度和事实，末尾写明供参考。
    同时必须说清「图没做实质性核对」：否则调用方看到备注分就当成验收通过了。
    """
    stats = result["itemSummary"]
    code = result.get("reasonCode")
    visual_total = stats["visualTotal"]
    text_total = stats["textTotal"]
    visual_pct = result["imageMatchPercent"]
    text_pct = result["textMatchPercent"]

    # 匹配度为空的成因有四种，对调用方的意思完全不同，必须分开说。
    # 注意**不能**用 visual_total 判断「有没有分」：没交素材、素材全读不出时，
    # 分母照样是视觉项数，但分数仍然置空（score.py 的 no_media / all_unread），
    # 按 visual_total 分支会拿 None 去做百分号格式化，直接崩。
    if visual_pct is None:
        if code == "ALL_MEDIA_UNREAD":
            visual_seg = "图片未核对（提交的素材无法读取），未计算匹配度。"
        elif code == "NO_DELIVERY_REQUIREMENT":
            # 要求压根没收到：不能写成「本单没有画面检查项」，那读起来像拆项失败，
            # 也不能写成「未提供交付素材」——素材是交了的，缺的是交付要求。
            visual_seg = "图片未做实质性核对（本次未收到交付要求），未计算匹配度。"
        elif not visual_total:
            # 纯备注型：要求收到了，但里面没有画面检查项，不是"没看图"。
            visual_seg = "图片未做实质性核对（本单交付要求里没有画面检查项），未计算匹配度。"
        elif not received_media:
            visual_seg = "图片未核对（本次未提供交付素材），未计算匹配度。"
        else:
            visual_seg = "图片未核对（未从素材中读到可用画面），未计算匹配度。"
    else:
        # 点名用**按项聚合后**的结论（score.py 的 items），不是逐图逐项的行：
        # 3 张图 × 3 项 = 9 行，按行点名会和上面「N 项检查」的计数对不上。
        dist = _dist_text(
            visual_total,
            stats["visualMatched"],
            stats["visualUncertain"],
            stats["visualMismatched"],
        )
        visual_seg = (
            f"图片匹配度 {visual_pct:.1f}%：{dist}"
            f"{_named(result.get('items') or [], '未匹配', only='MISMATCH')}"
            f"{_named(result.get('items') or [], '无法确认', only='UNCERTAIN')}。"
        )

    if text_pct is None:
        if norm(remark):
            text_seg = "备注匹配度不计算（本次交付要求里没有对备注提要求）。"
        else:
            text_seg = "备注匹配度不计算（本次没有备注）。"
    else:
        dist = _dist_text(
            text_total,
            stats["textHit"],
            sum(1 for row in remark_details if row.get("result") == "UNCERTAIN"),
            sum(1 for row in remark_details if row.get("result") == "MISMATCH"),
            ok_word="满足",
            bad_word="未满足",
        )
        text_seg = (
            f"备注匹配度 {text_pct:.1f}%：{dist}"
            f"{_named(remark_details, '未满足', only='MISMATCH')}"
            f"{_named(remark_details, '无法确认', only='UNCERTAIN')}。"
        )

    unread = result.get("unreadImages") or []
    if unread and code not in ("ALL_MEDIA_UNREAD", "NO_ATTACHMENT"):
        # 部分读不出：只说事实和个数，不替它下结论（相关项可能已被别的素材覆盖，
        # 「已计入无法确认」会跟上面的计数对不上）。
        visual_seg += f"另有 {len(unread)} 个素材未能读取。"

    recaptured = [image for image in (result.get("images") or []) if image.get("recapture")]
    if recaptured:
        # 翻拍会被判成"全部无法确认"，只看分数分不清"没拍到"和"拍了屏幕"，必须点名。
        visual_seg += f"其中 {len(recaptured)} 个素材为手机或电脑屏幕翻拍，屏幕内画面未作为有效证据。"

    return f"{visual_seg}{text_seg}以上结果供参考。"


def validate_final(
    final: dict[str, Any],
    file_ids: list[str],
    visual_total: int,
    summary: dict[str, Any],
    text_total: int = 0,
    remark: str | None = None,
) -> None:
    extra = set(final) - FINAL_FIELDS
    if extra:
        raise Reject("FINAL_EXTRA_FIELD", f"出现未约定字段：{sorted(extra)}")
    missing = FINAL_FIELDS - set(final)
    if missing:
        raise Reject("FINAL_MISSING_FIELD", f"缺少约定字段：{sorted(missing)}")
    for key in ("deliveryMatchPercent", "remarkMatchPercent"):
        value = final.get(key)
        if value is not None and (not isinstance(value, (int, float)) or not 0 <= value <= 100):
            raise Reject("FINAL_PERCENT_INVALID", f"{key} 必须是 0~100 或空")
    if not str(final.get("reason") or "").strip():
        raise Reject("FINAL_REASON_EMPTY", "reason 不能为空")
    details = final.get("imageDetails")
    if not isinstance(details, list):
        raise Reject("FINAL_DETAILS_MISSING", "imageDetails 必须是数组")
    got = [str(item.get("fileId")) for item in details if isinstance(item, dict)]
    if sorted(got) != sorted(file_ids):
        raise Reject("FINAL_FILEID_MISMATCH", f"imageDetails 的 fileId {got} 与输入不一致")
    for item in details:
        results = item.get("itemResults")
        if not isinstance(results, list) or len(results) != visual_total:
            raise Reject("FINAL_ITEM_INCOMPLETE", f"{item.get('fileId')} 的逐项结论数量不对")
    # 以下是对内部算分结果的一致性校验：这几个计数不再对外返回，算错仍要拦住。
    if summary.get("visualTotal") != visual_total:
        raise Reject("FINAL_SUMMARY_MISMATCH", "内部计数与逐项结论不一致")
    counted = (
        summary.get("visualMatched", 0)
        + summary.get("visualUncertain", 0)
        + summary.get("visualMismatched", 0)
    )
    if counted != summary.get("visualTotal", 0):
        raise Reject("FINAL_SUMMARY_MISMATCH", "匹配/无法确认/不匹配三项之和应等于视觉项总数")
    if summary.get("textHit", 0) > summary.get("textTotal", 0):
        raise Reject("FINAL_SUMMARY_MISMATCH", "文字命中数超过文字项总数")

    # 备注明细：测试同事要靠它核实 remarkMatchPercent 是怎么来的，条数与结论必须自洽。
    remark_details = final.get("remarkDetails")
    if not isinstance(remark_details, list):
        raise Reject("FINAL_TEXT_DETAILS_MISSING", "remarkDetails 必须是数组")
    if len(remark_details) != text_total:
        raise Reject(
            "FINAL_TEXT_DETAILS_INCOMPLETE",
            f"remarkDetails 有 {len(remark_details)} 条，文字项有 {text_total} 个，必须一一对应",
        )
    percent_none = final.get("remarkMatchPercent") is None
    # 没有文字项却有备注分，说明上游算错了——留着会让人以为"有 3 项文字都命中了"。
    if text_total == 0 and not percent_none:
        raise Reject("FINAL_TEXT_RESULT_INVALID", "没有文字项却给出了备注分")
    for pos, row in enumerate(remark_details, start=1):
        if not isinstance(row, dict) or not str(row.get("requirement") or "").strip():
            raise Reject(
                "FINAL_TEXT_DETAILS_INCOMPLETE", f"remarkDetails 第 {pos} 条缺 requirement"
            )
        result = row.get("result")
        if result is not None and result not in TEXT_RESULT_MAP.values():
            raise Reject(
                "FINAL_TEXT_RESULT_INVALID",
                f"remarkDetails 第 {pos} 条 result 只能是 MATCH/MISMATCH/UNCERTAIN 或空，"
                f"收到 {result!r}（HIT/MISS 是内部词，不得对外）",
            )
        # 分数与明细必须同进同退：分数为空时逐条不该有结论，反之亦然。
        if percent_none and result is not None:
            raise Reject(
                "FINAL_TEXT_RESULT_INVALID",
                f"remarkDetails 第 {pos} 条有结论，但 remarkMatchPercent 为空",
            )
        if not percent_none and result is None:
            raise Reject(
                "FINAL_TEXT_RESULT_INVALID",
                f"remarkDetails 第 {pos} 条没有结论，但 remarkMatchPercent 有值",
            )
        # 判 MATCH 必须摘备注原句：与视觉项判 MATCH 必须给 evidence 同理，否则无从复核。
        # MISMATCH 允许没有原句——备注压根没提到该项，本来就摘不出话。
        evidence = str(row.get("evidence") or "").strip()
        if result == "MATCH" and not evidence:
            raise Reject(
                "FINAL_TEXT_EVIDENCE_MISSING",
                f"remarkDetails 第 {pos} 条判 MATCH，evidence 必须是备注原句",
            )
        # 光非空不够：备注里根本没有这句，说明连证据都是编的，业务方无法复核。
        # 已知 remark 时才校验——直接调本函数做单测时可以不传。
        # 备注为空时只能给 null：判了 MATCH 却没有任何文字证据可摘，必然是编的
        if remark is not None and not norm(remark) and result is not None:
            raise Reject(
                "FINAL_TEXT_RESULT_INVALID",
                f"remarkDetails 第 {pos} 条备注为空却给了结论 {result}，应为 null",
            )
        # 判命中却在 reason 里说「未说明 / 只提到」：结论与说明对不上，业务方一眼看出自相矛盾
        reason_text = str(row.get("reason") or "")
        if (
            result == "MATCH"
            and reason_text
            and reason_text != NO_TEXT_REASON
            and CONTRADICTED_MATCH_REASON.search(reason_text)
        ):
            raise Reject(
                "TEXT_MATCH_CONTRADICTION",
                f"remarkDetails 第 {pos} 条判 MATCH，reason 却说该项没说到："
                f"{str(row.get('reason'))[:40]}（这种情况应当判 MISMATCH 或 UNCERTAIN）",
            )
        if result == "MATCH" and remark is not None and norm(remark) and not evidence_sourced(
            evidence, remark
        ):
            raise Reject(
                "FINAL_TEXT_EVIDENCE_UNSOURCED",
                f"remarkDetails 第 {pos} 条的 evidence 在备注里找不到：{evidence[:30]}"
                "（判 MATCH 必须逐字摘备注原句，不能改写或凭印象编写）",
            )


def main() -> None:
    parser = argparse.ArgumentParser(prog="summary.py", description="生成 reason 与最终 JSON")
    parser.add_argument("--rid", required=True)
    parser.add_argument("--work", default="work")
    parser.add_argument("--draft-json", default=None, help="内联载荷 JSON（平台不支持 stdin 时用）")
    args = parser.parse_args()

    base = work_dir(Path(args.work), args.rid)
    state = read_json(base / ITEMS_FILE)
    result = read_json(base / RESULT_FILE)
    # draft 只做兼容：0.3.21 起 reason 全由脚本按两个维度拼，模型给的依据不再采用
    # （数据都在 result 里，比模型复述准）。老提示词若还传 basis，忽略即可。
    load_payload(args.draft_json)

    visual = [item for item in state["items"] if item["kind"] == "V"]
    observed_rows = (
        read_json(base / OBSERVATIONS_FILE)["rows"] if (base / OBSERVATIONS_FILE).exists() else []
    )
    row_of = {(row["fileId"], row["itemId"]): row for row in observed_rows}

    image_details = []
    images = result["images"] or [
        {"fileId": file_id, "summary": "", "errorReason": ""} for file_id in state["fileIds"]
    ]
    for image in images:
        file_id = image["fileId"]
        item_results = []
        for item in visual:
            row = row_of.get((file_id, item["id"]), {})
            item_results.append(
                {
                    "requirement": item["requirement"],
                    "result": row.get("result", "UNCERTAIN"),
                    "reason": row.get("reason") or default_row_reason(row, image),
                    "evidence": row.get("evidence", ""),
                }
            )
        image_details.append(
            {
                "fileId": file_id,
                "summary": image_summary(image, visual, bool(state["items"])),
                "itemResults": item_results,
                "errorReason": image["errorReason"],
            }
        )

    text_items = [item for item in state["items"] if item["kind"] == "T"]
    text_rows = {row["id"]: row for row in (result.get("textItems") or [])}
    remark_details = []
    for item in text_items:
        row = text_rows.get(item["id"])
        if row is None:
            # 备注为空时 score.py 不产出文字结论（textItems 是空的），这里补一条占位：
            # 否则测试同事只看到 remarkMatchPercent 为空，不知道为什么没有分。
            if norm(state["remark"]):
                raise Reject(
                    "FINAL_TEXT_DETAILS_INCOMPLETE",
                    f"文字项 {item['id']} 没有判断结论，检查第 3 轮是否漏项",
                )
            remark_details.append(
                {
                    "requirement": item["requirement"],
                    "result": None,
                    "evidence": "",
                    "reason": NO_REMARK_REASON,
                }
            )
            continue
        mapped = map_text_result(item["id"], row.get("result"))
        remark_details.append(
            {
                "requirement": item["requirement"],
                "result": mapped,
                "evidence": row.get("evidence", ""),
                "reason": row.get("textReason") or NO_TEXT_REASON,
            }
        )

    reason = build_reason(
        result,
        image_details,
        remark_details,
        received_media=len(state["fileIds"]),
        remark=str(state.get("remark") or ""),
    )

    final: dict[str, Any] = {
        "deliveryMatchPercent": result["imageMatchPercent"],
        "remarkMatchPercent": result["textMatchPercent"],
        "reason": reason,
        "imageDetails": image_details,
        "remarkDetails": remark_details,
    }

    validate_final(
        final,
        state["fileIds"],
        len(visual),
        result["itemSummary"],
        len(text_items),
        state["remark"],
    )
    write_json(base / FINAL_FILE, final)
    out("FINAL " + json.dumps(final, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    invoke(main)
