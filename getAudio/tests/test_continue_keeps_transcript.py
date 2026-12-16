"""单期重转写之后点「继续」(Continue)：这一期要留在博主现在指着的那份转写上，不能指回旧稿、不能对着旧稿再抽一遍证据卡。

同一个 video_id 有两份结果（重转写不删旧的那份）时：
  · _run_chain 先接回上一轮这期已有的 task_id（转写还在、require_speakers 开着时带说话人标签）；
  · 没有可用的才查 _video_id_index，索引里同一个 video_id 取 meta.date 最新的那份，不看 os.listdir 的顺序。
两种目录顺序（旧稿排前面 / 排后面）都测：把 os.listdir 对结果目录的返回顺序钉死，不靠文件系统碰运气。
不调模型：analyze_episode / synthesize / review_transcript 都打桩，只记被叫了几次。"""
import json
import os
import time
import uuid

from _support import Checks, isolate, write_json

TMP = isolate('continue_keeps')
import app as A  # noqa: E402
import analyze  # noqa: E402
import downloader  # noqa: E402

t = Checks()
R = A.config.RESULTS_FOLDER

_real_listdir = os.listdir
_first = {'tid': None}            # 结果目录列举时排在最前面的那个 task_id


def _listdir(path='.'):
    names = _real_listdir(path)
    if _first['tid'] and os.path.abspath(str(path)) == os.path.abspath(R):
        names = sorted(names, key=lambda n: (n != _first['tid'], n))
    return names


os.listdir = _listdir

calls = {'analyze': [], 'synth': 0, 'probe': 0}


def fake_analyze(title, text, author, **kw):
    calls['analyze'].append(text[:24])
    return {'title': title, 'markdown': '# x', 'cards': [{'quote': 'q', 'obs': 'o', 'timestamp': '00:01:00'}]}


def fake_synth(episodes, author, **kw):
    calls['synth'] += 1
    return '# portrait'


def boom(*a, **k):
    raise AssertionError('network function called')


analyze.analyze_episode, analyze.synthesize = fake_analyze, fake_synth
analyze.review_transcript = lambda segs, **k: set()
downloader.probe = downloader.download_one = downloader.channel_followers = boom
A._annotate_speakers = lambda *a, **k: None
A._auto_tag = lambda *a, **k: None

_n = [0]


def new_vid():
    _n[0] += 1
    return f'vid{_n[0]:08d}'          # 11 位，像 YouTube 的 video_id


def url_of(vid):
    return f'https://www.youtube.com/watch?v={vid}'


def transcript(vid, engine, date, word, speakers=False):
    """results/<tid>/ 下的一份转写。date=None 不写 meta.date。返回 tid。"""
    tid = str(uuid.uuid4())
    pre = '说话人1：' if speakers else ''
    segs = [{'timestamp': f'00:{i:02d}:00',
             'text': f'{pre}{word} 第 {i} 段，这里是一段正常长度的讲话内容，讲的是今年三季度的经营情况和接下来的安排。'}
            for i in range(30)]
    write_json(os.path.join(R, tid, 'transcript.json'), segs)
    meta = {'id': tid, 'filename': f'Episode [{vid}].m4a', 'engine': engine, 'video_id': vid,
            'source_url': url_of(vid), 'duration_seconds': 1800, 'segment_count': 30}
    if date is not None:
        meta['date'] = date
    write_json(os.path.join(R, tid, 'meta.json'), meta)
    return tid


def chain(vid, task_id, source=None, cards=True, **extra):
    """一条跑完的博主链，这一期指着 task_id，证据卡也抽过了。返回 state。"""
    cid = uuid.uuid4().hex
    os.makedirs(A._chain_dir(cid))
    v = {'index': 0, 'title': 'Episode', 'video_id': vid, 'video_url': url_of(vid), 'status': 'done',
         'task_id': task_id}
    if source:
        v['source'] = source
    state = {'id': cid, 'url': 'https://www.youtube.com/@someone', 'author': 'Someone', 'engine': 'gemini35',
             'analyze': True, 'stage': 'done', 'max_videos': 1, 'probed_max': 1, 'last_probe_at': time.time(),
             'final_doc': '总分析.md', 'created_at': '2026-09-01 00:00:00', 'videos': [v]}
    state.update(extra)
    A._save_chain(state)
    if cards:
        write_json(os.path.join(A._chain_dir(cid), 'cards_000.json'),
                   {'task_id': task_id, 'title': 'Episode',
                    'cards': [{'quote': '第 1 段', 'obs': 'x', 'timestamp': '00:01:00'}]})
    return state


