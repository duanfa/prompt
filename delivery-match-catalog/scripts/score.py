#!/usr/bin/env python3
"""第 4 步：算分与四态判定。模型不参与。

匹配度 = 匹配的视觉项数 ÷ 可视觉验证项数 × 100（无法确认计入分母、不算命中）
文字分 = 命中文字项数 ÷ 文字项数 × 100（备注为空或没有文字项则为空）

判定顺序
    0. 备注自认没做到（实质型 T 项判不符）  → MISMATCH（排最前）
    1. 无可验证项                        → UNCERTAIN
    2. 没有交付素材（fileIds 为空）       → MANUAL，匹配度置空
    3. 矛盾证据（显式标记 / 同项多图打架）→ MISMATCH
    4. 有检查项被明确判不满足             → MISMATCH
    5. 关键项全匹配且原始分数达阈值       → MATCH
    6. 其余                              → MANUAL

没有素材不是任务失败：交付方没交东西属于"证据不足转人工"，不能报错、也不能算 0 分。

用法
    score.py --rid <requestId> [--work work]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    ITEMS_FILE,
    OBSERVATIONS_FILE,
    RESULT_FILE,
    TEXT_OBSERVATIONS_FILE,
    Reject,
    invoke,
    is_substantive_text,
    norm,
    out,
    read_json,
    work_dir,
    write_json,
)


def aggregate(results: list[str]) -> tuple[str, bool]:
    """返回 (该检查项的结论, 是否自相矛盾)。

    同一检查项既被判 MATCH 又被判 MISMATCH，说明证据互相打架，不能"取一个算数"。
    """
    if not results:
        return "UNCERTAIN", False
    has_match = "MATCH" in results
    has_mismatch = "MISMATCH" in results
    if has_match and has_mismatch:
        return "MISMATCH", True
    if has_match:
        return "MATCH", False
    if "UNCERTAIN" in results:
        return "UNCERTAIN", False
    return "MISMATCH", False


def empty_result(state: dict[str, Any]) -> dict[str, Any]:
    # 与正常路径保持同一套字段：少了 thresholdPercent，调用方拿到的 JSON 形状会不一样。
    return {
        "conclusion": "UNCERTAIN",
        "imageMatchPercent": None,
        "textMatchPercent": None,
        "itemSummary": {
            "visualTotal": 0,
            "visualMatched": 0,
            "visualUncertain": 0,
            "visualMismatched": 0,
            "textTotal": 0,
            "textHit": 0,
        },
        # items 为空有两种成因，对调用方的意思完全不同，不能混成一码：
        # 没收到交付要求 vs 要求里提不出可视觉验证项。
        "reasonCode": (
            "NO_DELIVERY_REQUIREMENT"
            if state.get("noDeliveryRequirement")
            else "NO_VISUAL_ITEM"
        ),
        "thresholdPercent": state.get("thresholdPercent"),
        "items": [],
        "images": [],
        "textItems": [],
        "unreadImages": [],
    }


def main() -> None:
    parser = argparse.ArgumentParser(prog="score.py", description="算分与四态")
    parser.add_argument("--rid", required=True)
    parser.add_argument("--work", default="work")
    args = parser.parse_args()

    base = work_dir(Path(args.work), args.rid)
    state = read_json(base / ITEMS_FILE)
    if not state["items"]:
        empty = empty_result(state)
        write_json(base / RESULT_FILE, empty)
        out(f"SCORE conclusion=UNCERTAIN pct=none reason={empty['reasonCode']}")
        return

    observed_path = base / OBSERVATIONS_FILE
    # 没有交付素材时第 2 轮整轮跳过，observations.json 不会存在，按空观察结果处理。
    # 但有素材、又有视觉项时，文件缺失只可能是第 2 轮没跑（observe.py 被拒后模型直接跳过）。
    # 静默兜底会把「根本没看」算成「全部无法确认」，给出 0.0% —— 读起来就是「全都不符」，
    # 与红线 8「读不出不计 0 分」同类问题，必须拦下来让它补跑第 2 轮。
    has_visual = any(item["kind"] == "V" for item in state["items"])
    if not observed_path.exists() and state["fileIds"] and has_visual:
        raise Reject(
            "OBSERVATIONS_MISSING",
            "有视觉项且有交付素材，但缺少第 2 轮观察产物：先跑 observe.py --kind image 再算分",
        )
    observed = read_json(observed_path) if observed_path.exists() else {"rows": [], "images": []}

    text_items = [item for item in state["items"] if item["kind"] == "T"]
    compute_text = bool(text_items) and bool(norm(state["remark"]))
    text_path = base / TEXT_OBSERVATIONS_FILE
    if compute_text and not text_path.exists():
        raise Reject(
            "TEXT_NOT_OBSERVED",
            "存在文字项且备注非空，但缺少文字判断产物，先跑 observe.py --kind text",
        )
    text_obs = read_json(text_path) if text_path.exists() else {"rows": []}

    by_item: dict[str, dict[str, Any]] = {}
    for row in observed["rows"]:
        entry = by_item.setdefault(row["itemId"], {"results": [], "contradiction": False})
        entry["results"].append(row["result"])
        entry["contradiction"] = entry["contradiction"] or row["contradiction"]

    unread = [image["fileId"] for image in observed["images"] if image["errorReason"]]

    visual_items = [item for item in state["items"] if item["kind"] == "V"]
    key_ids = {item["id"] for item in state["items"] if item["isKey"] and item["kind"] == "V"}
    matched = 0
    uncertain = 0
    mismatched = 0
    resolved: list[dict[str, Any]] = []
    contradiction = False
    for item in visual_items:
        entry = by_item.get(item["id"], {"results": [], "contradiction": False})
        verdict, conflicted = aggregate(entry["results"])
        # 模型标了 contradiction（素材与要求冲突）的项一律记不符，不能留在「无法确认」。
        # 否则对外是「匹配度 0.0% + 每项都写无法确认」，同一个检查项既没匹配又没有一项不符，
        # 读者找不到到底哪项没过。0.3.21 的 reason 只讲事实、不再替人下总体定性，
        # 这个不一致会被直接读成「这单根本没判」，比结论错更糟。
        if entry["contradiction"]:
            verdict = "MISMATCH"
        if verdict == "MATCH":
            matched += 1
        elif verdict == "UNCERTAIN":
            uncertain += 1
        else:
            mismatched += 1
        contradiction = contradiction or entry["contradiction"] or conflicted
        resolved.append({**item, "result": verdict})

    total = len(visual_items)
    # 一个素材都没交：分母仍按检查项算，但匹配度不计算（置空，不是 0，避免被读成"全都不符"）。
    no_media = not state["fileIds"]
    # 素材全部读不出（下载失败、格式损坏、视频无法预览）：这是技术性读不出，不是"交错了东西"。
    # 不置空的话 matched=0 会算出 0.0%，被读成"全都不符"，与红线 8「不计 0 分」、
    # catalog「它不是 0 分」、inspect/output「不得填 0 分」四处说法冲突。
    all_unread = bool(unread) and len(unread) == len(state["fileIds"])
    raw_percent = matched / total * 100 if total else None
    percent = (
        None if (raw_percent is None or no_media or all_unread) else round(raw_percent, 2)
    )
    threshold = state["thresholdPercent"]

    text_rows = {row["itemId"]: row for row in text_obs["rows"]}
    text_hit = (
        sum(1 for item in text_items if text_rows.get(item["id"], {}).get("result") == "HIT")
        if compute_text
        else 0
    )
    text_percent = round(text_hit / len(text_items) * 100, 2) if compute_text else None
    # 0.3.21：实质要求（原文要求做到某事、但没要求写备注）被备注自己否掉了。
    # 例：「本班次要求滤网已经更换」+ 备注「排烟滤网本班次未更换」——这不是
    # 「备注写得不够」，是明确的不符，还有备注原句作证，应当判 MISMATCH。
    substantive_unmet = (
        sum(
            1
            for item in text_items
            if is_substantive_text(item, str(state.get("demand") or ""))
            and text_rows.get(item["id"], {}).get("result") == "MISS"
        )
        if compute_text
        else 0
    )

    key_all_matched = all(
        next((x["result"] for x in resolved if x["id"] == item_id), "UNCERTAIN") == "MATCH"
        for item_id in key_ids
    )
    if substantive_unmet:
        # 排在最前：技术性缺失（没交素材、读不出）不该盖过「备注自认没做到」这个事实。
        conclusion, code = "MISMATCH", "SUBSTANTIVE_UNMET"
    elif total == 0:
        conclusion, code = "UNCERTAIN", "NO_VISUAL_ITEM"
    elif no_media:
        conclusion, code = "MANUAL", "NO_ATTACHMENT"
    elif all_unread:
        # 红线 8 一直写着「素材全读不出 → 结论 MANUAL」，但此前只置空了分数、没改结论：
        # 一张都打不开却算出 matched=1/1 时，raw_percent=100 直接走 MATCH 分支，
        # 对外是「结论：匹配」（当时还带一句「建议可继续正常验收流程」，0.3.19 已取消建议段）。
        # 分数空了、结论说通过，比单纯算错更糟。
        # 这条与 no_media 同类（技术性缺失），排在矛盾/不符之前：都没看到画面，谈不上谁更可信。
        conclusion, code = "MANUAL", "ALL_MEDIA_UNREAD"
    elif contradiction:
        conclusion, code = "MISMATCH", "CONTRADICTION"
    elif mismatched:
        conclusion, code = "MISMATCH", "EXPLICIT_MISMATCH"
    elif raw_percent is not None and raw_percent >= threshold and key_all_matched:
        conclusion, code = "MATCH", "OK"
    else:
        conclusion, code = "MANUAL", "BELOW_THRESHOLD_OR_KEY_UNCONFIRMED"

    result = {
        "conclusion": conclusion,
        "imageMatchPercent": percent,
        "textMatchPercent": text_percent,
        "itemSummary": {
            "visualTotal": total,
            "visualMatched": matched,
            "visualUncertain": uncertain,
            "visualMismatched": mismatched,
            "textTotal": len(text_items) if compute_text else 0,
            "textHit": text_hit,
        },
        "reasonCode": code,
        "thresholdPercent": threshold,
        "items": resolved,
        "images": observed["images"],
        "textItems": [
            {
                **item,
                "result": text_rows.get(item["id"], {}).get("result", "MISS"),
                "evidence": text_rows.get(item["id"], {}).get("evidence", ""),
                "textReason": text_rows.get(item["id"], {}).get("reason", ""),
            }
            for item in text_items
        ]
        if compute_text
        else [],
        "unreadImages": unread,
    }
    write_json(base / RESULT_FILE, result)
    shown = "none" if percent is None else f"{percent:.2f}"
    text_shown = "none" if text_percent is None else f"{text_percent:.2f}"
    out(
        f"SCORE conclusion={conclusion} pct={shown} matched={matched}/{total} "
        f"mismatch={mismatched} uncertain={uncertain} text={text_shown} reason={code}"
    )


if __name__ == "__main__":
    invoke(main)
