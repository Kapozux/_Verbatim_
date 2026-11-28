"""
博主解读：证据卡两段式 —— 逐期只做中立抽取，评判/风格采纳全部上移到合并层。

  1. analyze_episode()  逐期 → 结构化"证据卡"（原子观察 + 逐字引文 + 时间戳 + 证据层）
                        + 三个可数修辞指标（hype/hedge/tradeoff）+ 疑似 ASR 误识实体。
                        零评判、离线。
  2. synthesize()       只吃卡片（不再吃全文）→ 人物画像。母题归纳、风格采纳、批判都在这层，
                        每条结论必须能点回某张卡的引文；批判强度由 critique_level 调（只调语气，
                        不调证据松紧）。
可选 verify=True：逐期附一节联网核实脚注，只作脚注、绝不进卡片/画像结论。
"""

import json
import os
import re
import time
from datetime import datetime

from config import (GEMINI_ANALYSIS_MODEL,
                    GEMINI_EXTRACT_MODEL, GEMINI_FALLBACK_MODELS,
                    ALIYUN_COMPAT_BASE,
                    OPENROUTER_COMPAT_BASE, resolve_analysis,
                    make_gemini_client)
import config
from harness import fanout, agent
import usage

_CALIBRATION_RULES = """【校准兜底 · 必守】
- 今天是 {today}。内容可能涉及你知识截止之后的论文/模型/事件。**不认识 ≠ 不存在 ≠ 编造。**
- 不许判"造假/虚构"。涉及外部事实而无法确认的，一律记"未能核实"，不下真伪判决。
- 保留说话人的存疑标注；区分"他的主张 / 他转述来源 / 他自己标存疑"。"""

# ---- 逐期：抽取证据卡（中立、结构化、离线、零评判）----
CARDS_PROMPT = """你的任务是**中立抽取证据卡**：不评价、不判断、不润色、不下结论。从「{author}」这期《{title}》的转写抽出结构化证据。

严格只输出 JSON：
{{
  "cards": [
    {{"obs": "一条原子观察（他的一个主张／一个修辞手法／一个叙事框架，客观描述，不带评价词）",
      "quote": "支撑它的逐字原话（照抄转写，别改写）",
      "timestamp": "该原话的时间戳（从转写行首 [MM:SS] 取，取不到留空）",
      "layer": "转写自证 | 他的主张 | 外部核实",
      "topic": "这张卡谈的话题，2~6 个词的短语（如 AI 与就业 / 房价 / 冷启动获客）",
      "stance": "pro | con | mixed | neutral | none",
      "prediction": false}}
  ],
  "metrics": {{
    "hype":     {{"count": 0, "examples": ["最高级/军备竞赛类原话，如 碾压/秒杀/新王/无敌/彻底取代/判死刑"]}},
    "hedge":    {{"count": 0, "examples": ["待验证/尚未/存疑/未开源/自己核 类原话"]}},
    "tradeoff": {{"tech_count": 0, "with_tradeoff": 0, "examples": ["介绍某技术时确实提到了代价/权衡的原话"]}}
  }},
  "asr_suspects": ["疑似语音识别错误的实体名，照抄听错的样子（如 千万三 / Dora-CIT）"]
}}

规则（必守）：
- layer：修辞/叙事/措辞观察 = 转写自证；他下的事实/性能/预测判断 = 他的主张；只有你确凿的外部事实核对才 = 外部核实（默认几乎不用）。
- 卡片里**不许出现评价词**（不写"浮夸/严谨/高明/盲区"），只客观描述 + 引文。评价是合并层的事。
- quote 必须是转写里的逐字原话，能让人点回原文。
- **语言跟随转写**：obs、topic 用转写内容本身的语言写——英文视频就写英文，中文视频写中文。（这段说明是中文，不代表输出要用中文。）
- topic：同一期里谈同一件事的卡用同一个 topic 写法；纯修辞/叙事手法的卡也填它服务的话题。
- stance：他在这张卡里对该话题的态度——pro 看好/支持、con 看空/反对、mixed 两面都说、neutral 只描述不表态、none 不是观点（修辞、格式、寒暄）。
- prediction：只有**对外部世界可在日后核对的预测**才填 true（某市场/技术/公司/政策/趋势将会怎样）；给观众的建议、对"你"会怎样的警告、对现状或过去的描述（包括讲故事时的"接下来几年他付出了代价"）、反问、假设、比喻、转述别人的计划、研究结论，一律 false。拿不准填 false。
- metrics：hype/hedge 的 count = 出现次数，examples 放几条代表原话；tradeoff 的 tech_count = 他介绍了几个技术，with_tradeoff = 其中几个提了代价。
- asr_suspects：只放疑似识别错误的**实体名**——这是转写质量问题，不是他的语言风格。
- 今天是 {today}，不认识的新词照抄，别判真假、别猜"正确写法"。

转写：
{transcript}"""

# ---- 可选：联网核实（仅脚注，不进卡片/画像）----
VERIFY_PROMPT = """（联网核实 · 仅作脚注）下面是从一期抽出的、依赖外部事实的 claim。用 Google 搜索逐条核对，只输出一节 Markdown：

## 事实核对（脚注 · 不改变对这个人的解读）
- 每条：`claim → 真实 / 未找到 / 有出入`，加一句依据（给得出源就给源）。
- 疑似语音识别错误的实体，先搜正确写法再核。

claims：
{claims}"""

# ---- 转写体检：模型只「标」出识别垃圾，删除交给确定性代码 ----
REVIEW_PROMPT = """下面是一段语音转写（ASR），每行 [编号] 文字。找出【明显是识别垃圾】的段：静音幻听、模型卡死的重复循环、无意义碎片、整段逐字复读。

只输出 JSON：{{"drop": [[起,止], ...]}}（闭区间编号）。
铁律：
- 只删明显垃圾；真实说话内容一律保留，再短也留（"对""OK""好"）。
- 逐字复读只删重复的那几条，保留第一条。
- 拿不准 → 不删。**不要改写任何文字**，只返回要删的编号区间。

段：
{body}"""


def review_transcript(segments, preset=None, window=180):
    """模型体检：返回「该删的段索引」集合（模型只标，代码删）。

    分窗送（每窗 window 段）控 token；用便宜的抽取模型。
    无 key / 出错 / 无结果 → 返回空集合，绝不误伤。
    """
    if not segments:
        return set()
    provider, extract_model, _ = resolve_analysis(preset)
    provider, extract_model = _route_episode(provider, extract_model,
                                             ' '.join(str(s.get('text') or '') for s in segments if isinstance(s, dict)),
                                             preset)
    drop = set()
    for base in range(0, len(segments), window):
        chunk = segments[base:base + window]
        body = '\n'.join(
            "[%d] %s" % (i, re.sub(r'\s+', '', (s.get('text') or ''))[:60])
            for i, s in enumerate(chunk))
        try:
            obj = agent(lambda p: _llm(p, provider, extract_model, purpose='review'),
                        REVIEW_PROMPT.format(body=body), schema=['drop'])
        except Exception:  # noqa: BLE001
            obj = None
        win_drop = set()
        for r in (obj or {}).get('drop', []) or []:
            try:
                a, b = int(r[0]), int(r[1])
            except (ValueError, TypeError, IndexError):
                continue
            for k in range(max(0, a), min(len(chunk), b + 1)):
                win_drop.add(base + k)
        # 代码级保险：单窗删除 > 40% 视为模型判乱了，整窗判决作废——
        # 宁可漏删噪声，绝不误删真内容（模型幻觉可能返回一整窗）
        if chunk and len(win_drop) > len(chunk) * 0.4:
            continue
        drop |= win_drop
    return drop


# ---- 合并层：人物画像（只吃卡片；批判档位只调语气）----
_TONE = {
    'descriptive': '只描述、不评判：呈现他的母题/风格/指标分布，不下价值判断、不展开"盲区/缺陷"。',
    'analytical': '可指出系统性盲区与回避，但归因克制：只依据证据说"他在 X 上回避 Y"，不猜动机、不夸大。',
    'sharp': '可以明确下判断、语气锋利直接。但证据标准丝毫不变：每条评判仍须挂证据层标签、仍须能点回引文——提升的只是语气强度，不是证据松紧。',
}

