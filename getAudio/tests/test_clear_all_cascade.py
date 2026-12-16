"""清空全部历史（DELETE /api/history）要和一条一条删做同样的清理。

以前只删结果目录：笔记本登记表里还挂着被删的转写，来源栏把它们显示成「转写中」、一直轮询，
tasks.db 的行也留着。单条删除（DELETE /api/history/<id>）早就两样都清，现在两条路共用同一段清理。

跑生产代码：DELETE /api/history、/api/chain/<id>/sources、登记表 sources.json、taskdb。不调模型。
数据：四条转写。a、b 正常删；busy 正在转写（在 tasks 里，跳过）；stuck 的目录删不掉（rmtree 被打桩成不动它）。
笔记本 A 挂着 a、b、busy、stuck，文件夹里还有一份文档；笔记本 B 挂着 a；笔记本 C 没有录音。
"""
import os
import uuid

from _support import Checks, isolate, make_transcript

TMP = isolate('clear_all_cascade')
import app as A  # noqa: E402
import taskdb  # noqa: E402

t = Checks()
client = A.app.test_client()
R = A.config.RESULTS_FOLDER


def transcript(title):
    tid = make_transcript(R, [('00:00:01', 'hello')], title=title, tid=str(uuid.uuid4()))
    taskdb.create(tid, title, 'gemini35', None, '')
    taskdb.set_status(tid, 'done')
    return tid


def notebook(name):
    return (client.post('/api/projects', json={'name': name}).get_json() or {}).get('id')


a, b, busy, stuck = transcript('A'), transcript('B'), transcript('Busy'), transcript('Stuck')
doc = 'd' * 32
nb_a, nb_b, nb_c = notebook('Notebook A'), notebook('Notebook B'), notebook('Notebook C')

reg = A._reg(nb_a)
reg['recordings'] = [{'task_id': x, 'added_at': '2026-10-09'} for x in (a, b, busy, stuck)]
reg['folders'] = [{'name': 'f', 'items': [a, doc, busy, b, stuck]}]
A._reg_save(nb_a, reg)
reg = A._reg(nb_b)
reg['recordings'] = [{'task_id': a, 'added_at': '2026-10-09'}]
A._reg_save(nb_b, reg)

# busy 正在转写；stuck 的目录删不掉
A.tasks[busy] = {'status': 'running'}
real_rmtree = A.shutil.rmtree
A.shutil.rmtree = lambda p, *x, **k: None if os.path.basename(p) == stuck else real_rmtree(p, *x, **k)

# 数一数每个笔记本的登记表写了几次：一次清几千条时不能每条都把所有登记表重写一遍
saves = []
real_save = A._reg_save
A._reg_save = lambda cid, reg: (saves.append(cid), real_save(cid, reg))[1]

r = client.delete('/api/history')
A.shutil.rmtree = real_rmtree
A._reg_save = real_save
body = r.get_json() or {}
t.check('清空成功', r.status_code == 200 and body.get('ok') is True, r.get_data(as_text=True))
t.check('正在转写的那条跳过', body.get('skipped') == 1 and os.path.isdir(os.path.join(R, busy)), str(body))
t.check('deleted 只数真的删掉的两条，没删成的不算', body.get('deleted') == 2, str(body))
t.check('目录真的删了', not os.path.isdir(os.path.join(R, a)) and not os.path.isdir(os.path.join(R, b)))

reg = A._reg(nb_a)
left = [x.get('task_id') for x in reg['recordings']]
t.check('笔记本 A：删掉的录音拿掉，跳过的和没删成的留着', left == [busy, stuck], str(left))
t.check('笔记本 A：文件夹里也拿掉，文档和留下的录音还在',
        reg['folders'][0]['items'] == [doc, busy, stuck], str(reg['folders']))
t.check('笔记本 B：录音拿掉了', not A._reg(nb_b)['recordings'], str(A._reg(nb_b)['recordings']))
t.check('tasks.db：删掉的行没了', taskdb.get(a) is None and taskdb.get(b) is None)
t.check('tasks.db：跳过的和没删成的行还在', taskdb.get(busy) is not None and taskdb.get(stuck) is not None)
t.check('每个受影响的笔记本只写一次，没受影响的不写', sorted(saves) == sorted([nb_a, nb_b]), str(saves))

# 来源栏：删掉的两条不再出现（以前会一直显示「转写中」）
src = client.get(f'/api/chain/{nb_a}/sources').get_json() or {}
shown = [x.get('task_id') for x in src.get('recordings') or []]
t.check('来源栏不再列出删掉的转写', a not in shown and b not in shown, str(src.get('recordings')))
src_b = client.get(f'/api/chain/{nb_b}/sources').get_json() or {}
t.check('笔记本 B 来源栏没有「转写中」的条目',
        not any(x.get('status') == 'transcribing' for x in src_b.get('recordings') or []), str(src_b.get('recordings')))

# 单条删除：目录没删成就报错，笔记本里那条和 tasks.db 的行都留着
A.shutil.rmtree = lambda p, *x, **k: None
r = client.delete(f'/api/history/{stuck}')
A.shutil.rmtree = real_rmtree
t.check('单条删除没删成：报错、不级联',
        r.status_code == 500 and taskdb.get(stuck) is not None
        and stuck in [x.get('task_id') for x in A._reg(nb_a)['recordings']], r.get_data(as_text=True))
r = client.delete(f'/api/history/{stuck}')
t.check('单条删除删成了：照旧级联',
        r.status_code == 200 and taskdb.get(stuck) is None
        and stuck not in [x.get('task_id') for x in A._reg(nb_a)['recordings']], r.get_data(as_text=True))

t.finish()
