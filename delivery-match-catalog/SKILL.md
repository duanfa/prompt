---
name: delivery-match-catalog
description: 交付物匹配的口径与脚本。定义检查项字段、匹配度公式、四态判定顺序与错误码，并提供 items/observe/score/summary 四个固定脚本的调用方式（支持图片与视频）。执行交付物与工作要求匹配、需要落盘检查项、观察素材、算分或生成最终 JSON 时使用。
contract: delivery-match-v1
version: 0.3.24
---

版本契约：delivery-match-v1。

# 技能：口径与脚本（delivery-match-catalog）

本技能不产生业务判断，只提供三样东西：**检查项与分数的口径**、**四个脚本**、**错误码含义**。

## 一、脚本（路径固定，不得搜索或改写）

|用途|固定路径|调用方式|
|---|---|---|
|环境自检（只读，诊断用）|`delivery-match-catalog/scripts/probe.py`|无必填参数；平台要求填参数时传任意占位值（如 `--hello 1`），输出一行 `PROBE {...}`|
|检查项落盘|`delivery-match-catalog/scripts/items.py`|`--rid <requestId> [--input <input.json>] [--items-json '<一行 JSON>'] [--work work] [--threshold 80] [--force]`|
|视觉素材观察（图片与视频）|`delivery-match-catalog/scripts/observe.py`|`--rid <requestId> --kind image [--payload-json '<一行 JSON>']`|
|文字项|`delivery-match-catalog/scripts/observe.py`|`--rid <requestId> --kind text [--payload-json '<一行 JSON>']`|
|算分|`delivery-match-catalog/scripts/score.py`|`--rid <requestId>`|
|话术与最终 JSON|`delivery-match-catalog/scripts/summary.py`|`--rid <requestId> [--draft-json '<一行 JSON>']`|

统一约定：

- 数据通过 **stdin 或对应脚本的 `--xxx-json`** 提交（平台不支持 stdin 时用后者，JSON 压成一行），脚本只通过 **stdout 一行结论** 回答。
- `items.py` 的 `--input` 可省略：把 `input` 对象一起放进载荷即可，不必先把 input 落成文件。
- 成功输出：`ITEMS …` / `MEDIA …` / `OBSERVED …` / `TEXT_OBSERVED …` / `TEXT_SKIPPED …` / `SCORE …` / `FINAL {…}` / `WORK …`（状态目录，排查用）；`ITEMS` 之后紧跟 `MEDIA …` 类型统计，没有交付素材时多一行 `NOTE 未提供交付素材 …`，有 PDF 时多一行 `NOTE 本期不处理 PDF …`。
- 失败输出：`REJECT <CODE> <具体原因>`，退出码 2。**不得绕过脚本自己拼结论。**
- 工作目录 `<work>/<requestId>/`，同一请求的产物依次是 `items.json` → `observations.json` / `text-observations.json` → `result.json` → `final.json`。

## 二、检查项字段

|字段|必填|说明|
|---|---|---|
|`requirement`|是|用业务语言写清的检查项，必须可被一个素材（图/视频）或一句备注回答|
|`quote`|是|交付要求或项目内容里的**原文片段**，逐字复制；脚本做子串校验|
|`kind`|是|`V` 视觉可验证 / `T` 文字可回应|
|`isKey`|是|布尔。仅当原文明确指定关键对象、必须动作、必须成果时为 `true`|
|`evidenceHint`|否|期望在画面里看到什么，供第 2 步参考|

**分类判据**