PORTRAIT_PROMPT = """你会收到「{author}」{n} 期的**证据卡 + 修辞指标**（不是全文）。基于这些卡片综合成一份人物画像（Markdown）：这个人怎么看、怎么思考他的领域。

{lang_line}（下面的小标题是示例，请按输出语言翻译。）

{rules}

【评判档位：{level}】{tone}

【硬约束 · 任何档位都必守】
- 每条评判性结论必须挂证据层标签〔转写自证〕/〔他的主张〕/〔外部核实〕，且能点回某张卡的引文；点不回引文的**不许写**。
- 他的判断/预测一律挂〔他的主张〕，**不许**洗成你自己的客观结论。
- 涉及外部事实的只标"未核实/流行说法"，**不要背书**（别把营销回声当已核实）。
- 只做行为对比、**不猜动机**（可写"他只在非开源项目上 hedge、别处浮夸"，不许写"为维持人设"）。
- 区分"他个人的选择性回避"与"这个体裁天生不做的事"，后者别算进他的盲区。
- 跨语境的态度不一致，如实描述为"不一致"（如"对开源项目 hedge、对闭源项目浮夸"）；**不许**升级成"双重标准/知行不一/虚伪"这类道德指控——证据只支撑到不一致，支撑不到诛心。
- 修辞结论用给到的 hype/hedge/tradeoff 跨期分布支撑；**不要**输出"客观性/可信度"这类合成总分，只用可数分项。
- 卡片带 speaker 字段的，说明这句话是谁说的：连麦嘉宾 / 采访者 / 听众的话**不许**当成{author}本人的观点。
- 疑似 ASR 误识的实体名属于转写质量，放最后的「转写质量说明」里，**不许**当成他的语言风格。

# {author}：人物解读（基于 {n} 期）

## 他怎么看他的领域
他对这个领域的总体世界观/判断（记住这些是他的，挂〔他的主张〕）。

## 思维方法与母题
跨期反复出现的思考方式、判断偏好、执念。以〔转写自证〕为主。

## 叙事与修辞风格
用 hype / hedge / tradeoff 的跨期分布 + 卡片引文支撑：他在哪些事上浮夸、在哪些事上 hedge、介绍技术时提不提代价。

## 系统性盲区
（descriptive 档可略过或只陈述事实；analytical/sharp 才展开。区分个人回避 vs 体裁固有。）

## 综合印象（本节为 {level} 档下的判断，换档/换语气可能变化）
读完这些他是个怎样的创作者/思考者。分析者视角，但把"他的主张"和"你的判断"分清。尽量把总体判断锚到可数指标（hype/hedge/tradeoff 的跨期分布）上，而不是笼统的情绪定性。{impression}

## 转写质量说明
本报告基于的转写可能含语音识别错误，下列实体名可能失真（仅元数据，非其风格）：按卡片里的 asr_suspects 汇总。

证据卡与指标（JSON）：
{digest}"""

# ---- 证伪层：从画像抽论断 → 逐条 skeptic 反驳 → 撑不住就砍 ----
CLAIMS_PROMPT = """下面是一份对「{author}」的人物画像。抽出其中**评判性 / 概括性的论断**——即对这个人下的判断（他的思维偏好、修辞风格、盲区、总体印象等），不是纯转述、不是小标题、不是元说明（如"转写质量说明"）。

只输出 JSON：{{"claims": ["论断一（尽量照抄画像原句）", "论断二", "..."]}}
只抽**可被证据检验**的判断句；最多 25 条，挑最实质的。

画像：
{portrait}"""

SKEPTIC_PROMPT = """（证伪 · 唱反调）下面有一条对「{author}」的论断，和一批从他视频抽出的证据卡。你的任务是**尽力反驳它**：卡片到底撑不撑得住？

只输出 JSON：{{"verdict": "成立 | 夸大 | 不成立", "why": "一句话依据", "support_quote": "能撑住它的逐字引文，没有留空"}}

判据：
- 成立：至少一张卡的引文能直接支撑。
- 夸大：有影子但说过头了（如证据只到"前后不一致"，论断却说成"虚伪/双标"）。
- 不成立：没有卡片支撑，或与卡片矛盾。
- **拿不准 → 往"夸大/不成立"靠，别轻易放行。**

论断：{claim}

证据卡（JSON）：
{cards}"""

REVISE_PROMPT = """下面是一份人物画像，和对其中若干论断的**证伪结果**。据此修订：
- 判"不成立"的论断：**删掉**。
- 判"夸大"的论断：**改写softer**，只说到证据撑得住的程度。
- 其余不动。保持原结构、原语言、原证据层标签。

输出修订后的画像正文，并在**末尾加一节**：
## 证伪留痕
逐条列出被删/改的论断 + 判定（不成立/夸大）+ 一句依据。

原画像：
{portrait}

证伪结果（JSON）：
{verdicts}"""

_SYNTH_CHAR_LIMIT = 600_000
_VERIFY_DIGEST_CHARS = 60_000    # 证伪时每条论断重发的证据上限（控成本，见 _verify_portrait）
_MAX_ATTEMPTS = 3

# 期数超过这个就走 map-reduce：分批做中间简报再合成，
# 而不是把几百期卡片硬塞一个 prompt（旧 _digest 会砍卡片、越多期砍越狠）。
_BATCH_SIZE = 24
_BRIEF_CONCURRENCY = 6

# ---- map 阶段：把一批期压成紧凑的中间简报（便宜模型、保留代表性引文供溯源）----
BRIEF_PROMPT = """你会收到「{author}」其中 {n} 期的**证据卡 + 修辞指标**。把这一批压成一份**紧凑的中间简报**（Markdown），供后续跨全部期综合用。**只提炼、不下最终结论、不评判整个人**。

要求：
- 按**反复出现的母题 / 立场 / 修辞手法**归拢，别按期逐条罗列。
- 每个母题下保留 1~2 条**最具代表性的逐字引文 + [时间戳] + 期名**，供后续溯源。
- 保留证据层标签（〔转写自证〕/〔他的主张〕/〔外部核实〕）。
- 末尾一行汇总本批的 hype / hedge / tradeoff 计数。
- 跟随卡片语言。

证据卡与指标（JSON）：
{digest}"""


def _rules():
    return _CALIBRATION_RULES.format(today=datetime.now().strftime('%Y-%m-%d'))


# ---- 输出语言：'auto' 跟随内容 / 'en' / 'zh'。注入到所有「产出文档」的 prompt ----
_LANG_LINES = {
    'auto': '**Output language: follow the language of the source content.**',
    'en': '**Output language: write the ENTIRE output in English '
          '(headings, labels, and body). Keep verbatim quotes in their original language.**',
    'zh': '**输出语言：全文用简体中文（标题、标签、正文），不要写成繁体。逐字引文照抄原文，不改语言、不改简繁。**',
}
# 来源本身是繁体时用这句（不写简繁，跟 #11 之前一样）
_LANG_LINE_ZH_TRAD_SOURCE = '**输出语言：全文用中文（标题、标签、正文）。逐字引文保留原语言。**'


def _lang_line(lang, episodes=None, text=''):
    """'auto' 时按证据卡里的原话判断中英，明确写进提示词——只写「跟随原文」时模型会跟着中文提示词写中文
    （2026-10-03 All-In 英文笔记本的综述成了中文）。判断不了才退回「跟随原文」。
    中文要写明简体：只写「用中文」时模型偶尔整篇写成繁体（#11）。原话本身是繁体的不写这句。"""
    import textlang
    if episodes:
        quotes = ' '.join(str(c.get('quote') or '') for e in episodes for c in (e.get('cards') or [])[:40])
        if (lang or 'auto') == 'auto':
            lang = textlang.detect(quotes) or 'auto'
        text = quotes
    # text：没有证据卡的调用方（小红书报告）传来源文本，只用来看是不是繁体，不用来判中英
    if lang == 'zh' and textlang.is_traditional(text):
        return _LANG_LINE_ZH_TRAD_SOURCE
    return _LANG_LINES.get(lang or 'auto', _LANG_LINES['auto'])


