"""笔记本 / 合集正在抽证据卡时，别处对 chain.json 的改动（加录音、改名、拿掉来源）不能被抽卡线程收尾时冲掉。
GitHub #39：抽卡线程手里拿着开工时读的那份 state，每抽完一期和收尾时整份写回，期间加进来的录音从笔记本里消失
（接口明明回了 added: 1）、改的名字变回旧的、拿掉的来源又回来。
跑生产代码：/api/projects、/sources/transcripts、/cards/build、/rename、DELETE /sources/<id>、/api/collections、
DELETE /api/chain/<id> → _project_refresh / _build_collection。
桩（只在模型边界）：analyze.analyze_episode（用 threading.Event 卡在「正在抽」，不靠 sleep 赌时序）/ synthesize_collection、
ask._embed_texts；_auto_tag / _annotate_speakers / _review_episode_transcript 置空；downloader.fetch_upload_date（补日期要连网）。"""
import json
import os
import threading
import time

from _support import Checks, fake_embed, isolate, make_transcript

isolate('buildedits')
import analyze  # noqa: E402
import app as A  # noqa: E402
import ask  # noqa: E402
import downloader  # noqa: E402

t = Checks()
R = A.config.RESULTS_FOLDER
gate, entered = threading.Event(), threading.Event()
calls = []


def held_extract(title, text, author, **k):
    calls.append(title)
    entered.set()
    gate.wait(30)                       # 测试放行之前，抽卡线程就停在这里
    return {'title': title, 'cards': [{'obs': 'x', 'quote': text.split('] ', 1)[-1][:40], 'timestamp': '00:00:01',
                                       'layer': '他的主张'}], 'metrics': {}}


analyze.analyze_episode = held_extract
analyze.synthesize_collection = lambda eps, name, **k: '# 综述\n\nstub'
ask._embed_texts = fake_embed
downloader.fetch_upload_date = lambda url: '20260901'
A._auto_tag = lambda cdir: None
A._annotate_speakers = lambda cdir, eps: None
A._review_episode_transcript = lambda tid, preset=None: json.load(
    open(os.path.join(R, tid, 'transcript.json'), encoding='utf-8'))

built = threading.Event()               # 合集的后台线程没有登记表可查：包一层，跑完打个招呼
_real_build = A._build_collection


def _build_and_tell(state, *a, **k):
    try:
        return _real_build(state, *a, **k)
    finally:
        built.set()


A._build_collection = _build_and_tell
c = A.app.test_client()


def wait_idle(cid, limit=60):
    end = time.time() + limit
    while time.time() < end and cid in A._project_jobs:
        time.sleep(0.05)


def hold():
    gate.clear()
    entered.clear()
    built.clear()
    calls.clear()


def card_tids(cid):
    d = A._chain_dir(cid)
    return {json.load(open(os.path.join(d, f), encoding='utf-8')).get('task_id')
            for f in os.listdir(d) if f.startswith('cards_')}


def lesson(n, url=''):
    return make_transcript(R, [('00:00:01', f'第{n}课：老师讲动量守恒。'), ('00:00:09', '同学们做题。')],
                           title=f'Lesson {n}', url=url)


# ---- 1 笔记本：抽卡途中加一条录音、改名、拿掉一条 ----
T1, TX, T2 = lesson(1), lesson(9), lesson(2)
pid = c.post('/api/projects', json={'name': 'Physics'}).get_json()['id']
gate.set()
c.post(f'/api/chain/{pid}/sources/transcripts', json={'task_ids': [T1, TX]})
wait_idle(pid)
hold()
c.post(f'/api/chain/{pid}/cards/build')
assert entered.wait(30), '抽卡线程没走到 analyze_episode'
added = c.post(f'/api/chain/{pid}/sources/transcripts', json={'task_ids': [T2]}).get_json()
c.post(f'/api/chain/{pid}/rename', json={'name': 'Physics HL'})
gone = c.delete(f'/api/chain/{pid}/sources/{TX}')
mid = A._read_chain(pid)
t.check('抽卡途中：加录音、改名、拿掉来源三个请求都成功',
        added.get('added') == 1 and gone.status_code == 200
        and [v['task_id'] for v in mid['videos']] == [T1, T2] and mid['author'] == 'Physics HL',
        f"added={added} remove={gone.status_code} videos={[v['title'] for v in mid['videos']]} name={mid['author']}")