- `V`：场景、对象、动作、过程、成果本身——**只判"有没有这个东西"，不带任何数量**。图片与视频都算。
- `T`：**兜底项**——凡是不需要看画面、要求里又确实提了的事，都落 `T`（做了什么、做了多少、何时何地、交付对象；**任何数量**）。**不再要求原文写"在备注里说明"**：原文没提备注也照样立 `T`（那是实质型，判法见下）。
- 两者都不是（"按双方约定执行""符合相关规定"）：**丢弃**，不得改写。
- **`T` 项分两种，判法完全不同**（脚本按 `quote` 所在整句自动区分：整句里有 `备注/说明/注明/写明/写清/标注/载明/填写/文字` 即说明型）：
  - **说明型**：原文明确要求写备注 → 核备注有没有写到。写到 `HIT`，没写/写少了 `MISS`。
  - **实质型**：原文只说"要做到什么" → 只核备注自述有没有跟要求打架。**不许判 `HIT`**（`SUBSTANTIVE_ITEM_HIT`：备注是自述，说做到了不算证据）；备注写了相反的事判 `MISS` 并**必须摘原句**（`MISSING_EVIDENCE`）；备注没提判 `UNCERTAIN`。实质型判 `MISS` 会让**整单判 `MISMATCH`**（`SUBSTANTIVE_UNMET`），画面全满分也不翻案。
  - 为什么要有实质型：真机单子要求「本班次排烟滤网已经更换」，备注写「本班次排烟滤网未更换」，改之前这句要求既进不了 `V`、又立不了 `T`，被静默丢掉，系统给出备注 100%。**判不了的句子宁可留成一条能核的 `T`，也不要扔。**
- **数量不进画面项**（`VISUAL_COUNT_ITEM_INVALID`）：要求里只要带数量——`完成 10 个包裹的扫描`、`接待 50 位顾客`、`交付 3 份岗位排班表截图`、`办公区须有 3 张工位桌`、`照片里应看到 5 份签字文件`——数字都**不得写进 `V` 项**，也即**画面里的数量同样不进画面项**。两条理由都实测过：视觉模型数数不准（公开基准 4 个以内约 85~91%、7 个掉到 48~56%），而且一张照片往往只拍得到一角（交十份只拍到三份），数字留在画面项会被判成不符（真机里就出过：`V` 项写成"画面可见完成包裹扫描 10 件"，照片只拍到一个工位，整单从通过翻成驳回）。拆法：拆 `V`（只写有无，**不带数字**）+ `T`（数量那半），`quote` 可重复——句中提了备注要求的是**说明型**，没提的是**实质型**（判法如上一节，不许判 `HIT`）。门禁只认"数字 + 计数单位"（张/份/个/件/单/名/人…），"二楼门头""A4 纸""5S 标识"这类非数量的数字不受影响。
- **附件个数不单独成项**："上传几张图片""几段视频""几段文字说明"这类**提交附件的个数**不得单独拆成检查项：交几个附件由提交侧决定，不归这里判，模型也数不准。句子还有可判内容时照常拆，但 `requirement` 只写内容、不写个数；整句只有个数时**丢弃**；要求写几张都不判——不要因为交的比要求少就判不匹配。

三类"量"别混：**提交附件个数**整条不判；**内容/动作的数量**（几张桌子、几份文件、完成多少件）不判画面，`V` 只核有无、数量交 `T`（说明型核备注写没写，实质型只核有没有说反）；**非数量的数字**（楼层、编号、规格、时间）不影响判类型。

- **纯备注型要求：只交 `T` 项是合法的**（`visualTotal=0`、`textTotal>0`）。交付要求整份只对备注提要求时（"备注须写明：1）到岗 2 人；2）服务时段 9:00 至 18:00；3）派发不少于 480 份"），本来就提不出画面项——**不要造一条 `V` 项来凑数**（分母灌水，还会判出假的不符），**也不要因为"没有 V 项"把 `T` 项一起丢掉**（那是把唯一能核的内容扔了）。这种单子最终 `UNCERTAIN`、交付匹配度置空、备注分照算。

