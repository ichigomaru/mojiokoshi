"""録音中に付ける「後で見返したい所」の印 (画面や音声に依存しない)。"""
import re

MARK_RE = re.compile(r'＊{5} \d+(?::\d{2})+ ＊{5}')


def mark_line(elapsed):
    """txt に入れる印の1行。日本語入力のまま「＊」で検索できるように全角にする"""
    return f'＊＊＊＊＊ {elapsed} ＊＊＊＊＊'


def is_mark(line):
    return MARK_RE.fullmatch(line.strip()) is not None


def space_marks(text):
    """印の行の前後を、空行1つずつにそろえる。印が無ければそのまま返す"""
    out = []
    after_mark = False
    for line in text.split('\n'):
        if is_mark(line):
            while out and not out[-1].strip():
                out.pop()
            out += ([''] if out else []) + [line.strip(), '']
            after_mark = True
        elif after_mark and not line.strip():
            continue
        else:
            out.append(line)
            after_mark = False
    return '\n'.join(out) + ('\n' if after_mark else '')


def remove_marks(text):
    return '\n'.join(line for line in text.split('\n') if not is_mark(line))


def split_at_marks(segments, marks):
    """
    Whisper の区間 (start/end 秒) を、印の時刻にいちばん近い区間の切れ目で分ける。
    marks は [(秒, 印の行), ...]。返り値は [(区間のリスト, その直後の印の行 または None), ...]。
    時刻の無い区間があれば、印はすべて最後に置く。
    """
    timed = all(s.get('start') is not None and s.get('end') is not None for s in segments)

    def position(seconds):
        if not timed:
            return len(segments)

        def distance(i):
            """i 番目の区間の手前の切れ目までの遠さ。切れ目が無音なら、その間は 0"""
            before = segments[i - 1]['end'] if i else float('-inf')
            after = segments[i]['start'] if i < len(segments) else float('inf')
            return max(before - seconds, seconds - after, 0)
        return min(range(len(segments) + 1), key=distance)

    parts = []
    done = 0
    for seconds, line in sorted(marks, key=lambda m: m[0]):
        cut = max(done, position(seconds))
        parts.append((segments[done:cut], line))
        done = cut
    parts.append((segments[done:], None))
    return parts