def _call_gemini(prompt, grounded=False, model=None, purpose='analysis', thinking=None):
    """带重试的 Gemini 调用。grounded=True 开 Google 搜索。model 缺省用合成模型。
    purpose 只用于记账（usage.db 里按用途汇总）。thinking：思考 token 上限（None = 模型自己定）。
    摘要 / 问答 / 打标签这类机械活，内容跟中国议题无关时先走 DeepSeek（llmroute），失败再回到这里。"""
    import llmroute
    out = llmroute.claude_text(prompt, purpose, web=True) if grounded else llmroute.text(prompt, purpose)
    if out:
        return out
    api_key = config.gemini_key()
    if not api_key:
        raise RuntimeError('GEMINI_API_KEY 未设置')

    client = make_gemini_client(api_key)
    cfg = None
    if grounded or thinking is not None:
        from google.genai import types
        cfg = types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())] if grounded else None,
            thinking_config=types.ThinkingConfig(thinking_budget=thinking) if thinking is not None else None,
        )

    # 模型降级链：主模型 → 兜底模型（去重保序）。某个模型限流/挂了就换下一个。
    ladder = []
    for m in [model or GEMINI_ANALYSIS_MODEL, *GEMINI_FALLBACK_MODELS]:
        if m and m not in ladder:
            ladder.append(m)

    last_err = None
    for m in ladder:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                resp = client.models.generate_content(
                    model=m, contents=prompt, config=cfg
                )
                usage.record_gemini(resp, m, purpose)
                text = (resp.text or '').strip()
                if text:
                    return text
                last_err = RuntimeError('Gemini 返回空文本')
            except Exception as e:  # noqa: BLE001
                last_err = e
                s = str(e)
                transient = any(k in s for k in (
                    '429', 'RESOURCE_EXHAUSTED', '503', 'UNAVAILABLE',
                    'overloaded', 'deadline', 'timeout',
                    # 网络断连（代理切换、SSL 握手被掐）：换模型也没用，等一下重试
                    'EOF occurred', 'SSL', 'Connection reset', 'RemoteProtocolError',
                    'Server disconnected'))
                if not transient:
                    break            # 模型名错/安全拦截等：别耗重试，直接换下一个模型
                if attempt < _MAX_ATTEMPTS:
                    time.sleep(5 * attempt)
        # 该模型跑不通 → 降级到链条里的下一个
    raise RuntimeError(f'Gemini 调用失败（已试模型 {ladder}）: {last_err}')


_TRANSIENT = ('429', 'RESOURCE_EXHAUSTED', '503', 'UNAVAILABLE', 'overloaded', 'deadline', 'timeout',
              'EOF occurred', 'SSL', 'Connection reset', 'RemoteProtocolError', 'Server disconnected')


def _call_gemini_stream(prompt, model=None, purpose='analysis'):
    """流式版 _call_gemini：边生成边 yield 文字片段。降级链 / 重试和 _call_gemini 一样，
    但只在**还没吐出任何字**之前换模型或重试——吐了一半再换模型，前端会看到两段拼起来的话。

    调用方中途不要了（close 生成器，比如用户点了停止）：拿不到 usage_metadata，
    按已发的 prompt + 已收到的字粗估一笔记账，不让这次花费消失。
    内容跟中国议题无关时先走 DeepSeek 的流式（llmroute），连不上再回到 Gemini。"""
    import llmroute
    cheap = llmroute.stream(prompt, purpose)
    if cheap is not None:
        yield from cheap
        return
    api_key = config.gemini_key()
    if not api_key:
        raise RuntimeError('GEMINI_API_KEY 未设置')
    client = make_gemini_client(api_key)
    ladder = []
    for m in [model or GEMINI_ANALYSIS_MODEL, *GEMINI_FALLBACK_MODELS]:
        if m and m not in ladder:
            ladder.append(m)

    def _est(text):
        cjk = len(re.findall(r'[一-鿿]', text))
        return cjk + (len(text) - cjk) // 4

    last_err = None
    for m in ladder:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            got, last = [], None
            try:
                for chunk in client.models.generate_content_stream(model=m, contents=prompt):
                    last = chunk
                    try:
                        t = chunk.text or ''
                    except Exception:  # noqa: BLE001  非文字片段（思考签名之类）
                        t = ''
                    if t:
                        got.append(t)
                        yield t
                if getattr(last, 'usage_metadata', None) is not None:
                    usage.record_gemini(last, m, purpose)
                else:
                    usage.record('gemini', m, purpose, input_tokens=_est(prompt),
                                 output_tokens=_est(''.join(got)))
                if got:
                    return
                last_err = RuntimeError('Gemini 返回空文本')
            except GeneratorExit:
                usage.record('gemini', m, purpose, input_tokens=_est(prompt),
                             output_tokens=_est(''.join(got)))
                raise
            except Exception as e:  # noqa: BLE001
                if got:                  # 已经吐过字：不能悄悄换模型重来，交给调用方
                    raise
                last_err = e
                if not any(k in str(e) for k in _TRANSIENT):
                    break
                if attempt < _MAX_ATTEMPTS:
                    time.sleep(5 * attempt)
    raise RuntimeError(f'Gemini 调用失败（已试模型 {ladder}）: {last_err}')


def _provider_of(base_url):
    """记账用的服务商名：按端点域名认。用户自己的端点：本机叫 local（记 $0），别处叫 custom。"""
    c = config.custom_llm()
    if c and (base_url or '').rstrip('/') == c[0]:
        return config.custom_llm_provider(c[0])
    for host, name in (('openrouter.ai', 'openrouter'), ('deepseek.com', 'deepseek'), ('moonshot.', 'moonshot')):
        if host in (base_url or ''):
            return name
    return 'aliyun'


def _call_openai_compat(prompt, model, base_url, api_key, extra_payload=None,
                        label='模型', purpose='analysis'):
    """OpenAI 兼容端点（阿里云百炼 / OpenRouter）。带重试，返回文本或抛异常。
    purpose 只用于记账。OpenRouter 请求带 usage.include，响应里就有这一笔的实际美元。"""
    import requests
    url = base_url.rstrip('/') + '/chat/completions'
    headers = {'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'}
    payload = {'model': model, 'messages': [{'role': 'user', 'content': prompt}]}
    is_openrouter = 'openrouter.ai' in base_url
    provider = _provider_of(base_url)
    if is_openrouter:
        payload['usage'] = {'include': True}
    if extra_payload:
        payload.update(extra_payload)
    last_err = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=600)
            if r.status_code == 200:
                body = r.json()
                usage.record_openai(body, provider, model, purpose)
                txt = ((body.get('choices') or [{}])[0]
                       .get('message', {}).get('content') or '').strip()
                if txt:
                    return txt
                last_err = RuntimeError('空文本')
            else:
                last_err = RuntimeError(f'{r.status_code}: {r.text[:200]}')
                if r.status_code not in (429, 500, 502, 503, 504):
                    break               # 4xx（key 错/模型名错）别耗重试
        except Exception as e:  # noqa: BLE001
            last_err = e
        if attempt < _MAX_ATTEMPTS:
            time.sleep(5 * attempt)
    raise RuntimeError(f'{label}({model}) 调用失败: {last_err}')


_CN_PROVIDERS = ('aliyun', 'deepseek', 'moonshot')


_GUARD_SOFT = {'立党', '立黨', '体制内', '體制內', '人大'}   # 博主自己的名字；职业话题里常见（考公、人民大学）
GUARD_MIN = 2
GUARD_PRESETS = ('deepseek_guard', 'deepseek_or_guard')


def _political_hits(text):
    import llmroute
    return sum(1 for m in llmroute._POLITICAL.finditer(text or '') if m.group(0) not in _GUARD_SOFT)


def _route_episode(provider, extract_model, text, preset=None):
    """普通国内预设不按整期预判（10-04 用户：国内模型报错了再回 Gemini，见 _llm）。
    deepseek_guard（10-10 用户给立党 520 期选的）：时政词出现 GUARD_MIN 次以上的期改走 Gemini 抽取档——
    百炼对这类内容可能拦、也可能悄悄删减，后者看不出来。其余期照旧走 DeepSeek。"""
    if preset in GUARD_PRESETS and provider != 'gemini' and _political_hits(text) >= GUARD_MIN:
        _, g_extract, _ = resolve_analysis('gemini')
        return 'gemini', g_extract
    return provider, extract_model


def _or_deepseek(provider, model):
    """OpenRouter 上的 DeepSeek：跟国内模型一样报错就这一次回 Gemini（欠费、审核、限流）。"""
    return provider == 'openrouter' and str(model or '').startswith('deepseek/')