- **判命中就别在 `reason` 里说没说到**：`MATCH` 表示备注满足了该项，`reason` 却写「未具体说明」「只提到摆放」是自相矛盾（`TEXT_MATCH_CONTRADICTION`）——这种就该判 `MISMATCH` 或 `UNCERTAIN`。真机出过一次：`result` 写 `MATCH`，`reason` 写「备注只提到现场物料摆放到位，未具体说明物料布置的工作内容」。
- **判命中的证据必须能回原文**：`T` 项的 `evidence` 要从备注里逐字摘，几处分句可以拼成一句（「招聘 2 人；9:00 至 18:00」），但不能改写、不能概括——脚本逐字核对（`EVIDENCE_NOT_FROM_REMARK`），业务方也拿这句话去比对。
- **`T` 项必须能对回原文那一句**：`requirement` 是该条 `quote` 所指要求的改写。脚本对 `T` 项核两道：`quote` 必须出自**交付要求**（否则 `T_QUOTE_NOT_IN_DEMAND`），且那一句**不能是画面要求**（否则 `T_ITEM_IS_VISUAL`——"须同时可见，照片 1 至 3 张"是对画面的要求，该落 `V` 项；句中有 `备注`、`说明`、`注明`、`写明`、`写清`、`标注`、`载明`、`填写`、`文字` 之一时例外放行，那是说明型）。**这两道过了也不代表 `requirement` 写对了**，张冠李戴脚本看不出语义。**`T` 兜底不等于什么都能塞**：交付要求里没有这件事（从项目内容 `projCont` 里摘"完成门店物料布置"这类动作描述）仍然会被拒。要求里有这件事、但没要求写备注时→ 交 `T`（实质型），不要丢掉。
- **提交形式不单独成项**："需提供照片""以视频形式提交"是交付形式，画面要求已在 `V` 项覆盖，不另开 `T` 项（也别写成"对应资料为照片形式提交"）。

## 三、分数口径

```
deliveryMatchPercent = 匹配的视觉项数 ÷ 可视觉验证项数 × 100    （交付物；分母 0 或未交素材 → 空）
remarkMatchPercent   = 命中文字项数 ÷ 文字项数 × 100           （交付备注；空或无文字项 → 空）
```

- "无法确认"计入分母，但不算命中，也**不等于不匹配**（不判 `MISMATCH`）。三种结局要分清：个别项无法确认只是拉低分数；**所有项都无法确认**时匹配度自然算成 0（结论仍是 `MANUAL`）；而**素材全部读不出**属于技术失败，直接置空、不按 0 算，结论同样是 `MANUAL`。
- **屏幕翻拍**（对着手机/电脑屏幕拍的素材）：屏幕内显示的画面**不是有效证据**，只靠屏幕才能看到的项按"无法确认"处理，**不是不匹配**；屏幕外同时拍到的实景仍然有效。全部素材都是翻拍时，所有项都无法确认 → 匹配度 0、结论 `MANUAL`，`reason` 里会点名是翻拍。
- **一个素材都没交**（`deliveryVouchers` 为空）：分母仍按检查项算，但 `deliveryMatchPercent` 置**空**（不是 0，避免被读成"全都不符"），结论 `MANUAL`，`reasonCode=NO_ATTACHMENT`。
- **素材全部读不出**（下载失败、格式损坏、视频无法预览、PDF 本期不支持）：同样置**空**、结论 `MANUAL`（`reasonCode=ALL_MEDIA_UNREAD`）——这是技术性读不出，不是"交错了东西"，给 0 分会被读成全都不符。部分读不出时照常算分，读不出的那些项按无法确认计入分母。**读不出的素材不能当证据**：写了 `errorReason` 的素材，对应行只能判 `UNCERTAIN`（`UNREADABLE_MEDIA_RESULT`），判命中或判不符都会被拒。
- 分母是**检查项**，不是素材个数；同一检查项被多张图或视频命中只算一次。
- **备注分要能逐条复核**：最终 JSON 的 `remarkDetails` 每个文字项一条，`result` 与逐图明细**同一套取值**——`MATCH` 备注里摘得出满足该项的原句、`MISMATCH` 备注没提到或与要求不符、`UNCERTAIN` 提到了但判断不了、`null` 表示备注为空未参与计算；`evidence` 是备注原句。内部判断用的是 `HIT`/`MISS`，那只是模型写载荷时的词，**对外一律换成上面这套**，结果里不该出现 `HIT`/`MISS`。备注分为空（有文字项）时逐条都是 `null`，这样能看出"要求里有这项、只是没写"；要求里**没有**文字项时则是空数组 `[]`，两种情况别混。
- 交付物分涵盖图片与视频，字段名 `deliveryMatchPercent` 不因媒介而改。
- 阈值比较用**原始精度**，输出才保留两位小数。
- 备注分**不进交付分**（两个分数各自独立、不合并）、不设阈值。所以"几张几份、完成多少件"这类数量落在 `T` 项时，核的只是**备注里写了什么**：说明型看有没有写到、写得够不够（写"完成 8 件"记 `MISMATCH` 并在 `reason` 写清写的是 8 件，只写"已完成"没写数字也记 `MISMATCH`）；实质型只看有没有跟要求说反（说反记 `MISMATCH`、没提记 `UNCERTAIN`、**不给 `HIT`**）。本期没有客观数据源可核实际是否真做到，靠提交方在备注里自证。**"不影响结论"只对说明型成立**：说明型记不匹配只落在备注分上，交付分与结论都不动；**实质型记不匹配会让整单 `MISMATCH`**（`SUBSTANTIVE_UNMET`）——那不是分数机制在起作用，是"备注自己写着没做到"这个事实本身。话术里不得据此宣称"数量已达标"。
- **备注分与交付分同进同退**：`UNCERTAIN` 的文字项同样计入分母、不算命中（与视觉项同一规则），所以"备注没提某一项"会把备注分拉低——话术会把这些项按「无法确认」点名，人看得出原因。
- 明细计数（`visualTotal` = `visualMatched` + `visualUncertain` + `visualMismatched`，`textHit ≤ textTotal`）只用于脚本内部校验，**不对外返回**；三者之和对不上会被最终校验拒绝。