gate.set()
wait_idle(pid)
end = A._read_chain(pid)
t.check('抽完后，途中加的录音还在笔记本里', T2 in [v['task_id'] for v in end['videos']],
        f"videos={[v['title'] for v in end['videos']]}")
t.check('抽完后，途中拿掉的来源没有被写回来', TX not in [v['task_id'] for v in end['videos']],
        f"videos={[v['title'] for v in end['videos']]}")
t.check('抽完后，途中改的名字还在', end['author'] == 'Physics HL' and end.get('renamed') is True,
        f"author={end['author']!r}")
t.check('抽卡线程自己管的字段照常写上', end.get('stage') == 'done' and end.get('final_doc') == '总分析.md'
        and bool(end.get('finished_at')) and 'analyzed_done' in end,
        f"stage={end.get('stage')} final_doc={end.get('final_doc')}")
t.check('期数跟着盘上的视频表走', end.get('download_total') == 2 and [v['index'] for v in end['videos']] == [0, 1],
        f"download_total={end.get('download_total')} index={[v['index'] for v in end['videos']]}")
t.check('途中加的那期，跑完这一轮后接着抽了卡（每期只抽一次）',
        T2 in card_tids(pid) and calls.count('Lesson 2') == 1 and calls.count('Lesson 1') == 1, f'calls={calls}')
t.check('途中拿掉的那期没留下卡片文件', TX not in card_tids(pid), f'{len(card_tids(pid))} 份卡片文件')

# ---- 2 合集：抽卡途中改名；补上的上架日期（线程改的每期字段）也要落盘 ----
a, b = lesson(3, url='https://example.com/v/3'), lesson(4)
hold()
cid = c.post('/api/collections', json={'name': '旧名字', 'task_ids': [a, b]}).get_json()['id']
assert entered.wait(30), '合集的抽卡线程没走到 analyze_episode'
r = c.post(f'/api/chain/{cid}/rename', json={'name': '新名字'})
gate.set()
assert built.wait(60), '合集没建完'
st = A._read_chain(cid)
t.check('合集抽卡途中改的名字，建完还在', r.status_code == 200 and st['author'] == '新名字' and st['stage'] == 'done',
        f"author={st['author']!r} stage={st['stage']}")
t.check('开工时补的上架日期写进了盘上那一期', st['videos'][0].get('upload_date') == '20260901'
        and not st['videos'][1].get('upload_date'), f"{[v.get('upload_date') for v in st['videos']]}")

# 「继续」时请求里带的设置（换分析预设）：以前靠抽卡线程整份写回才落盘，现在接口自己先存
hold()
gate.set()
c.post(f'/api/chain/{cid}/retry', json={'analysis_preset': 'deepseek'})
assert built.wait(60), '合集重跑没跑完'
st = A._read_chain(cid)
t.check('合集「继续」时换的分析预设存下来了', st.get('analysis_preset') == 'deepseek' and st['author'] == '新名字'
        and st['stage'] == 'done', f"preset={st.get('analysis_preset')} author={st['author']!r} stage={st['stage']}")

# ---- 3 合集：抽卡途中整个删掉，线程收尾时不能把它写回来 ----
d1, d2 = lesson(5), lesson(6)
hold()
did = c.post('/api/collections', json={'name': '要删的', 'task_ids': [d1, d2]}).get_json()['id']
assert entered.wait(30), '合集的抽卡线程没走到 analyze_episode'
c.delete(f'/api/chain/{did}')
gate.set()
assert built.wait(60), '被删的合集的线程没收尾'
t.check('抽卡途中删掉的合集没有被写回来', not os.path.exists(A._chain_dir(did)),
        f'{os.listdir(A._chain_dir(did)) if os.path.isdir(A._chain_dir(did)) else ""}')
t.finish()