def _llm(prompt, provider, model, grounded=False, purpose='analysis'):
    """按 provider 分发：gemini 走 google-genai，aliyun 走百炼，openrouter 走 OpenRouter。
    purpose：记账用途标签（cards / synth / verify / lens / brief / review / xhs …）。

    国内模型（百炼 / 官方 DeepSeek / Kimi）先发、报错再回 Gemini（10-04 用户：不要预先判断）：审核拦截、超时、接口错
    都是这一次改用 Gemini 同档模型（抽卡、体检用抽取档，其余用合成档），不整期改道。"""
    if provider == 'custom':
        # 用户自己的模型：报错就是报错，不偷偷换成云端（选本机模型多半就是为了内容不出本机）
        c = config.custom_llm()
        if not c:
            raise RuntimeError('Your own model is not set up any more (Settings → Your own model).')
        try:
            return _call_openai_compat(prompt, model, c[0], c[1] or 'none', label='Your own model', purpose=purpose)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f'Your own model ({model} at {c[0]}) failed: {str(e)[:200]}') from e
    if provider in SUB_PROVIDERS and not grounded:
        # 添加频道时选了三家订阅之一（2026-11-06）：就用它，不再让 CARDS_ENGINE / TEXT_ENGINE 换成 Claude 的默认档；
        # 撞上限 / 报错：跟国内模型一样，这一次改用 Gemini 同档。要上网核实的（grounded）只有 Gemini 能做，往下走
        try:
            return _llm_sub(prompt, provider, model, purpose)
        except Exception as e:  # noqa: BLE001
            _, g_extract, g_synth = resolve_analysis('gemini')
            print(f'[分析] {provider}:{model} 报错（{str(e)[:120]}），这次改用 Gemini')
            return _call_gemini(prompt, model=g_extract if purpose in ('cards', 'review') else g_synth, purpose=purpose)
    if provider in SUB_PROVIDERS:
        _, _, model = resolve_analysis('gemini')
        provider = 'gemini'
    if purpose == 'cards':
        out = _claude_cards(prompt)
        if out:
            return out
    if not grounded and provider != 'gemini':
        import llmroute                # Gemini 那条在 _call_gemini 里先试 Claude，这里不重复
        out = llmroute.claude_text(prompt, purpose)
        if out:
            return out
    if provider in _CN_PROVIDERS or _or_deepseek(provider, model):
        try:
            if provider == 'openrouter':
                return _llm_other(prompt, provider, model, grounded, purpose)
            return _llm_cn(prompt, provider, model, purpose)
        except Exception as e:  # noqa: BLE001
            _, g_extract, g_synth = resolve_analysis('gemini')
            print(f'[分析] {provider} 报错（{str(e)[:120]}），这次改用 Gemini')
            return _call_gemini(prompt, grounded=grounded, model=g_extract if purpose in ('cards', 'review') else g_synth,
                                purpose=purpose)
    return _llm_other(prompt, provider, model, grounded, purpose)


SUB_PROVIDERS = ('claude', 'codex', 'agy')


def _llm_sub(prompt, provider, model, purpose):
    if provider == 'claude':
        import claude_cli
        return claude_cli.text(prompt, purpose=purpose, effort='medium', model=model)
    if provider == 'codex':
        import codex_cli
        return codex_cli.text(prompt, purpose=purpose, model_id=model)
    import agy_cli
    return agy_cli.text(prompt, model, purpose=purpose)


# 抽证据卡交给本机 Claude Haiku（CARDS_ENGINE=claude，2026-10-13，ADR 0017）：订阅额度、记 $0。
# 10-13 实测 5 期（立党 4 期 + 经济课 1 期，同一段转写）：Haiku medium 卡 254 张、原话对得上 99%；
# 现有 DeepSeek 卡 228 张、89%（它当时读的是体检删过句的转写，对不上的有一部分是这个原因）；Haiku 不审查时政，deepseek_guard 那些期也不用再改走 Gemini（10-10 花了 $33）。
# 用不了 / 撞上限 / 报错：照旧走原来的模型；用户自己的模型（custom）在上面就返回了，不会走到这里。
CLAUDE_CARDS_MODEL = 'claude-haiku-5-5'


def _claude_cards(prompt):
    import claude_cli
    if not claude_cli.cards_engine():
        return None
    try:
        return claude_cli.text(prompt, purpose='cards', effort='medium', model=CLAUDE_CARDS_MODEL) or None
    except Exception as e:  # noqa: BLE001
        print(f'[分析] Claude Code 抽卡失败（{str(e)[:120]}），这次照旧走原来的模型')
        return None


def _llm_cn(prompt, provider, model, purpose):
    if provider == 'aliyun':
        key = config.dashscope_key()
        if not key:
            raise RuntimeError('DASHSCOPE_API_KEY 未设置（阿里云分析需要）')
        # 抽卡 / 体检是照原文摘：关思考。10-10 立党那期实测卡 20 → 26 张、$0.017 → $0.0025、快好几倍
        extra = {'enable_thinking': False} if purpose in ('cards', 'review') else None
        return _call_openai_compat(prompt, model, ALIYUN_COMPAT_BASE, key, extra_payload=extra,
                                   label='阿里云', purpose=purpose)
    if provider == 'deepseek':
        key = config.deepseek_key()
        if not key:
            raise RuntimeError('DEEPSEEK_API_KEY 未设置 — 在 Settings → DeepSeek 里填 key')
        return _call_openai_compat(prompt, model, config.DEEPSEEK_COMPAT_BASE, key, label='DeepSeek', purpose=purpose)
    if provider == 'moonshot':
        key = config.moonshot_key()
        if not key:
            raise RuntimeError('MOONSHOT_API_KEY 未设置 — 在 Settings → Kimi 里填 key')
        return _call_openai_compat(prompt, model, config.MOONSHOT_COMPAT_BASE, key, label='Kimi', purpose=purpose)
    raise RuntimeError(f'unknown provider {provider}')


def _llm_other(prompt, provider, model, grounded, purpose):
    if provider == 'openrouter':
        key = os.environ.get('OPENROUTER_API_KEY', '')
        if not key:
            raise RuntimeError('OPENROUTER_API_KEY 未设置 — 在 Settings → OpenRouter 里填 key')
        # reasoning: OpenRouter 的统一思考开关；对 Claude 4.6+/5 映射为 adaptive thinking。
        # DeepSeek 抽卡 / 体检关掉（跟百炼那条一样，照原文摘不用想）
        think = not (_or_deepseek(provider, model) and purpose in ('cards', 'review'))
        return _call_openai_compat(prompt, model, OPENROUTER_COMPAT_BASE, key,
                                   extra_payload={'reasoning': {'enabled': think}},
                                   label='OpenRouter', purpose=purpose)
    return _call_gemini(prompt, grounded=grounded, model=model, purpose=purpose)


def _parse_json_obj(raw):
    m = re.search(r'```json\s*(.*?)\s*```', raw, re.DOTALL)
    if m:
        raw = m.group(1)
    raw = raw.strip()
    start = raw.find('{')
    if start != -1:
        raw = raw[start:]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


# 长节目分段抽卡。整期一次抽：两小时的节目要吐出几十张卡和原话，输出被截断、JSON 不闭合，整期判失败
# （2026-10-02 All-In 两小时那期就是这样，说话人也因此没认）。超过 45 分钟按 20 分钟一段、前后重叠 2 分钟分别抽，
# 再合起来：重叠处抽重的同一句只留一张，按时间排好。一段失败不连累别的段。
CHUNK_FROM_S = 45 * 60
CHUNK_S = 20 * 60
CHUNK_OVERLAP_S = 2 * 60
_TS_LINE = re.compile(r'^\[(\d{1,3}:\d{2}(?::\d{2})?)\]')


def _ts_seconds(ts):
    parts = [int(x) for x in ts.split(':')]
    return parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else parts[0] * 60 + parts[1]


def _split_transcript(text, longer_than=None):
    """「[时间] 正文」一行一句的转写 → [(起秒, 止秒, 这一段的文字)]；不到 longer_than 秒（缺省 45 分钟）、或看不出时间的 → 一段。"""
    lines = text.splitlines()
    timed = []
    for ln in lines:
        m = _TS_LINE.match(ln)
        if m:
            timed.append((_ts_seconds(m.group(1)), ln))
        elif timed:
            timed[-1] = (timed[-1][0], timed[-1][1] + '\n' + ln)
    if not timed or timed[-1][0] < (CHUNK_FROM_S if longer_than is None else longer_than):
        return [(0, timed[-1][0] if timed else 0, text)]
    end = timed[-1][0]
    out, start = [], 0
    while start <= end:
        part = [ln for s, ln in timed if start - (CHUNK_OVERLAP_S if start else 0) <= s < start + CHUNK_S]
        if part:
            out.append((start, min(start + CHUNK_S, end), '\n'.join(part)))
        start += CHUNK_S
    return out


def _merge_metrics(ms):
    """几段的修辞计数合起来：数字相加，列表接上，其余取第一段的。"""
    out = {}
    for m in ms:
        for k, v in (m or {}).items():
            if isinstance(v, dict):
                cur = out.setdefault(k, {})
                for kk, vv in v.items():
                    if isinstance(vv, (int, float)) and not isinstance(vv, bool):
                        cur[kk] = (cur.get(kk) or 0) + vv
                    elif isinstance(vv, list):
                        cur[kk] = (cur.get(kk) or []) + vv
                    else:
                        cur.setdefault(kk, vv)
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                out[k] = (out.get(k) or 0) + v
            else:
                out.setdefault(k, v)
    return out


