"""标题里带 / 的期，存进 meta.json 的名字不能只剩最后一个 / 后面那截（GitHub #35）。
以前 _save_results 一律 os.path.basename：对上传的文件路径是对的，但贴链接、博主链、单期重转写传进来的是视频标题，
「2026/11/05 直播回放」存下来只剩「05 直播回放」。现在标题原样存，只有上传 / 本机文件在入口处取文件名。

跑生产代码：app._save_results、/upload → _enqueue_task、/api/transcribe_local → _enqueue_local_task、
recover_unfinished_tasks、voices.find_original。
桩：app.submit_transcription（记下提交的参数，不起转写线程）、app.preflight_media（不依赖 ffprobe）。
数据：几个字节的假音频文件。
"""
import io
import json
import os

from _support import Checks, isolate

TMP = isolate('title_slash')
import app as A  # noqa: E402
import taskdb  # noqa: E402
import voices  # noqa: E402

t = Checks()
R = A.config.RESULTS_FOLDER
os.makedirs(A.config.UPLOAD_FOLDER, exist_ok=True)
AUDIO = os.path.join(TMP, 'src.m4a')
with open(AUDIO, 'wb') as f:
    f.write(b'\0' * 64)
SEGS = [{'timestamp': '00:00:01', 'text': '大家好，今天聊一下三季度的情况。'}]


def saved_name(tid):
    with open(os.path.join(R, tid, 'meta.json'), encoding='utf-8') as fh:
        return json.load(fh)['filename']


# 1 链接来的标题（博主链 / 单期重转写的「标题 [id].后缀」、单链接的标题、没标题时的链接）原样存
TITLES = ['2026/11/05 直播回放：Q3 财报 [dQw4w9WgXcQ].m4a',
          'AI/ML 入门 第 3 期',
          'https://www.youtube.com/watch?v=dQw4w9WgXcQ']
for i, title in enumerate(TITLES):
    tid = f'{i:08d}-0000-4000-8000-000000000000'
    A._save_results(tid, title, 'gemini35', AUDIO, list(SEGS), None)
    t.check(f'带 / 的标题原样存：{title[:16]}', saved_name(tid) == title, saved_name(tid))

# 2 上传：客户端给的文件名带目录（文件夹上传、..）时，任务表和转写拿到的都只是文件名
submitted = []
A.submit_transcription = lambda engine, fn, *a, **k: submitted.append(a)
A.preflight_media = lambda path: None
client = A.app.test_client()
for sent, want in [('lectures/week 3/talk.wav', 'talk.wav'),
                   ('../../etc/quiz.wav', 'quiz.wav'),
                   ('plain.wav', 'plain.wav')]:
    submitted.clear()
    r = client.post('/upload', data={'audio': (io.BytesIO(b'\0' * 64), sent), 'engine': 'gemini35'},
                    content_type='multipart/form-data')
    tid = (r.get_json() or {}).get('task_id')
    row = taskdb.get(tid) if tid else {}
    # run_transcription 的位置参数：task_id, filepath, engine, original_filename, q, …
    passed = submitted[0][3] if submitted else None
    t.check(f'上传 {sent!r} 只留文件名', r.status_code == 200 and passed == want and row.get('filename') == want,
            f'{r.status_code} passed={passed!r} row={row.get("filename")!r}')
    if tid and passed is not None:
        A._save_results(tid, passed, 'gemini35', AUDIO, list(SEGS), None)
        t.check(f'上传 {sent!r} 存下来的名字', saved_name(tid) == want, saved_name(tid))

# 批量上传、往笔记本里传：回给页面的名字跟任务表里的一样，也只是文件名
r = client.post('/upload_batch', data={'audios': (io.BytesIO(b'\0' * 64), 'lectures/week 3/batch.wav'),
                                       'engine': 'gemini35'}, content_type='multipart/form-data')
rows = (r.get_json() or {}).get('tasks') or []
t.check('批量上传：返回的名字只留文件名', r.status_code == 200 and [x.get('filename') for x in rows] == ['batch.wav'],
        r.get_data(as_text=True))
nb = (client.post('/api/projects', json={'name': 'Uploads'}).get_json() or {}).get('id')
r = client.post(f'/api/chain/{nb}/sources/upload',
                data={'audios': (io.BytesIO(b'\0' * 64), 'lectures/week 3/nb.wav'), 'engine': 'gemini35'},
                content_type='multipart/form-data')
rows = (r.get_json() or {}).get('tasks') or []
t.check('往笔记本里传：返回的名字只留文件名', r.status_code == 200 and [x.get('filename') for x in rows] == ['nb.wav'],
        r.get_data(as_text=True))

# 反斜杠在 multipart 头里会被 werkzeug 当转义吃掉，走不到这一步；直接测取名的那一个函数
t.check('Windows 路径只留文件名', A._upload_display_name('C:\\Users\\me\\Desktop\\课堂.wav') == '课堂.wav',
        A._upload_display_name('C:\\Users\\me\\Desktop\\课堂.wav'))

# 3 本机文件路径：只留文件名
local = os.path.join(TMP, 'my recordings', 'lesson 1.m4a')
os.makedirs(os.path.dirname(local))
with open(local, 'wb') as f:
    f.write(b'\0' * 64)
submitted.clear()
r = client.post('/api/transcribe_local', json={'path': local})
t.check('本机路径只留文件名', r.status_code == 200 and submitted and submitted[0][3] == 'lesson 1.m4a',
        f'{r.status_code} {r.get_json()} {submitted[0][3] if submitted else None!r}')

# 4 重启恢复：任务表里带 / 的标题原样交回转写（不在这一步又被截）
rid = 'r' * 32
rup = os.path.join(A.config.UPLOAD_FOLDER, f'{rid}.m4a')
with open(rup, 'wb') as f:
    f.write(b'\0' * 64)
taskdb.create(rid, TITLES[0], 'gemini35', None, rup, origin='chain')
taskdb.set_status(rid, 'running')
submitted.clear()
A.recover_unfinished_tasks()
got = [a[3] for a in submitted if a[0] == rid]
t.check('恢复的任务带着完整标题', got == [TITLES[0]], str(got))

# 5 按原文件名找录音（voices.find_original）：名字里带 / 的是标题不是文件名，不能拼成搜索目录以外的路径
search = os.path.join(TMP, 'desktop')
outside = os.path.join(TMP, 'outside')
os.makedirs(search)
os.makedirs(outside)
for d in (search, outside):
    with open(os.path.join(d, 'x.m4a'), 'wb') as f:
        f.write(b'\0' * 64)
voices.SEARCH_DIRS = (search,)


def find(name):
    tid = 'f' * 32
    os.makedirs(os.path.join(R, tid), exist_ok=True)
    with open(os.path.join(R, tid, 'meta.json'), 'w', encoding='utf-8') as fh:
        json.dump({'id': tid, 'filename': name}, fh)
    return voices.find_original(tid)


t.check('普通文件名照旧能找到', find('x.m4a') == os.path.join(search, 'x.m4a'), str(find('x.m4a')))
t.check('绝对路径样的名字不去找', find(os.path.join(outside, 'x.m4a')) is None)
t.check('带 .. 的名字不去找', find('../outside/x.m4a') is None)

t.finish()
