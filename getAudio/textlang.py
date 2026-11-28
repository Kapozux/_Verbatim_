"""内容是中文还是英文，给「输出跟原文同一种语言」用。

提示词大多是中文写的，只写一句「跟原文同一种语言」时，便宜模型（DeepSeek / flash-lite）会跟着提示词写中文——
2026-10-03 All-In 四期英文节目的摘要、标题、笔记本综述全成了中文。所以先在这里判断好，再把「用英文 / 用中文」
明确写进提示词。按汉字数 vs 英文单词数比：中文里夹英文术语、英文里带几个中文地名都判得对。"""
import re

_CJK = re.compile(r'[㐀-鿿豈-﫿]')
_WORD = re.compile(r'[A-Za-z]{2,}')


def detect(text, sample=20000):
    """'zh' / 'en'；几乎没有文字时 None（调用方照旧让模型跟随原文）。"""
    s = (text or '')[:sample]
    cjk, words = len(_CJK.findall(s)), len(_WORD.findall(s))
    if cjk + words < 5:
        return None
    return 'zh' if cjk >= words else 'en'


# 常用字里简繁写法不同、且两边都只在各自那套里出现的（「后 / 里」这类繁体里也有的字不收）
_TRAD = set('這個們說為時會來對國學過還發經麼點沒進關開實現問題應該種當與從無業產東車長門間電話體認讓邊變'
            '愛灣樣見聽買請觀機樂師書歲讀寫錢語嗎親兒數員氣聲雖難總動張遠場處報轉熱歡覺'
            '臺')      # 「臺」简体里不用，没有成对的简体字
_SIMP = set('这个们说为时会来对国学过还发经么点没进关开实现问题应该种当与从无业产东车长门间电话体认让边变'
            '爱湾样见听买请观机乐师书岁读写钱语吗亲儿数员气声虽难总动张远场处报转热欢觉')


def is_traditional(text, sample=20000):
    """中文是不是繁体写的。数常用字的繁体写法和简体写法哪边多：简体里夹一两个繁体字（人名、引用）不算。"""
    s = (text or '')[:sample]
    trad, simp = sum(c in _TRAD for c in s), sum(c in _SIMP for c in s)
    return trad >= 3 and trad > simp


def rule(text, fields):
    """写进提示词的一句话：fields 是要求的字段（如 'overview / title / summary'）。判断不了时返回原来的「跟随原文」。"""
    lang = detect(text)
    if lang == 'en':
        return f'Write {fields} in English — the source is in English.'
    if lang == 'zh':
        return f'{fields} 全部用中文写（原文是中文）。'
    return f'{fields} 用与原文相同的语言输出——原文是中文就用中文，是英文就用英文。'
