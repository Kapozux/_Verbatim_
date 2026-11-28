"""播客语音合成（Gemini TTS）在免费期内记 $0，过了价格表里的截止日自动按原价记（GitHub #18）。

跑生产代码：usage.record（真落账到临时目录的 usage.db）、usage.estimate_cost、usage.prices（真读 prices.json）。
「今天」是注入的（换掉 usage._today），不看系统日期。不联网。
"""
import json
import sqlite3
from datetime import date

from _support import Checks, isolate

TMP = isolate('tts_free')
import podcast  # noqa: E402
import usage  # noqa: E402

t = Checks()
TTS, LITE = podcast.TTS_MODEL, 'gemini-3.8-flash-lite-tts'
LIST = round((100 * 1.00 + 15000 * 18.0) / 1e6, 6)        # 内置原价：10 分钟音频约 $0.27


def on(day):
    usage._today = lambda: day


def book(model, purpose='podcast-tts'):
    """照 podcast.tts 的样子记一笔，回 (cost_usd, cost_source)。"""
    with sqlite3.connect(usage.DB_PATH) as db:
        last = db.execute('select coalesce(max(id), 0) from calls').fetchone()[0]
    usage.record('gemini', model, purpose, input_tokens=100, output_tokens=15000)
    with sqlite3.connect(usage.DB_PATH) as db:
        rows = db.execute('select cost_usd, cost_source from calls where id > ?', (last,)).fetchall()
    # record 落账失败是吞掉的：没有正好一条新行就算没记上，不拿上一笔来冒充
    return rows[0] if len(rows) == 1 else None


def set_prices(obj):
    with open(usage.PRICES_PATH, 'w', encoding='utf-8') as f:
        json.dump(obj, f)
    usage._prices_cache.update(stamp=float('-inf'), data=None)


# ---- 1 内置价格表：截止日（含）之前记 0，之后记原价 ----
on(date(2026, 11, 28))
t.check('免费期内：TTS 记 $0，算有价（不进「未计价」）', book(TTS) == (0.0, 'table'), book(TTS))
t.check('免费期内：lite TTS 也记 $0', book(LITE) == (0.0, 'table'))
on(date(2026, 12, 31))
t.check('截止日当天还是 $0', book(TTS)[0] == 0.0)
on(date(2027, 1, 1))
t.check('过了截止日：自动按原价记', book(TTS) == (LIST, 'table'), book(TTS))
t.check('过了截止日：lite TTS 按它的原价', book(LITE)[0] == round((100 * 1.00 + 15000 * 12.0) / 1e6, 6))

# ---- 2 只影响带截止日的模型 ----
on(date(2026, 11, 28))
t.check('免费期内别的模型照常计价', book('gemini-2.5-flash', 'summary')[0] == round((100 * 0.30 + 15000 * 2.50) / 1e6, 6))
t.check('estimate_cost 可以直接传「今天」',
        usage.estimate_cost(TTS, 100, 15000, today=date(2026, 6, 1)) == 0.0
        and usage.estimate_cost(TTS, 100, 15000, today=date(2027, 6, 1)) == LIST)

# ---- 3 用户的 prices.json 照旧整条覆盖 ----
set_prices({TTS: {'input': 2.00, 'output': 20.0}})
t.check('覆盖里没写截止日：免费期内也按用户的价记', book(TTS)[0] == round((100 * 2.00 + 15000 * 20.0) / 1e6, 6), book(TTS))
t.check('没被覆盖的 lite TTS 仍是 $0', book(LITE)[0] == 0.0)
set_prices({TTS: {'input': 2.00, 'output': 20.0, 'free_until': '2027-03-31'}})
on(date(2027, 2, 1))
t.check('覆盖里自己写截止日：到那天之前记 $0', book(TTS)[0] == 0.0)
on(date(2027, 4, 1))
t.check('覆盖里的截止日过了：按用户的价', book(TTS)[0] == round((100 * 2.00 + 15000 * 20.0) / 1e6, 6))
set_prices({TTS: {'input': 1.00, 'output': 18.0, 'free_until': 'end of 2026'}})
on(date(2026, 11, 28))
t.check('截止日写错了：不当免费，按原价记', book(TTS)[0] == LIST, book(TTS))
set_prices({TTS: {'input': 1.00, 'output': 18.0, 'free_until': '20261231'}})
t.check('截止日不是 YYYY-MM-DD（20261231）：不当免费', book(TTS)[0] == LIST, book(TTS))

t.finish()