def _extract_cards_chunked(title, chunks, author, provider, model):
    """分段抽、再合起来。全失败 → None；部分失败 → 留下抽出来的，并记 extract_partial。"""
    def one(ch):
        start, stop, text = ch
        note = (f'（这是这期的第 {chunks.index(ch) + 1}/{len(chunks)} 段，'
                f'约 {start // 3600:02d}:{start // 60 % 60:02d}–{stop // 3600:02d}:{stop // 60 % 60:02d}；只抽这一段里的）\n')
        return _extract_cards(title, note + text, author, provider, model)
    got = fanout(chunks, one, concurrency=3)
    ok = [g for g in got if isinstance(g, dict)]
    if not ok:
        return None
    seen, cards = set(), []
    for g in ok:
        for c in g.get('cards') or []:
            if not isinstance(c, dict):
                continue
            key = re.sub(r'\W+', '', str(c.get('quote') or c.get('obs') or ''))[:40]
            if key and key in seen:
                continue                     # 重叠的那两分钟里两段都抽到的同一句
            seen.add(key)
            cards.append(c)
    cards.sort(key=lambda c: _ts_seconds(c['timestamp']) if _TS_LINE.match(f"[{c.get('timestamp') or ''}]") else 10 ** 9)
    asr = []
    for g in ok:
        asr += [a for a in g.get('asr_suspects') or [] if a not in asr]
    data = {'cards': cards, 'metrics': _merge_metrics([g.get('metrics') for g in ok]), 'asr_suspects': asr}
    if len(ok) < len(chunks):
        data['extract_partial'] = f'{len(chunks) - len(ok)}/{len(chunks)} 段没抽出来'
    return data


# 模型偶尔把 layer 写成英文（DeepSeek 关思考时约 3%）：代码只认三个中文取值，整理回来
_LAYER_ALIASES = {
    'his claim': '他的主张', 'his claims': '他的主张', 'her claim': '他的主张', 'their claim': '他的主张',
    'claim': '他的主张', 'speaker claim': '他的主张',
    'transcript evidence': '转写自证', 'self-evident': '转写自证', 'transcript': '转写自证', 'rhetoric': '转写自证',
    'external verification': '外部核实', 'external check': '外部核实', 'verified': '外部核实',
}


def _cards_lang_rule(transcript_text):
    """提示词里「语言跟随转写」那条，模型不思考时会被中文提示词带偏（2026-10-04 对比：Gemini 关思考、DeepSeek
    都把英文节目的 obs 写成了中文）。判断好语言，写在转写后面——模型最看重最后读到的。layer 的取值是代码认的，原样保留。"""
    import textlang
    lang = textlang.detect(transcript_text)
    if lang == 'en':
        return ('\n\nWrite obs and topic in English — the transcript is in English. Keep quote verbatim, '
                'and keep layer values exactly as listed (转写自证 / 他的主张 / 外部核实).')
    if lang == 'zh':
        if textlang.is_traditional(transcript_text):
            return '\n\nobs、topic 用中文写（转写是中文）。quote 照抄原话，layer 只用列出的三个值。'
        # 写明简体：obs / topic 写成繁体的话，后面的画像、镜头会跟着繁体（#11）
        return '\n\nobs、topic 用简体中文写（转写是简体中文）。quote 照抄原话，layer 只用列出的三个值。'
    return ''


def _extract_cards(title, transcript_text, author, provider, model):
    """逐期抽取证据卡。返回 {cards, metrics, asr_suspects} 或 None。

    走 harness.agent：一次网络抖动 / 一次 JSON 没闭合就让整期归零太亏
    （一期抽卡是这条流水线上最贵的调用之一），所以重试 + 校验必需键。
    """
    prompt = CARDS_PROMPT.format(
        author=author, title=title, transcript=transcript_text,
        today=datetime.now().strftime('%Y-%m-%d'),
    ) + _cards_lang_rule(transcript_text)
    data = agent(lambda p: _llm(p, provider, model, purpose='cards'),
                 prompt, schema=['cards'], retries=2, retry_on_error=False)
    if not isinstance(data, dict):
        return None
    data.setdefault('cards', [])
    for c in data['cards'] if isinstance(data['cards'], list) else []:
        if isinstance(c, dict):
            c['layer'] = _LAYER_ALIASES.get(str(c.get('layer') or '').strip().lower(), c.get('layer'))
            c['timestamp'] = str(c.get('timestamp') or '').strip().strip('[]').strip()
    data.setdefault('metrics', {})
    data.setdefault('asr_suspects', [])
    return data


def _cards_markdown(title, data):
    """把证据卡渲染成可读的逐期文档（可回溯，无评判）。"""
    lines = [f'# {title}', '', '## 证据卡']
    for c in data.get('cards', []):
        ts = f" [{c['timestamp']}]" if c.get('timestamp') else ''
        q = c.get('quote', '')
        lines.append(f"- 〔{c.get('layer', '?')}〕{c.get('obs', '')}"
                     + (f"  ——「{q}」{ts}" if q else ''))
    m = data.get('metrics', {}) or {}
    lines += ['', '## 修辞指标']
    h, hd, td = m.get('hype', {}), m.get('hedge', {}), m.get('tradeoff', {})
    lines.append(f"- Hype（最高级/军备竞赛词）：{h.get('count', 0)} 次")
    lines.append(f"- Hedge（待验证/存疑类）：{hd.get('count', 0)} 次")
    lines.append(f"- 提代价/权衡：介绍 {td.get('tech_count', 0)} 个技术中 {td.get('with_tradeoff', 0)} 个提了")
    asr = data.get('asr_suspects', []) or []
    if asr:
        lines += ['', '## 转写质量（疑似识别错误，非风格）', '- ' + '、'.join(asr)]
    return '\n'.join(lines)


def _external_claims(data):
    return [c.get('obs') or c.get('quote') for c in data.get('cards', [])
            if c.get('layer') == '他的主张' and (c.get('obs') or c.get('quote'))]


def unusable_episode(title, reason):
    """一期「转写不可用」的占位结果：卡片为空，但**留痕**。

    关键是不能返回 None——返回 None 这期就从 episodes 里凭空消失，合成层的
    "废稿过半就拒绝出报告" 护栏连分母都少一个，于是 1 好 3 废也能出画像。
    """
    return {'title': title, 'cards': [], 'metrics': {}, 'asr_suspects': [],
            'markdown': f'# {title}\n\n（转写不可用，未抽取证据卡：{reason}）',
            'extract_failed': True, 'unusable': reason}


def analyze_episode(title, transcript_text, author='该博主', verify=False, preset=None,
                    segments=None, duration=None):
    """逐期 → {title, cards, metrics, asr_suspects, markdown}。verify 时附核实脚注。

    给了 segments 就先做一次转写可用性判断：纯音乐/噪音标记、静音幻听这类废稿
    直接判不可用，**不花钱去抽卡**——模型对着幻听文本照样能编出几十张"证据卡"。
    """
    if segments is not None:
        try:
            from sanitize import transcript_quality
            ok, reason, _stats = transcript_quality(segments, duration)
        except Exception:  # noqa: BLE001  判不了就当可用，别挡住正常分析
            ok, reason = True, ''
        if not ok:
            return unusable_episode(title, reason)
    provider, extract_model, _ = resolve_analysis(preset)
    provider, extract_model = _route_episode(provider, extract_model, transcript_text, preset)
    chunks = _split_transcript(transcript_text)
    if len(chunks) > 1:
        data = _extract_cards_chunked(title, chunks, author, provider, extract_model)
    else:
        data = _extract_cards(title, transcript_text, author, provider, extract_model)
        if not isinstance(data, dict) and chunks and chunks[0][1] >= CHUNK_S:
            # 不到 45 分钟但一次也抽不出来（多半是输出被截断）：再按段抽一次
            longer = _split_transcript(transcript_text, longer_than=0)
            if len(longer) > 1:
                data = _extract_cards_chunked(title, longer, author, provider, extract_model)
    failed = not isinstance(data, dict)          # 抽取失败要留痕，别洗成"成功但空卡"
    if failed:
        data = {'cards': [], 'metrics': {}, 'asr_suspects': []}
    # 卡片必须是 dict：模型偶发返回字符串数组会让下游 .get 崩
    data['cards'] = [c for c in (data.get('cards') or []) if isinstance(c, dict)]
    md = _cards_markdown(title, data)

    if verify:
        claims = _external_claims(data)
        if claims:
            try:
                footnote = _call_gemini(
                    VERIFY_PROMPT.format(
                        claims='\n'.join(f'- {c}' for c in claims[:40])),
                    grounded=True, purpose='factcheck',
                )
                md = md + '\n\n' + footnote
            except Exception:  # noqa: BLE001
                pass

    out = {
        'title': title,
        'cards': data.get('cards', []),
        'metrics': data.get('metrics', {}),
        'asr_suspects': data.get('asr_suspects', []),
        'markdown': md,
        'extract_failed': failed,
    }
    if data.get('extract_partial'):
        out['extract_partial'] = data['extract_partial']
    return out


