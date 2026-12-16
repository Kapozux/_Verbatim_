"""
任务持久化（SQLite）。

只记录任务的生命周期状态（pending/running/done/failed），
转写结果本身仍然存 results/<task_id>/ 文件目录，职责不变。

价值：服务重启后能从 DB 找回没跑完的任务并重新入队，
不再像纯内存 tasks 字典那样凭空消失。
"""

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta

import config

# GETAUDIO_DB 允许把库挪到持久卷里（Docker 把它指到 results/ 下，
# 否则镜像重建就丢任务状态）；默认落在 config.DATA_DIR——源码直跑时是
# getAudio/tasks.db（不变），打包成 .app 跑时是 Application Support 目录。
DB_PATH = (os.environ.get('GETAUDIO_DB')
           or os.path.join(config.DATA_DIR, 'tasks.db'))

# sqlite3 连接不跨线程共享；每次操作开新连接（量小，开销可忽略），
# 写操作用锁串行化，避免 WAL 下偶发的 database is locked。
_write_lock = threading.Lock()


def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.row_factory = sqlite3.Row
    return conn


def init():
    with _write_lock, _conn() as c:
        c.execute('''
            CREATE TABLE IF NOT EXISTS tasks (
                id            TEXT PRIMARY KEY,
                filename      TEXT,
                engine        TEXT,
                speaker_count INTEGER,
                upload_path   TEXT,
                status        TEXT,
                error         TEXT,
                created_at    TEXT,
                updated_at    TEXT
            )
        ''')
        # 后加的列：完整入参（JSON）。老库补上这一列，老行是 NULL，恢复时按旧办法猜
        cols = {r[1] for r in c.execute('PRAGMA table_info(tasks)')}
        if 'kwargs' not in cols:
            c.execute('ALTER TABLE tasks ADD COLUMN kwargs TEXT')
        # 任务是从哪来的：'chain' = 博主链批量转的（顶栏按博主显示，不进「进行中」列表）；NULL = 转写页 / 接口
        if 'origin' not in cols:
            c.execute('ALTER TABLE tasks ADD COLUMN origin TEXT')


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def create(task_id, filename, engine, speaker_count, upload_path, origin=None):
    with _write_lock, _conn() as c:
        c.execute(
            'INSERT OR REPLACE INTO tasks (id, filename, engine, speaker_count, upload_path,'
            ' status, error, created_at, updated_at, origin) VALUES (?,?,?,?,?,?,?,?,?,?)',
            (task_id, filename, engine, speaker_count, upload_path,
             'pending', None, _now(), _now(), origin),
        )


def set_status(task_id, status, error=None):
    with _write_lock, _conn() as c:
        c.execute(
            'UPDATE tasks SET status=?, error=?, updated_at=? WHERE id=?',
            (status, error, _now(), task_id),
        )


def set_upload_path(task_id, upload_path):
    """链接任务下完音频后补登源文件位置：重启能恢复，网络错重排也找得到。"""
    with _write_lock, _conn() as c:
        c.execute('UPDATE tasks SET upload_path=?, updated_at=? WHERE id=?',
                  (upload_path, _now(), task_id))


def set_engine(task_id, engine):
    """换引擎重投一个既有 task_id 时同步这一列，不然它永远留着创建时那个引擎。

    2026-09-22 真实事故：链条从 whisper 切到 gemini35 重跑，重投走的是「音频还在
    就直接重转」这条分支——只改了运行时传给 run_transcription 的 engine 参数，
    没改这一列。等服务再崩一次、recover_unfinished_tasks() 从这张表按 engine 列
    找回任务时，读到的还是最初那个 whisper，跟当时实际在跑的引擎对不上——拔电
    禁 Whisper 的闸门一查，几百个本该走 gemini35 的任务全被当成 whisper 挡了下来。
    """
    with _write_lock, _conn() as c:
        c.execute(
            'UPDATE tasks SET engine=?, updated_at=? WHERE id=?',
            (engine, _now(), task_id),
        )


def set_kwargs(task_id, kwargs):
    """转写的完整入参（extra_meta、summarize……）。重启恢复时原样带上，不然 source_url、
    project_id、upload_date 这些只在内存里的东西一重启就丢。"""
    with _write_lock, _conn() as c:
        c.execute('UPDATE tasks SET kwargs=?, updated_at=? WHERE id=?',
                  (json.dumps(kwargs, ensure_ascii=False, default=str), _now(), task_id))


def kwargs_of(row):
    """→ 存下的入参 dict；老行 / 坏数据 → None。"""
    try:
        v = json.loads(row.get('kwargs') or 'null')
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def delete(task_id):
    """转写删了：这一行也删，免得重启恢复、统计时还看到它。"""
    with _write_lock, _conn() as c:
        c.execute('DELETE FROM tasks WHERE id=?', (task_id,))


def delete_many(task_ids):
    """一批转写删了（清空全部历史）：一次事务删掉这些行。"""
    with _write_lock, _conn() as c:
        c.executemany('DELETE FROM tasks WHERE id=?', [(t,) for t in task_ids])


def unfinished():
    """服务启动时调用：返回所有没跑完的任务行。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM tasks WHERE status IN ('pending', 'running')"
        ).fetchall()
    return [dict(r) for r in rows]


def activity(minutes=20, limit=50):
    """「进行中」列表（2026-11-16，用户：「我即使页面关了也能显示」）：没跑完的 + 最近 minutes 分钟里结束的，
    不含博主链的（origin='chain'）。新的在前。"""
    since = (datetime.now() - timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M:%S')
    cols = "SELECT id, filename, engine, status, error, created_at, updated_at FROM tasks WHERE COALESCE(origin, '') != 'chain' "
    with _conn() as c:
        # 没跑完的全给（一次排了上百条时，早排的不能被 limit 挤掉）；limit 只管最近结束的那些
        live = c.execute(cols + "AND status IN ('pending', 'running')").fetchall()
        ended = c.execute(cols + "AND status NOT IN ('pending', 'running') AND updated_at >= ? "
                          "ORDER BY created_at DESC LIMIT ?", (since, limit)).fetchall()
    return sorted((dict(r) for r in [*live, *ended]), key=lambda r: r['created_at'] or '', reverse=True)


def get(task_id):
    """按 id 取单个任务行，不存在返回 None。"""
    with _conn() as c:
        r = c.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
    return dict(r) if r else None
