#!/usr/bin/env python3
"""第 2、3 步：观察结果落盘与门禁（image = 视觉素材，含图片与视频）。

    --kind image  校验 fileId 集合、每张可读图有结论、每个 V 项被覆盖、MATCH/MISMATCH 必须有证据
                  屏幕翻拍（recapture）的素材，屏幕内画面不能作为有效证据：
                  判 MATCH/MISMATCH 必须 source=direct（屏幕外实拍），否则 REJECT
    --kind text   校验每个 T 项有结论、HIT 的原句确实来自备注

用法（stdin 与 --payload-json 两种写法等价）
    observe.py --rid <requestId> --kind image|text [--work work]
    observe.py --rid <requestId> --kind image --payload-json '{"images":[...],"rows":[...]}'
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _common import (  # noqa: E402
    IMAGE_RESULTS,
    ITEMS_FILE,
    OBSERVATIONS_FILE,
    TEXT_OBSERVATIONS_FILE,
    TEXT_RESULTS,
    Reject,
    evidence_sourced,
    invoke,
    is_substantive_text,
    load_payload,
    norm,
    out,
    read_json,
    work_dir,
    write_json,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="observe.py", description="观察结果落盘")
    parser.add_argument("--rid", required=True)
    parser.add_argument("--kind", choices=("image", "text"), required=True)
    parser.add_argument("--work", default="work")
    parser.add_argument(
        "--payload-json", default=None, help="内联载荷 JSON（平台不支持 stdin 时用）"
    )
    return parser.parse_args()


def observe_image(base: Path, state: dict[str, Any], data: dict[str, Any]) -> None:

    if not state["fileIds"]:
        raise Reject(
            "NO_ATTACHMENT",
            "本次没有交付素材，第 2 轮整轮跳过：直接跑 score.py（结论会是 MANUAL）",
        )

    images = data.get("images", [])
    rows = data.get("rows", [])
    if not isinstance(images, list) or not isinstance(rows, list):
        raise Reject("OBSERVE_SHAPE", "images 与 rows 必须是数组")

    if any(not isinstance(item, dict) for item in images):
        raise Reject("OBSERVE_SHAPE", "images 的每一项必须是对象")
    declared = [str(item.get("fileId") or "") for item in images]
    if sorted(declared) != sorted(state["fileIds"]):
        raise Reject(
            "FILEID_MISMATCH", f"images 的 fileId {declared} 与输入 {state['fileIds']} 不一致"
        )

    visual = {item["id"]: item for item in state["items"] if item["kind"] == "V"}
    if not visual:
        # 合法情形（交付要求整份只对备注提要求）：不是出错，是这一轮不该跑。
        # 文案必须说清"直接进下一步"，否则模型会以为观察失败、反复重试。
        raise Reject(
            "NO_VISUAL_ITEM",
            "本次没有视觉检查项（交付要求只提了备注要求），第 2 轮整轮跳过："
            "直接跑 score.py（结论会是 UNCERTAIN，备注分照算），不要重试本步",
        )

    covered: dict[str, list[str]] = {item_id: [] for item_id in visual}
    per_image: dict[str, list[dict[str, Any]]] = {file_id: [] for file_id in state["fileIds"]}
    seen_pairs: set[tuple[str, str]] = set()
    reasons = {
        str(item.get("fileId")): str(item.get("errorReason") or "")
        for item in images
        if isinstance(item, dict)
    }
    summaries = {
        str(item.get("fileId")): str(item.get("summary") or "")
        for item in images
        if isinstance(item, dict)
    }
    # 素材是不是"对着手机/电脑屏幕拍的"。屏幕里显示的画面不能作为现场证据：
    # 能证明"我手机里有张图"，不能证明"我现在就在现场"，属于间接取证。
    # 这里只收标记，判定语义在提示词里（屏幕内的项一律 UNCERTAIN）；
    # 脚本管两道门禁：① 任何一行自认 source=screen 就不能判命中；
    # ② 标了翻拍的素材上判命中，必须声明 source=direct（证据在屏幕外）。
    recaptures: dict[str, bool] = {}
    for item in images:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("fileId") or "")
        flag = item.get("recapture")
        # 空串等同"没写"：模型常把可选字段填成 ""，不该因为一个空串拒整单。
        if flag is None or (isinstance(flag, str) and not flag.strip()):
            recaptures[file_id] = False
            continue
        # 同 contradiction：字符串 "false" 非空恒真，静默翻转语义后极难察觉。
        if not isinstance(flag, bool):
            raise Reject(
                "IMAGE_RECAPTURE_INVALID",
                f"素材 {file_id} 的 recapture 必须是布尔 true/false，收到 {flag!r}",
            )
        recaptures[file_id] = flag

    for pos, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise Reject("ROW_NOT_OBJECT", f"第 {pos} 行必须是对象")
        file_id = str(row.get("fileId") or "")
        item_id = str(row.get("itemId") or "")
        result = row.get("result")
        if file_id not in per_image:
            raise Reject("ROW_FILEID_UNKNOWN", f"第 {pos} 行 fileId 不在输入里：{file_id}")
        if item_id not in visual:
            raise Reject("ROW_ITEM_UNKNOWN", f"第 {pos} 行 itemId 不是视觉项：{item_id}")
        if (file_id, item_id) in seen_pairs:
            raise Reject(
                "ROW_DUPLICATE", f"第 {pos} 行重复判断同一张图的同一检查项：{file_id}/{item_id}"
            )
        seen_pairs.add((file_id, item_id))
        if result not in IMAGE_RESULTS:
            raise Reject(
                "ROW_RESULT_INVALID", f"第 {pos} 行 result 必须是 MATCH/MISMATCH/UNCERTAIN"
            )
        # 读不出的素材（下载失败、文件损坏、PDF 本期不支持）连画面都没有，不能当证据：
        # 判 MATCH 等于凭空算命中、判 MISMATCH 等于凭空判不符，两种都是编的。
        # 原先这里没有任何校验，坏图判 MATCH 能一路过关，score 照算，结论还能是「匹配」——
        # 实测「唯一素材打不开 + 判 MATCH」会输出「结论：匹配，建议可继续正常验收流程」
        # （0.3.19 已取消建议段，现在只说「结论：匹配」）。
        # 提示词（红线 8/13）本来就要求这类项判 UNCERTAIN，这里只是把它变成硬约束。
        if reasons.get(file_id) and result != "UNCERTAIN":
            raise Reject(
                "UNREADABLE_MEDIA_RESULT",
                f"第 {pos} 行：素材 {file_id} 已标注读不出（{reasons.get(file_id)}），"
                "对应项只能判 UNCERTAIN——没看到画面就不能判命中或判不符",
            )
        evidence = str(row.get("evidence") or "").strip()
        if result in ("MATCH", "MISMATCH") and not evidence:
            raise Reject("MISSING_EVIDENCE", f"第 {pos} 行判定 {result} 必须给出证据位置")
        # contradiction 必须是真的布尔。原先直接 bool(...)，模型若写成字符串
        # "false"（非空字符串恒为真）会把 100% 匹配的单子静默翻成矛盾证据，
        # 日志还显示 matched=N/N、pct=100.00，事后极难看出是类型写错。
        contradiction = row.get("contradiction")
        if contradiction is not None and not isinstance(contradiction, bool):
            raise Reject(
                "ROW_CONTRADICTION_INVALID",
                f"第 {pos} 行 contradiction 必须是布尔 true/false，收到 {contradiction!r}"
                "（写成字符串 \"false\" 会被误当成真）",
            )
        # source 只在"这张素材是屏幕翻拍"时有意义：说明这一行的证据是屏幕外实拍到的，
        # 还是屏幕里显示出来的。屏幕里的画面一律不能作为有效证据（判 UNCERTAIN）。
        # 模型经常把可选字段写成空串而不是省掉，空串按"没写"处理，不要因此拒整单。
        source = str(row.get("source") or "").strip() or None
        if source is not None and source not in ("direct", "screen"):
            raise Reject(
                "ROW_SOURCE_INVALID",
                f"第 {pos} 行 source 只能写 direct（屏幕外实拍）或 screen（屏幕内显示），收到 {source!r}",
            )
        # 先管"自己承认来自屏幕"：不管素材有没有标翻拍，声明 screen 就不能当证据。
        # 只在 recapture 为真时校验会被绕开——模型漏标 recapture 却写 source:screen，
        # 屏幕里的内容照样算命中，门禁等于没有。
        if source == "screen" and result in ("MATCH", "MISMATCH"):
            raise Reject(
                "ROW_SOURCE_CONFLICT",
                f"第 {pos} 行写了 source:\"screen\"（证据来自屏幕内）却判 {result}。"
                "屏幕内显示的画面不能作为有效证据，这类行只能判 UNCERTAIN",
            )
        if recaptures.get(file_id) and result in ("MATCH", "MISMATCH") and source != "direct":
            raise Reject(
                "RECAPTURE_EVIDENCE_INVALID",
                f"第 {pos} 行：素材 {file_id} 已标记为屏幕翻拍，屏幕内显示的画面不能作为有效证据。"
                "屏幕里的内容一律判 UNCERTAIN（不处理，不计入命中）；"
                "只有屏幕外同时拍到的实景才能判 MATCH/MISMATCH，且须写 source:\"direct\"",
            )
        per_image[file_id].append(
            {
                "fileId": file_id,
                "itemId": item_id,
                "result": result,
                "reason": str(row.get("reason") or ""),
                "evidence": evidence,
                "contradiction": bool(contradiction),
                "source": str(source or ""),
            }
        )
        covered[item_id].append(result)

    for file_id, flagged in recaptures.items():
        if not flagged:
            continue
        # 读不出的素材本来就要写 errorReason，是否翻拍没有意义：不要求它再补一句"屏幕"，
        # 否则模型对着一个损坏文件既写损坏原因、又猜是翻拍，会被无谓拒掉。
        if reasons.get(file_id):
            continue
        # 翻拍要在明细里说清，否则人工只看到 UNCERTAIN/0%，不知道是"没拍到"还是"拍了屏幕"。
        # 只校验有没有写"屏幕"，不规定措辞。
        if "屏幕" not in summaries.get(file_id, ""):
            raise Reject(
                "RECAPTURE_SUMMARY_INVALID",
                f"素材 {file_id} 标记为屏幕翻拍，summary 必须写明是手机/电脑屏幕翻拍"
                "（例如「手机屏幕翻拍：可见状态栏与屏幕边框，未直接拍摄现场」）",
            )

    for file_id in [fid for fid in state["fileIds"] if not reasons.get(fid)]:
        if not per_image[file_id]:
            raise Reject("IMAGE_NOT_OBSERVED", f"视觉素材 {file_id} 没有任何观察结果")
    missing = [item_id for item_id, found in covered.items() if not found]
    if missing:
        raise Reject("ITEM_NOT_COVERED", f"这些视觉项没有任何素材结论：{missing}")

    write_json(
        base / OBSERVATIONS_FILE,
        {
            "rows": [row for rows in per_image.values() for row in rows],
            "images": [
                {
                    "fileId": file_id,
                    "summary": summaries.get(file_id, ""),
                    "errorReason": reasons.get(file_id, ""),
                    "recapture": recaptures.get(file_id, False),
                }
                for file_id in state["fileIds"]
            ],
        },
    )
    out(f"OBSERVED rows={len(rows)} images={len(state['fileIds'])}")


def observe_text(base: Path, state: dict[str, Any], data: dict[str, Any]) -> None:
    text_items = {item["id"]: item for item in state["items"] if item["kind"] == "T"}
    rows = data.get("rows", [])
    if not isinstance(rows, list):
        raise Reject("OBSERVE_SHAPE", "rows 必须是数组")
    if not text_items:
        if rows:
            raise Reject("NO_TEXT_ITEM", "没有文字回应项，不应提交文字判断")
        write_json(base / TEXT_OBSERVATIONS_FILE, {"rows": []})
        out("TEXT_SKIPPED no text item")
        return
    if not norm(state["remark"]):
        if rows:
            raise Reject("TEXT_WITHOUT_REMARK", "备注为空时不得提交文字判断，文字分置空")
        write_json(base / TEXT_OBSERVATIONS_FILE, {"rows": []})
        out("TEXT_SKIPPED empty remark")
        return

    seen: dict[str, str] = {}
    clean: list[dict[str, Any]] = []
    for pos, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise Reject("ROW_NOT_OBJECT", f"第 {pos} 行必须是对象")
        item_id = str(row.get("itemId") or "")
        result = row.get("result")
        if item_id not in text_items:
            raise Reject("ROW_ITEM_UNKNOWN", f"第 {pos} 行 itemId 不是文字项：{item_id}")
        if item_id in seen:
            raise Reject("ROW_DUPLICATE", f"第 {pos} 行重复判断同一文字项：{item_id}")
        if result not in TEXT_RESULTS:
            raise Reject("ROW_RESULT_INVALID", f"第 {pos} 行 result 必须是 HIT/MISS/UNCERTAIN")
        # 0.3.21：实质要求（原文只讲要做到什么、没要求写备注）不能判 HIT。
        # 备注是当事人自己写的，「我换了」不算证据；只有反过来写成「没换」才算数——
        # 那是自认不利，可以直接判不符，而且必须摘原句留证。
        if is_substantive_text(text_items[item_id], str(state.get("demand") or "")):
            if result == "HIT":
                raise Reject(
                    "SUBSTANTIVE_ITEM_HIT",
                    f"第 {pos} 行的检查项「{text_items[item_id]['requirement']}」是实质要求，不能判 HIT"
                    "（备注是自述，说做到了不算证据；只有备注写了与要求相反的事——"
                    "如要求已更换、备注写没换——才判 MISS；备注没提这一项就判 UNCERTAIN）",
                )
            if result == "MISS" and not str(row.get("evidence") or "").strip():
                raise Reject(
                    "MISSING_EVIDENCE",
                    f"第 {pos} 行判实质要求不符，必须摘备注原句作证"
                    "（业务方要看「要求说了什么」和「备注自己怎么说的」这两句）",
                )
        evidence = str(row.get("evidence") or "").strip()
        if result == "HIT":
            if not evidence:
                raise Reject("MISSING_EVIDENCE", f"第 {pos} 行 HIT 必须摘备注原句")
            # 整段命中或分句拼接都算出自备注；改写、概括仍拒（原文里确实没有那句）
            if not evidence_sourced(evidence, state["remark"]):
                raise Reject(
                    "EVIDENCE_NOT_FROM_REMARK", f"第 {pos} 行 evidence 不是备注原文：{evidence}"
                )
        seen[item_id] = result
        clean.append(
            {
                "itemId": item_id,
                "result": result,
                "reason": str(row.get("reason") or ""),
                "evidence": evidence,
            }
        )
    missing = [item_id for item_id in text_items if item_id not in seen]
    if missing:
        raise Reject("ITEM_NOT_COVERED", f"这些文字项没有结论：{missing}")

    write_json(base / TEXT_OBSERVATIONS_FILE, {"rows": clean})
    out(f"TEXT_OBSERVED rows={len(clean)}")


def main() -> None:
    args = parse_args()
    base = work_dir(Path(args.work), args.rid)
    state = read_json(base / ITEMS_FILE)
    payload = load_payload(args.payload_json)
    if args.kind == "image":
        observe_image(base, state, payload)
    else:
        observe_text(base, state, payload)


if __name__ == "__main__":
    invoke(main)