def _digest(episodes, budget):
    """把各期卡片压成合并层的输入（不含全文）。超预算就每期少留几张卡。"""
    keep = 100
    while keep > 3:
        items = []
        for ep in episodes:
            items.append({
                'title': ep.get('title', ''),
                'cards': (ep.get('cards') or [])[:keep],
                'metrics': ep.get('metrics', {}),
                'asr_suspects': ep.get('asr_suspects', []),
            })
        s = json.dumps(items, ensure_ascii=False, indent=1)
        if len(s) <= budget:
            return s
        keep = keep // 2
    return s  # 尽力而为


def _agg_metrics(episodes):
    """跨期把 hype/hedge/tradeoff 加成**真实总数**（纯 Python，不靠模型估）。"""
    hype = hedge = tech = trade = 0
    for ep in episodes:
        m = ep.get('metrics') or {}
        hype += (m.get('hype') or {}).get('count', 0) or 0
        hedge += (m.get('hedge') or {}).get('count', 0) or 0
        td = m.get('tradeoff') or {}
        tech += td.get('tech_count', 0) or 0
        trade += td.get('with_tradeoff', 0) or 0
    return {'hype': hype, 'hedge': hedge, 'tech': tech, 'tradeoff': trade}


def _metrics_block(agg, n):
    return (f"【跨 {n} 期真实计数 · Python 统计非模型估算】"
            f"Hype {agg['hype']} 次 · Hedge {agg['hedge']} 次 · "
            f"介绍技术 {agg['tech']} 个其中提代价 {agg['tradeoff']} 个。"
            f"（修辞结论以此为准，别自己重估）")


def _batch_brief(batch, author, provider, model):
    """map 叶子：一批期的卡片 → 一份中间简报（失败返回 None）。"""
    try:
        return _llm(BRIEF_PROMPT.format(
            author=author, n=len(batch),
            digest=_digest(batch, _SYNTH_CHAR_LIMIT),
        ), provider, model, purpose='brief')
    except Exception:  # noqa: BLE001
        return None


def _verify_portrait(portrait, digest, author, provider, extract_model, synth_model):
    """证伪层：抽论断 → 逐条 skeptic 反驳（并发、复用画像那步的 digest）→ 撑不住就砍。

    任何一步失败/无可检验论断/全部成立 → 原样返回，绝不把画像搞没。
    """
    obj = agent(lambda p: _llm(p, provider, extract_model, purpose='verify'),
                CLAIMS_PROMPT.format(author=author, portrait=portrait),
                schema=['claims'])
    claims = [c for c in ((obj or {}).get('claims') or []) if isinstance(c, str) and c.strip()]
    if not claims:
        return portrait

    # 成本闸：每条论断都重发整个 digest，25 条 × 60 万字符是 15 倍放大。
    # 给 skeptic 一份截断的证据（够判断即可，不需全量），砍掉绝大部分重复开销。
    verify_cards = digest[:_VERIFY_DIGEST_CHARS]

    def _skeptic(claim):
        return agent(lambda p: _llm(p, provider, extract_model, purpose='verify'),
                     SKEPTIC_PROMPT.format(author=author, claim=claim, cards=verify_cards),
                     schema=['verdict'])

    verdicts = fanout(claims, _skeptic, concurrency=_BRIEF_CONCURRENCY)
    bad = [{'claim': c, 'verdict': v.get('verdict'), 'why': v.get('why', '')}
           for c, v in zip(claims, verdicts)
           if v and v.get('verdict') in ('夸大', '不成立')]
    if not bad:
        return portrait  # 全成立，不动

    # REVISE 是裸调用：失败也绝不能把已经算好（已花钱）的画像丢掉——原样返回
    try:
        revised = _llm(REVISE_PROMPT.format(
            portrait=portrait,
            verdicts=json.dumps(bad, ensure_ascii=False, indent=1),
        ), provider, synth_model, purpose='revise')     # 改画像本身：跟合成同档（Claude 那边用 Opus）
    except Exception:  # noqa: BLE001
        return portrait
    return revised or portrait


# 各家上下文窗口不同：Gemini ~1M 能吃大 digest；阿里云 DeepSeek/Qwen 多为 128k，
# 硬塞 600k 字符必然超窗返 400。按 provider 给预算。
def _digest_budget(provider):
    return _SYNTH_CHAR_LIMIT if provider == 'gemini' else 180_000


def _build_digest(episodes, author, provider, extract_model):
    """把 N 期证据卡压成合成层的输入：少量期直接进卡片；多期走 map-reduce
    分批简报，避免几百期硬塞一个 prompt 被砍。合成和各镜头共用。"""
    budget = _digest_budget(provider)
    if len(episodes) <= _BATCH_SIZE:
        return _digest(episodes, budget)
    cache = _digest_cache_path(episodes, author, provider, extract_model, budget)
    try:
        with open(cache, 'r', encoding='utf-8') as f:
            return f.read()
    except OSError:
        pass
    batches = [episodes[i:i + _BATCH_SIZE]
               for i in range(0, len(episodes), _BATCH_SIZE)]
    briefs = fanout(
        batches,
        lambda b: _batch_brief(b, author, provider, extract_model),
        concurrency=_BRIEF_CONCURRENCY,
    )
    ok = all(briefs)
    briefs = [b for b in briefs if b]
    if briefs:
        out = '\n\n---\n\n'.join(
            f'## 简报 {i + 1}/{len(briefs)}\n{b}' for i, b in enumerate(briefs))[:budget]
        if ok:                       # 有一批失败就不存：下次重压能补上
            try:
                os.makedirs(os.path.dirname(cache), exist_ok=True)
                with open(cache + '.tmp', 'w', encoding='utf-8') as f:
                    f.write(out)
                os.replace(cache + '.tmp', cache)
            except OSError:
                pass
        return out
    return _digest(episodes, budget)  # 全批失败兜底