def press_continue(state):
    """「继续」按钮：api_chain_retry → run_chain(state)。返回 (跑完后这一期, 这次抽卡被叫了几次)。"""
    calls['analyze'].clear()
    A.run_chain(json.loads(json.dumps(state)))
    after = A._read_chain(state['id'])
    return after['videos'][0], len(calls['analyze']), after


OLD_DATE, NEW_DATE = '2026-09-01 10:00:00', '2026-12-01 10:00:00'

# ---- 1. 索引：同一个 video_id 两份结果，取 meta.date 最新的，两种目录顺序都一样 ----
vid = new_vid()
old = transcript(vid, 'whisper', OLD_DATE, 'OLD')
new = transcript(vid, 'gemini35', NEW_DATE, 'NEW')
for label, first in (('旧稿排前面', old), ('旧稿排后面', new)):
    _first['tid'] = first
    got = A._video_id_index().get(vid)
    t.check(f'索引取最新的那份（{label}）', got == new, f'got {"OLD" if got == old else got}')

# 日期缺失 / 格式坏：有正常日期的那份赢；都没有时两种顺序给出同一份
vid = new_vid()
dated = transcript(vid, 'gemini35', OLD_DATE, 'DATED')
for bad_label, bad_date in (('缺日期', None), ('日期格式坏', 'not a date'), ('日期不是字符串', 20261201),
                           ('像日期但不存在', '2026-99-99 99:99:99'), ('日期后面拖着别的字', '2027-01-01 00:00:00junk')):
    vid = new_vid()
    dated = transcript(vid, 'gemini35', OLD_DATE, 'DATED')
    bad = transcript(vid, 'gemini35', bad_date, 'BAD')
    got = []
    for first in (dated, bad):
        _first['tid'] = first
        got.append(A._video_id_index().get(vid))
    t.check(f'{bad_label}的那份排在有日期的后面（两种顺序）', got == [dated, dated], str(got))
vid = new_vid()
x, y = transcript(vid, 'gemini35', None, 'X'), transcript(vid, 'gemini35', None, 'Y')
got = []
for first in (x, y):
    _first['tid'] = first
    got.append(A._video_id_index().get(vid))
t.check('两份都没日期：两种顺序选中同一份', got[0] == got[1] and got[0] in (x, y), str(got))

# require_speakers：最新的那份没有说话人标签时，取带标签里最新的
vid = new_vid()
spk = transcript(vid, 'whisper', OLD_DATE, 'SPK', speakers=True)
plain = transcript(vid, 'whisper', NEW_DATE, 'PLAIN')
for label, first in (('带标签的排前面', spk), ('带标签的排后面', plain)):
    _first['tid'] = first
    t.check(f'require_speakers 只认带说话人标签的（{label}）',
            A._video_id_index(require_speakers=True).get(vid) == spk and A._video_id_index().get(vid) == plain)

# ---- 2. Continue：博主指着重转写出来的新稿，留在新稿上，来源标记不变，不重新抽卡 ----
for label, pick_first in (('旧稿排前面', 'old'), ('旧稿排后面', 'new')):
    vid = new_vid()
    old = transcript(vid, 'whisper', OLD_DATE, 'OLD')
    new = transcript(vid, 'gemini35', NEW_DATE, 'NEW')
    _first['tid'] = old if pick_first == 'old' else new
    st = chain(vid, new, source='retranscribe:gemini35')
    v, n_analyze, after = press_continue(st)
    t.check(f'Continue 留在博主指着的新稿上（{label}）', v.get('task_id') == new and v.get('status') == 'done',
            f'points to {"OLD" if v.get("task_id") == old else v.get("task_id")}, status {v.get("status")}')
    t.check(f'来源标记照上一轮保留（{label}）', v.get('source') == 'retranscribe:gemini35', str(v.get('source')))
    t.check(f'不重新抽证据卡（{label}）', n_analyze == 0, f'analyze_episode called {n_analyze}x')
    t.check(f'已下载数把这一期算进去（{label}）', after.get('download_done') == 1, str(after.get('download_done')))

