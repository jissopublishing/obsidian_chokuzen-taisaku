"""daily-log-state.json の合流：両方の会話を残し、同じ会話は新しい時刻を採る。
git の merge driver として呼ばれる（引数: 共通の祖先 %O, 手元 %A, 相手 %B）。結果は %A に書く。"""
import json
import sys


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


_, ours, theirs = sys.argv[1], sys.argv[2], sys.argv[3]
a, b = load(ours), load(theirs)
for key, val in b.items():
    if key not in a or str(val) > str(a[key]):
        a[key] = val
with open(ours, "w", encoding="utf-8") as f:
    json.dump(a, f, ensure_ascii=False, indent=2)