def _digest_cache_path(episodes, author, provider, model, budget):
    """压好的简报按「作者 + 模型 + 预算 + 每期卡片」存盘：画像和各个镜头共用，卡片没变就不重压。
    10-11 立党 528 期：每点一个镜头都重新分 22 批压一遍，5–10 分钟。"""
    import hashlib
    h = hashlib.sha256(json.dumps(
        [author, provider, model, budget, _BATCH_SIZE, BRIEF_PROMPT,
         [[e.get('title'), e.get('cards'), e.get('metrics')] for e in episodes]],
        ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')).hexdigest()[:32]
    return os.path.join(config.RESULTS_FOLDER, '_digest_cache', h + '.md')   # _ 开头：资料库列表和备份都跳过


def _usable_split(episodes, attempted=None):
    """(真正贡献了证据卡的期, 废掉的期数, 总共尝试的期数)。

    废掉 = 抽卡失败 + 转写不可用 + **在上游就被丢掉、根本没走到这里的期**
    （attempted 由调用方给：链条里是提交分析的期数）。护栏必须按 attempted 算，
    不然"多数期是废稿"会因为废稿悄悄消失而看起来像"少数期失败"。
    """
    good = [e for e in episodes if e.get('cards')]
    attempted = max(int(attempted or 0), len(episodes))
    return good, attempted - len(good), attempted


def synthesize(episodes, author='该博主', critique_level='analytical',
               impression_bias='', preset=None, self_verify=False, lang='auto',
               attempted=None):
    """N 期证据卡 → 一份人物画像。critique_level: descriptive/analytical/sharp。

    self_verify=True：合成后再跑一轮证伪——抽出每条论断、逐条 skeptic 拿证据反驳，
    证据撑不住的删、夸大的改软，末尾留痕。

    impression_bias：仅供校准回归测试用——注入一条语气基线看结论会不会跟着漂。

    attempted：这一轮一共尝试了多少期（含上游丢掉的）。护栏和"基于 N 期"都按它算。
    """
    episodes = [e for e in episodes if e and e.get('cards') is not None]
    if not episodes:
        raise RuntimeError('没有可综合的证据卡')
    # 抽取失败 / 转写不可用的期不能当"成功但沉默"喂进合成，
    # 否则模型会拿全零指标凭空编画像；被上游丢掉的期同样要算进分母。
    good, bad_n, attempted_n = _usable_split(episodes, attempted)
    if not good:
        raise RuntimeError('所有期都没抽到证据卡，无法合成画像')
    if bad_n >= max(1, attempted_n * 0.5):
        # 分开说清楚是哪一类：以前一律落到「先查 API key」，可实际常是内容本身没观点
        failed_n = sum(1 for e in episodes if e.get('extract_failed') and not e.get('unusable'))
        unusable = [e.get('unusable') for e in episodes if e.get('unusable')]
        empty_n = sum(1 for e in episodes
                      if not e.get('cards') and not e.get('extract_failed'))
        dropped_n = attempted_n - len(episodes)
        parts = []
        if failed_n:
            parts.append(f'{failed_n} 期抽卡调用失败（先查 API key / 限流）')
        if unusable:
            parts.append(f'{len(unusable)} 期转写不可用（{"；".join(sorted(set(unusable)))[:80]}）')
        if empty_n:
            parts.append(f'{empty_n} 期抽取正常但没有可用观点（内容太水或不是本人发言）')
        if dropped_n > 0:
            parts.append(f'{dropped_n} 期在下载 / 转写阶段就没成功')
        why = '；'.join(parts)[:240] or '原因不明'
        raise RuntimeError(
            f'只有 {len(good)}/{attempted_n} 期拿到了可用证据卡，画像不可信：{why}')
    level = critique_level if critique_level in _TONE else 'analytical'
    impression = f'（综合印象的语气基线：{impression_bias}）' if impression_bias else ''
    provider, extract_model, synth_model = resolve_analysis(preset)
    # 只拿有卡片的期去算指标和写"基于 N 期"：把零卡的失败期算进分母是虚报覆盖面
    agg = _agg_metrics(good)
    digest = _build_digest(good, author, provider, extract_model)

    portrait = _llm(PORTRAIT_PROMPT.format(
        author=author, n=len(good), rules=_rules(), lang_line=_lang_line(lang, good),
        level=level, tone=_TONE[level], impression=impression,
        digest=_metrics_block(agg, len(good)) + '\n\n' + digest,
    ), provider, synth_model, purpose='synth')

    if self_verify:
        portrait = _verify_portrait(
            portrait, digest, author, provider, extract_model, synth_model)
    return portrait


# ==== 镜头（lenses）：同一批证据卡 + 不同的合成 prompt，边际成本≈0 ====
_LENS_GROUND = """铁律（违反就是编造真人 = 造谣，不是解读）：
- 每条判断/吐槽/结论**必须挂得回某张卡的原话**（给〔证据层〕和「原话」），点不回引文的**一律不许写**。
- 他的主张挂〔他的主张〕，别洗成客观事实；跨语境不一致如实说"不一致"，别升级成诛心。
- 只评他的【内容/主张/修辞/自相矛盾】，不捏造私德、隐私、人身。"""

LENSES = {
    'roast': """你是吐槽大会的毒舌选手。下面是「{author}」{n} 期视频的证据卡。写一段辛辣的 roast，像脱口秀 roast 那样损、刻薄、可以粗俗——**但最狠的弹药永远是"他自己打自己脸"**（跨期自相矛盾、又当又立）。

""" + _LENS_GROUND + """

结构：
## 罪状清单
（每条：一句损的话 —— 挂〔证据层〕「他的原话」，矛盾就并列两句原话）
## 总结陈词
（一段，收个狠的）

证据卡（JSON）：
{digest}""",

    'craft': """你是内容创作教练。下面是「{author}」{n} 期视频的证据卡。拆解**他是怎么做内容/写稿子的**，给想偷师、想模仿他的人一份可操作的说明书。

""" + _LENS_GROUND + """

结构（每条都挂原话举例）：
## 开头怎么钩人
## 常用结构 / 套路
## 修辞与话术手法（用 hype/hedge/tradeoff 分布佐证）
## 节奏与信息密度
## 可复制的招 vs 学不来的
证据卡（JSON）：
{digest}""",

    'fun': """你是选题/追更判断官。下面是「{author}」{n} 期视频的证据卡。回答一个问题：**这个人有意思吗？看点在哪？**

""" + _LENS_GROUND + """

结构：
## 看点在哪（幽默/反转/信息量/人设魅力，挂原话）
## 什么样的人会爱看 / 会划走
## 最出彩 vs 最无聊的部分
## 一句话结论：值不值得追
证据卡（JSON）：
{digest}""",

    'quotes': """下面是「{author}」{n} 期视频的证据卡。挑出他**最有代表性 / 最出圈 / 最能体现其风格**的原话，做一份金句集。

铁律：**只用卡片里的逐字原话**，不许改写、不许编。每条标出处集名（若有）。

结构：
## 金句集
- 按主题归类，每条：「逐字原话」—— 一句话点评它为什么有代表性
证据卡（JSON）：
{digest}""",

    'worldview': """下面是「{author}」{n} 期视频的证据卡。把他对各类事物的立场整理成一张**世界观地图**。

""" + _LENS_GROUND + """

结构：
## 世界观地图
| 议题 | 他的立场 | 证据〔层〕「原话」 |
（每行一个议题；跨期不一致的，在立场里如实写"不一致：A / B"并各挂原话）
## 底层母题
（这些立场背后反复出现的 1~3 个底层假设）
证据卡（JSON）：
{digest}""",
}

LENS_META = {
    'roast': ('🔥 锐评 / 吐槽', '拿证据损他，最狠的是他自己打脸的地方'),
    'craft': ('✍️ 写作 / 内容拆解', '他怎么做内容，给想偷师的人'),
    'fun': ('😂 看点 / 有意思吗', '值不值得追'),
    'quotes': ('💬 金句集', '他最有代表性的原话'),
    'worldview': ('🗺 世界观地图', '他对各类事的立场一张表'),
}


def render_lens(episodes, lens, author='该博主', preset=None, lang='auto'):
    """同一批证据卡 → 指定镜头的报告（Markdown）。复用合成层的证据卡逻辑。"""
    episodes = [e for e in (episodes or []) if e and e.get('cards')]
    if not episodes:
        raise RuntimeError('没有可用的证据卡')
    tpl = LENSES.get(lens)
    if not tpl:
        raise ValueError(f'未知镜头：{lens}')
    provider, extract_model, synth_model = resolve_analysis(preset)
    agg = _agg_metrics(episodes)
    digest = _build_digest(episodes, author, provider, extract_model)
    return _llm(_lang_line(lang, episodes) + '\n\n' + tpl.format(
        author=author, n=len(episodes),
        digest=_metrics_block(agg, len(episodes)) + '\n\n' + digest,
    ), provider, synth_model, purpose='lens')


# ==== 小红书笔记分析（多模态：读图 + 评论 → 逐篇结构化 → 聚合报告）====
import glob as _glob
import csv as _csv

_XHS_IMG_MIME = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                 '.webp': 'image/webp', '.heic': 'image/heic'}


_CLAUDE_IMG_MAX = 3_750_000      # 字节：Claude 单张图上限约 5MB（base64 之后），超了的这张不送


def _claude_vision(prompt, image_paths, purpose):
    import base64
    import claude_cli
    if not claude_cli.text_engine():
        return None
    imgs = []
    for p in (image_paths or [])[:12]:
        try:
            if os.path.getsize(p) > _CLAUDE_IMG_MAX:
                continue
            with open(p, 'rb') as f:
                imgs.append((_XHS_IMG_MIME.get(os.path.splitext(p)[1].lower(), 'image/png'),
                             base64.b64encode(f.read()).decode()))
        except OSError:
            continue
    if image_paths and not imgs:
        return None                       # 图一张都送不了：交给 Gemini
    try:
        return claude_cli.vision(prompt, imgs, purpose=purpose) or None
    except Exception as e:  # noqa: BLE001
        print(f'[分析] Claude Code 看图失败（{str(e)[:120]}），这次走 Gemini')
        return None


def _call_gemini_mm(prompt, image_paths, model=None, purpose='xhs'):
    """多模态 Gemini：文字 + 图片一起送。带模型降级链、重试。返回文本。purpose 是记账用的用途名。
    TEXT_ENGINE=claude 时先给本机 Claude Haiku 看（10-13 用户：「图片也换吧」），失败才走 Gemini。"""
    out = _claude_vision(prompt, image_paths, purpose)
    if out:
        return out
    api_key = config.gemini_key()
    if not api_key:
        raise RuntimeError('GEMINI_API_KEY 未设置')
    from google.genai import types
    client = make_gemini_client(api_key)
    parts = [prompt]
    for p in (image_paths or [])[:12]:          # 每篇最多喂 12 张，控 token
        try:
            ext = os.path.splitext(p)[1].lower()
            with open(p, 'rb') as f:
                parts.append(types.Part.from_bytes(
                    data=f.read(), mime_type=_XHS_IMG_MIME.get(ext, 'image/png')))
        except Exception:  # noqa: BLE001
            pass
    ladder = []
    for m in [model or GEMINI_EXTRACT_MODEL, *GEMINI_FALLBACK_MODELS]:
        if m and m not in ladder:
            ladder.append(m)
    last_err = None
    for m in ladder:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                resp = client.models.generate_content(model=m, contents=parts)
                usage.record_gemini(resp, m, purpose)
                text = (resp.text or '').strip()
                if text:
                    return text
                last_err = last_err or RuntimeError('空响应（可能被内容过滤或读图失败）')
            except Exception as e:  # noqa: BLE001
                last_err = e
            if attempt < _MAX_ATTEMPTS:      # 空响应也退避重试，别零间隔连打
                time.sleep(2 * attempt)
    raise RuntimeError(f'Gemini 多模态调用失败：{last_err}')


XHS_EXTRACT_PROMPT = """这是一篇小红书笔记：图片 + 一级评论 + 元信息。**图片里往往是正文/截图/信息主体，务必仔细读图**。

只输出 JSON：
{{
  "summary": "这篇讲了什么，一两句",
  "topic": "它属于什么话题/子类",
  "key_points": ["正文（含图片内容）里的关键信息点，逐条"],
  "author_stance": "发帖人的立场/态度（读不出留空）",
  "notable_comments": ["评论区最有信息量/代表性的几条原话"],
  "entities": ["提到的具体实体：学校/公司/人名/产品/地名等"],
  "sentiment": "评论区整体情绪：正面/负面/混合/中性",
  "relevant": true
}}
铁律：只写图片/评论里**真有**的，读不出来就留空/空数组，别编。跟随内容语言。

元信息：{meta}

评论（前 {ncmt} 条）：
{comments}"""


def analyze_xhs_note(note_dir):
    """一篇笔记 → 多模态结构化抽取（读图+评论）。失败返回 None。"""
    meta = {}
    try:
        with open(os.path.join(note_dir, 'meta.json'), encoding='utf-8') as f:
            meta = json.load(f)
    except Exception:  # noqa: BLE001
        pass
    comments = []
    cpath = os.path.join(note_dir, 'comments.csv')
    if os.path.isfile(cpath):
        try:
            with open(cpath, encoding='utf-8-sig') as f:   # -sig 去掉表头 BOM
                for row in _csv.DictReader(f):
                    # 列名是 comment_text（老数据可能是 text）
                    t = (row.get('comment_text') or row.get('text') or '').strip()
                    if not t:
                        continue
                    lk = (row.get('like_count') or '').strip()
                    comments.append((int(lk) if lk.isdigit() else 0, t))
            comments.sort(key=lambda x: -x[0])             # 高赞评论排前，更有代表性
            comments = [f'(赞{lk}) {t}' if lk else t for lk, t in comments]
        except Exception:  # noqa: BLE001
            pass
    imgs = sorted(sum((_glob.glob(os.path.join(note_dir, f'*{e}'))
                       for e in _XHS_IMG_MIME), []))
    prompt = XHS_EXTRACT_PROMPT.format(
        meta=json.dumps(meta, ensure_ascii=False),
        ncmt=min(60, len(comments)),
        comments='\n'.join('- ' + c for c in comments[:60])[:8000])
    try:
        data = _parse_json_obj(_call_gemini_mm(prompt, imgs))
    except Exception:  # noqa: BLE001
        data = None
    if not isinstance(data, dict):
        return None
    data['_note_id'] = os.path.basename(note_dir.rstrip('/'))
    data['_title'] = meta.get('title', '')
    data['_n_images'] = len(imgs)
    data['_n_comments'] = len(comments)
    return data


XHS_REPORT_PROMPT = """你收到从小红书采集的 {n} 篇笔记的结构化抽取（每篇：话题/要点/立场/代表评论/实体/情绪）。这些笔记来自关键词搜索、围绕某个话题。写一份调研报告（Markdown）。
{lang_line}

要求：
- 先判断这批在聊什么主话题（可能不止一个，按簇分）。
- 按**反复出现的主题/模式**组织，别逐篇复述。
- 每个结论尽量挂**具体例子**（哪篇的要点 / 哪条评论原话），别空泛。
- 有可数的就给数字（多少篇提到 X、情绪分布）。
- 只写抽取里**真有**的，不编、不脑补。

结构（按内容灵活取舍）：
# {title}
## 概览（这批在聊什么、样本规模）
## 主要主题 / 模式
## 值得注意的案例 / 金句
## 情绪与分歧
## 小结

抽取结果（JSON）：
{digest}"""


def xhs_report(note_dirs, title='小红书调研报告', on_progress=None, lang='auto'):
    """一批笔记目录 → (报告 Markdown, 逐篇抽取列表)。逐篇多模态抽取（并发）→ 聚合。"""
    done = [0]

    def _one(d):
        r = analyze_xhs_note(d)
        done[0] += 1
        if on_progress:
            on_progress(done[0], len(note_dirs))
        return r

    extractions = [e for e in fanout(note_dirs, _one, concurrency=_BRIEF_CONCURRENCY) if e]
    if not extractions:
        raise RuntimeError('没有可分析的笔记（抽取全失败）')
    digest = json.dumps(extractions, ensure_ascii=False, indent=1)[:_SYNTH_CHAR_LIMIT]
    report = _call_gemini(XHS_REPORT_PROMPT.format(
        n=len(extractions), title=title, digest=digest,
        lang_line=_lang_line(lang, text=digest)), purpose='xhs')
    return report, extractions


# ---- 合集综述：合集不是一个人，写「这批材料讲了什么、各方怎么看」----
COLLECTION_PROMPT = """你会收到合集「{name}」（类型：{kind}）里 {n} 条录音 / 视频抽出的**证据卡**（原话 + 时间点 + 说话人，若有）。写一份综述（Markdown）。

{lang_line}（下面的小标题是示例，请按输出语言翻译。）

{rules}

【硬约束】
- 每条概括都要能点回某张卡的原话；点不回的不许写。
- 区分不同说话人 / 不同期的观点，别把某一个人的话说成「大家都认为」。
- 只转述、归纳，不替任何一方下对错判断。

# {name}：综述（基于 {n} 条）

## 这批材料在讲什么
主要话题，每个一两句，按分量排。

## 各方怎么看
按话题列出不同说话人 / 不同期的立场，有分歧就把分歧摆出来，各挂一两句原话。

## 共识与分歧
哪些点几乎一致，哪些点对立。

## 值得记住的原话
5~10 句最有代表性的原话（原样引用，注明出自哪一期）。

## 还没谈到的
从材料看明显缺席、值得追问的问题（写成问题）。

证据卡（JSON）：
{digest}"""

KIND_LABEL = {'interview': '访谈', 'course': '课程', 'meeting': '会议', 'podcast': '播客', 'mixed': '混合'}


def synthesize_collection(episodes, name, kind='mixed', preset=None, lang='auto'):
    good = [e for e in episodes if e and e.get('cards')]
    if not good:
        raise RuntimeError('没有可综合的证据卡')
    provider, extract_model, synth_model = resolve_analysis(preset)
    digest = _build_digest(good, name, provider, extract_model)
    return _llm(COLLECTION_PROMPT.format(
        name=name, kind=KIND_LABEL.get(kind, kind), n=len(good), rules=_rules(),
        lang_line=_lang_line(lang, good), digest=digest), provider, synth_model, purpose='synth')


# ---- 定期同步：画像增量更新（在原画像上并入新几期，原有结论不动，除非被新证据推翻）----
UPDATE_PORTRAIT_PROMPT = """下面是「{author}」已有的人物画像，以及这次同步新增的 {m} 期的**证据卡**。把新内容并进画像。

{lang_line}

{rules}

【怎么改】
- 保留原画像的结构、小节和已有结论；原文能不动就不动。
- 新期里出现的新主张、新话题，并入对应小节；和原结论矛盾的，写清「此前…，最近一期…」，不要悄悄删掉旧结论。
- 标题里的期数改成 {total}。
- 在「综合印象」之前加（或更新）一节「## 近期变化（{today} 同步，新增 {m} 期）」：新几期里值得注意的新说法、立场变化、新预测，每条挂证据层标签，能点回新卡的原话。
- 新增的结论同样必须挂〔转写自证〕/〔他的主张〕/〔外部核实〕并能点回新卡引文；点不回的不许写。
- 卡片带 speaker 字段的，嘉宾 / 连麦者的话不许当成{author}本人的观点。

输出完整的新画像（Markdown），不要解释你改了什么。

【原画像】
{portrait}

【新增 {m} 期的证据卡（JSON）】
{digest}"""


def update_portrait(old_md, new_episodes, author, total, preset=None, lang='auto'):
    provider, extract_model, synth_model = resolve_analysis(preset)
    good = [e for e in new_episodes if e.get('cards')]
    if not good:
        return old_md
    out = _llm(UPDATE_PORTRAIT_PROMPT.format(
        author=author, m=len(good), total=total, today=datetime.now().strftime('%Y-%m-%d'),
        lang_line=_lang_line(lang, good), rules=_rules(), portrait=old_md[:60000],
        digest=_digest(good, _digest_budget(provider))), provider, synth_model, purpose='synth')
    # 模型偶尔只回一小段：太短就当失败，交给调用方整份重写
    if not out or len(out) < len(old_md) * 0.5:
        raise RuntimeError('update too short')
    return out