# ---- 3. Continue：博主指着的那份日期更早（别处又转了一份更新的），也不换——先认博主现在指的 ----
for label, pick_first in (('博主那份排前面', 'mine'), ('博主那份排后面', 'other')):
    vid = new_vid()
    mine = transcript(vid, 'gemini35', OLD_DATE, 'MINE')
    other = transcript(vid, 'gemini35', NEW_DATE, 'OTHER')
    _first['tid'] = mine if pick_first == 'mine' else other
    st = chain(vid, mine)                      # 上一轮没有来源标记（自己下载转写的）
    v, n_analyze, _ = press_continue(st)
    t.check(f'别处有更新的结果也不换（{label}）', v.get('task_id') == mine and n_analyze == 0,
            f'points to {"OTHER" if v.get("task_id") == other else v.get("task_id")}, analyze {n_analyze}x')
    t.check(f'上一轮没有来源标记，这一轮也不凭空标成 reused（{label}）', 'source' not in v, str(v.get('source')))

# ---- 4. 博主指着的转写没了：才查索引，拿剩下里最新的 ----
vid = new_vid()
gone = str(uuid.uuid4())                       # chain.json 记着它，但结果目录已经删了
older = transcript(vid, 'gemini35', OLD_DATE, 'OLDER')
newer = transcript(vid, 'gemini35', NEW_DATE, 'NEWER')
_first['tid'] = older
st = chain(vid, gone, source='retranscribe:gemini35', cards=False)
v, n_analyze, _ = press_continue(st)
t.check('指着的转写不在了：改用索引里最新的那份', v.get('task_id') == newer and v.get('source') == 'reused',
        f'{v.get("task_id")} / {v.get("source")}')

# ---- 5. require_speakers 开着、博主指着的那份没有说话人标签：不沿用，改用带标签的 ----
vid = new_vid()
plain = transcript(vid, 'whisper', NEW_DATE, 'PLAIN')
spk = transcript(vid, 'whisper', OLD_DATE, 'SPK', speakers=True)
_first['tid'] = plain
st = chain(vid, plain, cards=False, require_speakers=True)
v, _, _ = press_continue(st)
t.check('require_speakers：没标签的那份不沿用', v.get('task_id') == spk and v.get('source') == 'reused',
        f'{"PLAIN" if v.get("task_id") == plain else v.get("task_id")} / {v.get("source")}')
# 带标签的就沿用
vid = new_vid()
spk_mine = transcript(vid, 'whisper', OLD_DATE, 'SPK', speakers=True)
spk_other = transcript(vid, 'gemini35', NEW_DATE, 'OTHER')
_first['tid'] = spk_other
st = chain(vid, spk_mine, require_speakers=True)
v, n_analyze, _ = press_continue(st)
t.check('require_speakers：带标签的那份照样沿用', v.get('task_id') == spk_mine and n_analyze == 0,
        f'{v.get("task_id")} / analyze {n_analyze}x')

# ---- 6. 第一次建链（没有上一轮）：跟原来一样，转写过的直接复用、标 reused ----
vid = new_vid()
old = transcript(vid, 'whisper', OLD_DATE, 'OLD')
new = transcript(vid, 'gemini35', NEW_DATE, 'NEW')
_first['tid'] = old


def fake_probe(url, n=None, **k):
    calls['probe'] += 1
    return ([{'video_url': url_of(vid), 'title': 'Episode', 'video_id': vid}],
            {'name': 'Someone', 'avatar': '', 'followers': 5})


downloader.probe = fake_probe
cid = uuid.uuid4().hex
os.makedirs(A._chain_dir(cid))
first = {'id': cid, 'url': 'https://www.youtube.com/@someone', 'author': 'Someone', 'engine': 'gemini35',
         'analyze': True, 'stage': 'queued', 'max_videos': 1, 'created_at': '2026-12-01 00:00:00', 'videos': []}
A._save_chain(first)
v, n_analyze, after = press_continue(first)
t.check('第一次建链：探测了一次', calls['probe'] == 1, str(calls['probe']))
t.check('第一次建链：复用已有转写（最新的那份）、标 reused',
        v.get('task_id') == new and v.get('status') == 'done' and v.get('source') == 'reused',
        f'{"OLD" if v.get("task_id") == old else v.get("task_id")} / {v.get("status")} / {v.get("source")}')
t.check('第一次建链：已下载数 = 复用数', after.get('download_done') == 1 and after.get('download_total') == 1,
        f'{after.get("download_done")}/{after.get("download_total")}')
t.check('第一次建链：抽了一次证据卡', n_analyze == 1, str(n_analyze))

t.finish()
