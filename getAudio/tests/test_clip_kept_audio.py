"""出处上的「听原话」/ 下载片段（/api/clip）和现场对齐（/api/cite/align）要找得到「保留音频」留在
results/<tid>/audio<ext> 的那一份（GitHub #42）：上传的录音转完 uploads/ 里就删了、又没有链接可以重下，
原来播放器放得出来、片段却说没留音频。ffmpeg 是本机程序，真跑。"""
import hashlib
import json
import os
import subprocess
import uuid

from _support import Checks, isolate, make_transcript

TMP = isolate('clip_kept')
import app as A  # noqa: E402

t = Checks()
c = A.app.test_client()
SEGS = [('00:00:05', 'hello there'), ('00:00:15', 'second line')]


def recording(audio_ext='.m4a', write_audio=True):
    """一条上传的录音：没有来源链接；write_audio 时结果目录里留着音频。返回 (tid, 目录, 音频路径)。"""
    tid = make_transcript(A.config.RESULTS_FOLDER, SEGS, title='Lesson', tid=str(uuid.uuid4()))
    d = os.path.join(A.config.RESULTS_FOLDER, tid)
    audio = os.path.join(d, 'audio.m4a')
    if write_audio:
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=40',
                        '-c:a', 'aac', audio], check=True)
    mp = os.path.join(d, 'meta.json')
    with open(mp, encoding='utf-8') as f:
        m = json.load(f)
    m.update({'audio_ext': audio_ext, 'source_url': ''})
    with open(mp, 'w', encoding='utf-8') as f:
        json.dump(m, f)
    return tid, d, audio


def digest(p):
    with open(p, 'rb') as f:
        return hashlib.sha1(f.read()).hexdigest()


# ---- 留了音频：播放器和片段读的是同一份 ----
tid, d, audio = recording()
before = digest(audio)
r = c.get(f'/api/history/{tid}/audio')
t.check('播放器接口放得出保留的音频', r.status_code == 200 and r.mimetype == 'audio/mp4', f'{r.status_code}')
r.close()
t.check('_local_audio 找到结果目录里保留的那份', A._local_audio(tid) == audio, repr(A._local_audio(tid)))
r = c.get(f'/api/clip?task_id={tid}&start=5&dur=10')
t.check('没有链接的上传录音也切得出片段', r.status_code == 200 and r.mimetype == 'audio/mp4' and len(r.data) > 1000,
        f'{r.status_code} {r.get_data(as_text=True)[:120] if r.status_code != 200 else len(r.data)}')
r.close()
t.check('切完片段，保留的音频原样还在', os.path.isfile(audio) and digest(audio) == before)
t.check('片段缓存在 _clips 里，不在这条转写的目录里',
        os.path.isfile(os.path.join(A._CLIP_DIR, f'{tid}_5_10.m4a')) and sorted(os.listdir(d)) ==
        ['audio.m4a', 'meta.json', 'transcript.json'], str(sorted(os.listdir(d))))

# ---- 现场对齐走同一条路：本机 Whisper 打桩，只看它拿到了片段、原文件没被动 ----
got = {}


def fake_words(clip):
    got['clip'] = clip
    got['ok'] = os.path.isfile(clip) and os.path.getsize(clip) > 1000
    return [(5.0, 'hello'), (5.4, 'there'), (6.0, 'again')]


real_words = A.wordtime.whisper_words
A.wordtime.whisper_words = fake_words
r = c.post('/api/cite/align', json={'task_id': tid, 'sec': 5, 'quote': 'hello there again'})
A.wordtime.whisper_words = real_words
t.check('现场对齐拿到了从保留音频切出来的片段', r.status_code == 200 and got.get('ok'),
        f'{r.status_code} {r.get_data(as_text=True)[:120]} {got}')
t.check('对齐完，保留的音频原样还在', os.path.isfile(audio) and digest(audio) == before)

# ---- uploads/ 里还有原文件时照旧先用它 ----
tid2, _, audio2 = recording()
os.makedirs(A.config.UPLOAD_FOLDER, exist_ok=True)
up = os.path.join(A.config.UPLOAD_FOLDER, tid2 + '.m4a')
with open(up, 'wb') as f:
    f.write(b'x')
t.check('uploads/ 里的原文件优先', A._local_audio(tid2) == up, repr(A._local_audio(tid2)))
os.remove(up)

# ---- 没留音频的几种情况：跟原来一样 ----
tid3, d3, _ = recording(audio_ext='')            # 文件在，但 meta 说没留（清理音频之后的状态）
t.check('audio_ext 为空时不认结果目录里的文件', A._local_audio(tid3) == '', repr(A._local_audio(tid3)))
os.rename(os.path.join(d3, 'audio.m4a'), os.path.join(d3, 'audio.wav'))
t.check('audio_ext 为空时也不猜 .wav', A._local_audio(tid3) == '', repr(A._local_audio(tid3)))
tid4, _, _ = recording(write_audio=False)        # meta 说留了，文件不在
t.check('文件不存在时找不到', A._local_audio(tid4) == '', repr(A._local_audio(tid4)))
r = c.get(f'/api/clip?task_id={tid4}&start=5&dur=10')
t.check('没音频也没链接：片段照旧报 502', r.status_code == 502 and 'No audio kept' in (r.get_json() or {}).get('error', ''),
        f'{r.status_code}')
t.check('没有这条转写时找不到', A._local_audio(str(uuid.uuid4())) == '')
t.check('tid 不合法时找不到', A._local_audio('../' + tid) == '' and A._local_audio('') == '')
r = c.get('/api/clip?task_id=../x&start=5')
t.check('tid 不合法：片段接口照旧 400', r.status_code == 400, f'{r.status_code}')
r = c.get(f'/api/history/{tid4}/audio')
t.check('播放器接口：文件不存在照旧 404', r.status_code == 404, f'{r.status_code}')

# ---- 只转了视频里一段的（meta.clip）：保留的音频从那一段开头算 0，转写时间是整个视频的，不能拿来切 ----
tid, d, audio = recording()
mp = os.path.join(d, 'meta.json')
with open(mp, encoding='utf-8') as f:
    m = json.load(f)
m['clip'] = '600-700'
with open(mp, 'w', encoding='utf-8') as f:
    json.dump(m, f)
t.check('只转了一段的：_local_audio 不用保留的那份', A._local_audio(tid) == '', repr(A._local_audio(tid)))
t.finish()