## 四、判定顺序（脚本执行）

0. 有实质型 `T` 项被判不符（备注自认没做到）→ `MISMATCH`（`SUBSTANTIVE_UNMET`）。排最前：技术性缺失（没交素材、读不出）不该盖过"备注自己写着没做"这个事实
1. 无可验证项 → `UNCERTAIN`
2. 没有交付素材（`fileIds` 为空）→ `MANUAL`，匹配度置空
3. 矛盾证据（显式 `contradiction`，含**文不对题**：素材主体与要求所指对象品类不符，或同一项既有 `MATCH` 又有 `MISMATCH`）→ `MISMATCH`。标了 `contradiction` 的那一项会被直接记成不符，不会留在"无法确认"里
4. 有视觉项被明确判为 `MISMATCH` → `MISMATCH`
5. 关键项全部 `MATCH` 且原始分数 ≥ 阈值 → `MATCH`
6. 其余 → `MANUAL`

`MANUAL` 只是"证据不足，转人工"，**不等于验收不通过**。一个素材都没交、素材全部读不出，都落 `MANUAL`（不是 `UNCERTAIN`，也不是 `MISMATCH`）。

## 五、错误码

出现 `REJECT` 时按下表修正，**不要试图绕过**：

|码|含义|修正方式|
|---|---|---|
|`STATE_MISSING`|上一步产物不存在|按顺序先跑上一步|
|`INPUT_UNREADABLE` / `INPUT_NOT_JSON` / `INPUT_NOT_OBJECT`|任务 input 读不到、不是合法 JSON、结构不对|检查 `--input` 路径与网关传入的报文|
|`NO_ATTACHMENT` / `FILEID_REQUIRED` / `FILEID_DUPLICATE`|`deliveryVouchers` 不是数组、缺 fileId 或重复；或者一个素材都没有却去跑第 2 轮|按数组传附件；没有素材时跳过第 2 轮直接算分（结论会是 `MANUAL`）|
|`EMPTY_DELIVERY_REQUIREMENT`|交付要求为空却提交了检查项|提交空 `items`|
|`ITEM_QUOTE_EMPTY` / `ITEM_NOT_IN_SOURCE`|没摘原文，或摘的不是原文|逐字复制原文片段|
|`ITEM_KIND_INVALID` / `ITEM_ISKEY_INVALID`|字段类型不对|`V`/`T`、布尔值|
|`ITEM_DUPLICATE`|同一条要求提交了两次|合并为一条（重复会稀释分母）|
|`TOO_MANY_TEXT_ITEMS`|文字项超过 5 个|按原文顺序保留最关键的 5 条|
|`TEXT_MATCH_CONTRADICTION`|某条备注明细判 `MATCH`，`reason` 里却说该项没说到（「未具体说明」「只提到」「没有体现」）|结论与说明对不上：这种情况该判 `MISMATCH` 或 `UNCERTAIN`，别一边判命中一边说没说到|
|`FINAL_TEXT_EVIDENCE_UNSOURCED`|最终 JSON 里有一条备注明细判 `MATCH`，但 `evidence` 在备注里找不到（正常情况下第 3 轮已经拦过，到这里说明是手写或改过产物）|`remarkDetails` 由 `summary.py` 生成，不要手写；确有空子时逐字摘备注原句|
|`T_QUOTE_NOT_IN_DEMAND` / `T_ITEM_IS_VISUAL`|文字项的 `quote` 摘到了项目内容里；或那一句是**画面要求**（"须同时可见""照片 1 至 3 张"）却写成了 `T` 项|`T` 项只从交付要求里摘；画面要求落 `V`；要求里有这件事但没要求写备注时交 `T`（实质型），**不要丢**|
|`SUBSTANTIVE_ITEM_HIT`|实质型 `T` 项（原文没要求写备注）被判成 `HIT`|备注是自述，说做到了不算证据。备注写了相反的事→`MISS`+摘原句；没提→`UNCERTAIN`；**没有第三种**|
|`NO_VISUAL_ITEM`|这条要求没有视觉项：可能是纯备注型（正常，只交 `T` 项即可），也可能是一条项都没交|纯备注型：交 `T` 项、跳过第 2 轮；**不要把 `T` 项也丢掉**，也不要造 `V` 项凑数。一条项都没有：补出能核的项|
|`VISUAL_COUNT_ITEM_INVALID`|视觉项带了数量（"画面可见完成包裹扫描 10 件""画面可见 3 张工位桌"）|`V` 项去掉数字、只写"有没有这个东西"；数量那半另立 `T` 项（提了备注要求是说明型，没提是实质型），不要丢|
|`FILEID_MISMATCH`|`images` 与输入 fileId 集合不一致|按输入逐个列出，不多不少|
|`IMAGE_NOT_OBSERVED`|有可读素材没有观察结果|补该素材的结论|
|`OBSERVATIONS_MISSING`|有视觉项且有素材，却没跑第 2 轮就调用算分|先跑 `observe.py --kind image`；不要指望算分兜底成 `MANUAL`（那会给出 0%，被读成「全都不符」）|
|`ITEM_NOT_COVERED`|有检查项没有结论|逐项补齐|
|`TEXT_NOT_OBSERVED`|有文字项且备注非空，但没跑文字判断|补跑 `observe.py --kind text`|
|`ROW_*` / `OBSERVE_SHAPE`|行结构、fileId、itemId、result 不合法，或 images/rows 不是数组，或 `contradiction` / `recapture` 不是布尔，或 `source` 不是 `direct`/`screen`|按枚举与结构修正；`result` 只收大写枚举 `MATCH`/`MISMATCH`/`UNCERTAIN`；`contradiction`、`recapture` 必须是 JSON 布尔 `true`/`false`，写成字符串 `"false"` 会被当成真|
|`ROW_SOURCE_CONFLICT`|某行写了 `source:"screen"`（自认证据来自屏幕内）却判 `MATCH`/`MISMATCH`|屏幕内的一律判 `UNCERTAIN`；`direct` 只在屏幕外真的能看到该要素时用|
|`UNREADABLE_MEDIA_RESULT`|素材已写 `errorReason`（下载失败、文件损坏、PDF 不支持），对应的行却判了 `MATCH`/`MISMATCH`|读不出的素材没有画面可看，对应项只能判 `UNCERTAIN`；读不出就照实写 `errorReason`，不要猜结论|
|`RECAPTURE_EVIDENCE_INVALID`|翻拍素材（`recapture:true`）上把屏幕里的内容判成 `MATCH`/`MISMATCH`|屏幕内的一律判 `UNCERTAIN`；只有屏幕外实拍到的才能判命中，并写 `source:"direct"`|
|`IMAGE_RECAPTURE_INVALID` / `RECAPTURE_SUMMARY_INVALID`|`recapture` 不是布尔；或标为翻拍却没在 `summary` 里写明是屏幕翻拍|写 `true`/`false`；`summary` 要出现「屏幕」二字说明翻拍痕迹|
|`ITEMS_NOT_LIST` / `ITEM_NOT_OBJECT` / `ITEM_REQUIREMENT_EMPTY`|items 不是数组、某项不是对象、缺 requirement|按第二节字段重写|
|`STDIN_NOT_JSON` / `STDIN_NOT_OBJECT`|stdin 不是合法 JSON，或顶层不是对象|只传 JSON，别夹日志或多余引号|
|`ARG_JSON_INVALID`|`--xxx-json` 的内联 JSON 不合法或不是对象|压成一行、检查引号转义|
|`REQUEST_ID_MISSING` / `REQUEST_ID_INVALID`|没给 requestId，或含 `/` `\` `:` `..` 等路径字符|传 `--rid <requestId>`|
|`STATE_CORRUPT`|上一步产物被写坏（不是合法 JSON）|删掉该产物重跑上一步|
|`STATE_EXISTS`|同一 requestId 已有检查项，拒绝覆盖|换新 requestId；确需覆盖加 `--force`|
|`NO_TEXT_ITEM`|没有文字项却提交了文字判断|跳过第 3 轮，不要调 `--kind text` 提交 rows|
|`MISSING_EVIDENCE`|判 MATCH/MISMATCH/HIT 却没给证据，或**实质型 `T` 项判了不符却没摘备注原句**|补画面位置或备注原句（实质型判不符的证据就是"备注自己怎么说的"那句）|
|`EVIDENCE_NOT_FROM_REMARK`|HIT 的原句不在备注里（改写过、凭空写的都到这）|逐字摘备注原句；把备注里几处分句拼成一句也可以，但每个分句都得在原文里|
|`TEXT_WITHOUT_REMARK`|备注为空却提交文字判断|不要提交，文字分自动置空|
|`THRESHOLD_INVALID`|阈值不在 0~100|传合法值|
|`FINAL_TEXT_DETAILS_MISSING` / `FINAL_TEXT_DETAILS_INCOMPLETE`|`remarkDetails` 不是数组，或条数与文字项数不一致，或某项缺 `requirement`|由 summary 生成，不要手工拼；缺项先查第 3 轮是否漏判|
|`FINAL_TEXT_RESULT_INVALID`|备注明细的 `result` 不是 `MATCH`/`MISMATCH`/`UNCERTAIN` 或空，或与 `remarkMatchPercent` 不同进同退（有分却无结论、无分却有结论）|不要把内部词 `HIT`/`MISS` 写进结果；判 MATCH 用 `MATCH`|
|`FINAL_TEXT_EVIDENCE_MISSING`|备注明细判 `MATCH` 却没摘备注原句|`evidence` 必须是备注原文子串，逐字摘|
|`TEXT_RESULT_UNMAPPED`|内部文字结论没有对应的对外词|内部新增枚举时同步 `TEXT_RESULT_MAP`，不要放过陌生值|
|`FINAL_*`|最终 JSON 字段、计数、fileId 不一致|按提示修正上游，不要改 summary|

## 六、禁止

- 不得用 Read/Write/Edit 直接改 `work/` 下的任何文件。
- 不得自行计算分数或改写 `FINAL`。
- 不得为了让流程跑通而删检查项、改 fileId、放宽证据。
