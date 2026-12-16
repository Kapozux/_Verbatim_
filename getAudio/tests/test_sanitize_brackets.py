"""清洗层只剥「像时间残片」的方括号（[0m3s30m433ms]、[00:1a]），正文里的方括号数字（arr[0]、参考文献[3]、
[2026]、[0.5]）原样留着；只因为剥了残片而改了文字时，也留一份 transcript_raw.json。
纯函数 + 一次落盘，不调模型、不连网。"""
import json
import os

from _support import Checks, isolate

TMP = isolate('sanitizebrackets')
import app as A  # noqa: E402
import config  # noqa: E402
import sanitize  # noqa: E402

t = Checks()


def clean_one(text):
    out, report = sanitize.clean_transcript([{'timestamp': '00:00:05', 'text': text}])
    return (out[0]['text'] if out else ''), report


# ---- 正文里的方括号数字不是时间残片，一个字都不该少
for text in ('所以 arr[0] 就是第一个元素，arr[1] 是第二个',
             'dp[2] = dp[1] + dp[0]，参考文献[3]里有证明',
             'In [2026] the matrix row is [1 2 3] and the step is [0.5]',
             '切片 arr[1:2] 和 s[0:10]，二维的 m[0][1:3] 也一样'):
    got, report = clean_one(text)
    t.check(f'方括号数字原样保留：{text[:16]}', got == text and not report['ts_fragments'], f'{got!r} {report}')

# ---- 时间残片照旧剥掉：数字带时间单位的，和「数字:…」带冒号的
for text, want in (('前面[0m3s30m433ms]后面', '前面后面'),
                   ('前面[12s]后面', '前面后面'),
                   ('前面[ 1h2m3s ]后面', '前面后面'),
                   ('前面[00:12]后面', '前面后面'),
                   ('前面[00:1a]后面', '前面后面'),
                   ('前面[00:12:34]后面', '前面后面'),
                   ('and then [00:12] we moved on', 'and then  we moved on')):
    got, report = clean_one(text)
    t.check(f'时间残片剥掉：{text}', got == want and report['ts_fragments'] == 1, f'{got!r} {report}')

got, report = clean_one('arr[0] 在[0m3s30m433ms]这里，见[3]')
t.check('同一段里残片剥掉、数字留下', got == 'arr[0] 在这里，见[3]' and report['ts_fragments'] == 1, f'{got!r} {report}')

# ---- _maybe_sanitize：只剥了残片也算动过；什么都没动仍然报 None
plain = [{'timestamp': '00:00:05', 'text': 'dp[2] = dp[1] + dp[0]，参考文献[3]里有证明'}]
out, rep = A._maybe_sanitize(plain, None, duration=60)
t.check('没东西可清：不算动过、文字不变', rep is None and out == plain, f'{rep} {out}')

leaked = [{'timestamp': '00:00:05', 'text': '这一句[0m3s30m433ms]混进了残片'},
          {'timestamp': '00:00:12', 'text': 'arr[0] 是第一个元素'}]
out, rep = A._maybe_sanitize(leaked, None, duration=60)
t.check('只剥了残片：算动过', bool(rep) and rep.get('ts_fragments') == 1
        and [s['text'] for s in out] == ['这一句混进了残片', 'arr[0] 是第一个元素'], f'{rep} {out}')

# ---- 落盘：只剥了残片的稿也留 transcript_raw.json，原文能找回来
AUDIO = os.path.join(TMP, 'x.m4a')
with open(AUDIO, 'wb') as f:
    f.write(b'\0')
A._save_results('leak0001', '课.m4a', 'gemini', AUDIO, leaked, None)
raw_path = os.path.join(config.RESULTS_FOLDER, 'leak0001', 'transcript_raw.json')
raw = json.load(open(raw_path, encoding='utf-8')) if os.path.isfile(raw_path) else None
saved = json.load(open(os.path.join(config.RESULTS_FOLDER, 'leak0001', 'transcript.json'), encoding='utf-8'))
t.check('只剥了残片：留下原始稿', raw == leaked and saved[0]['text'] == '这一句混进了残片', f'raw={raw} saved={saved}')
meta = json.load(open(os.path.join(config.RESULTS_FOLDER, 'leak0001', 'meta.json'), encoding='utf-8'))
t.check('只剥了残片：meta.json 里记了剥过几段', (meta.get('sanitized') or {}).get('ts_fragments') == 1, f"{meta.get('sanitized')}")

A._save_results('plain001', '课.m4a', 'gemini', AUDIO, plain, None)
t.check('没动过的稿不多写一份原始稿',
        not os.path.isfile(os.path.join(config.RESULTS_FOLDER, 'plain001', 'transcript_raw.json')))
t.finish()
