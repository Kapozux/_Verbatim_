"""简体中文的来源，分析产出（画像、镜头、合集综述、证据卡）要明确要求简体（issue #11）。
原来提示词只写「全文用中文」，模型偶尔整篇写成繁体，而转写和界面都是简体。
来源本身是繁体的不加这句（照旧只写「用中文」），英文来源照旧要求英文。
跑生产代码：analyze.render_lens / synthesize / synthesize_collection / update_portrait / xhs_report / _extract_cards、
textlang.is_traditional。
桩（只在模型边界）：analyze._llm、analyze._call_gemini——记下发出去的提示词，不真调模型；小红书逐篇抽取也是桩。
这里查的是「提示词里有没有写明简体」；模型照不照做没法离线验。"""
from _support import Checks, isolate

isolate('simplified')
import analyze  # noqa: E402
import textlang  # noqa: E402

t = Checks()
ZH = "[00:00:01] 我预测明年美联储至少降息三次，英伟达还会继续涨。[00:00:09] 下半年 IPO 窗口会重新打开，这个时间点对国内的公司很关键。" * 30
TW = "[00:00:01] 我預測明年聯準會至少降息三次，輝達還會繼續漲。[00:00:09] 下半年 IPO 窗口會重新打開，這個時間點對國內的公司很關鍵。" * 30
EN = ("[00:00:01] So my prediction for 2024 is that the Fed cuts rates at least three times. "
      "[00:00:09] I think Nvidia keeps running, and the IPO window opens up in the second half. ") * 30

t.check('简体文本不算繁体', textlang.is_traditional(ZH) is False)
t.check('繁体文本认得出', textlang.is_traditional(TW) is True)
t.check('英文、空文本不算繁体', textlang.is_traditional(EN) is False and textlang.is_traditional('') is False)
t.check('简体里夹一两个繁体字（人名、引用）不算繁体',
        textlang.is_traditional('这个问题我们讨论过，他说过「為人民服務」，后来发现还是没解决。') is False)

t.check('短的繁体文本也认得出（愛 / 臺 / 灣 这类字）', textlang.is_traditional('我愛臺灣') is True)

prompts = []
analyze._llm = lambda prompt, *a, **k: prompts.append(prompt) or '# ok\n' + 'x' * 400
analyze._build_digest = lambda episodes, *a, **k: 'digest'


def ep(title, obs, quote):
    return {'title': title, 'cards': [{'obs': obs, 'quote': quote, 'timestamp': '00:00:01', 'layer': '他的主张'}] * 5}


ep_zh = ep('第一期', '预测降息', '我觉得美联储今年至少降息三次，这个时间点对国内的公司很关键，英伟达还会涨')
ep_tw = ep('第一集', '預測降息', '我覺得聯準會今年至少降息三次，這個時間點對國內的公司很關鍵，輝達還會漲')
ep_en = ep('E1', 'predicts cuts', 'the Fed cuts rates at least three times this year')

analyze.render_lens([ep_zh, ep_zh], 'roast', author='某博主')
t.check('简体来源的镜头（auto）：提示词写明简体', '简体中文' in prompts[-1].split('\n')[0], prompts[-1][:120])
analyze.synthesize_collection([ep_zh, ep_zh], '某合集')
t.check('简体来源的合集综述（auto）：提示词写明简体', '用简体中文' in prompts[-1])
n0 = len(prompts)
analyze.synthesize([ep_zh, ep_zh], '某博主')
t.check('简体来源的画像（auto）：提示词写明简体', any('用简体中文' in p for p in prompts[n0:]))
analyze.render_lens([ep_en], 'roast', author='All-In', lang='zh')
t.check('英文来源、笔记本指定中文：写简体', '用简体中文' in prompts[-1].split('\n')[0], prompts[-1][:120])

analyze.render_lens([ep_en, ep_en], 'roast', author='All-In')
t.check('英文来源的镜头（auto）：照旧要求英文，不提简体', analyze._LANG_LINES['en'] in prompts[-1] and '简体' not in prompts[-1],
        prompts[-1][:160])
analyze.render_lens([ep_tw, ep_tw], 'roast', author='某台灣博主')
t.check('繁体来源的镜头（auto）：照旧只要求中文，不强转简体',
        '全文用中文' in prompts[-1].split('\n')[0] and '简体' not in prompts[-1], prompts[-1][:160])
analyze.render_lens([ep_tw, ep_tw], 'roast', author='某台灣博主', lang='zh')
t.check('繁体来源、笔记本指定中文：也不强转简体', '全文用中文' in prompts[-1].split('\n')[0] and '简体' not in prompts[-1],
        prompts[-1][:160])

OLD = '# 某博主\n' + '旧画像。' * 200
analyze.update_portrait(OLD, [ep_zh, ep_zh], '某博主', 12)
t.check('简体来源更新画像（auto）：提示词写明简体', '用简体中文' in prompts[-1], prompts[-1][:160])
analyze.update_portrait(OLD, [ep_tw, ep_tw], '某台灣博主', 12)
t.check('繁体来源更新画像（auto）：照旧只要求中文', '全文用中文' in prompts[-1] and '简体' not in prompts[-1], prompts[-1][:160])

# 小红书报告没有证据卡：指定中文时按逐篇抽取的内容看是不是繁体
analyze._call_gemini = lambda prompt, *a, **k: prompts.append(prompt) or '# 报告'
analyze.fanout = lambda items, fn, **k: [fn(i) for i in items]
analyze.analyze_xhs_note = lambda d: {'title': '這個時間點對國內的公司很關鍵', 'points': ['聯準會會繼續降息，問題還沒解決']}
analyze.xhs_report(['a', 'b'], lang='zh')
t.check('繁体笔记、指定中文的小红书报告：不强转简体', '全文用中文' in prompts[-1] and '简体' not in prompts[-1])
analyze.analyze_xhs_note = lambda d: {'title': '这个时间点对国内的公司很关键', 'points': ['美联储会继续降息，问题还没解决']}
analyze.xhs_report(['a', 'b'], lang='zh')
t.check('简体笔记、指定中文的小红书报告：写明简体', '用简体中文' in prompts[-1])

analyze._extract_cards('第一期', ZH, '某博主', 'gemini', 'gemini-2.5-flash')
t.check('简体节目抽证据卡：obs / topic 写明简体', 'obs、topic 用简体中文写' in prompts[-1][-120:], prompts[-1][-120:])
analyze._extract_cards('第一集', TW, '某台灣博主', 'gemini', 'gemini-2.5-flash')
t.check('繁体节目抽证据卡：照旧只要求中文', 'obs、topic 用中文写' in prompts[-1][-120:] and '简体' not in prompts[-1][-120:],
        prompts[-1][-120:])
analyze._extract_cards('E160', EN, 'All-In', 'gemini', 'gemini-2.5-flash')
t.check('英文节目抽证据卡：照旧要求英文', 'Write obs and topic in English' in prompts[-1][-250:] and '简体' not in prompts[-1][-250:])
t.finish()
