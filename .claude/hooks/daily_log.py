"""会話をその日のデイリーノート（YYYY-MM-DD.md）に全文で書き足し、GitHubにプッシュする。

デイリーノートの置き場所とファイル名の書式は、Obsidian のデイリーノート設定に合わせる（設定がなければVault直下・YYYY-MM-DD）。

Claude Code のフック（Stop / PreCompact / SessionEnd）から呼ばれる。
どこまで書いたかはセッションごとに .claude/daily-log-state.json に記録し、同じ会話を二重に書かない。
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
STATE_FILE = os.path.join(".claude", "daily-log-state.json")
REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def parse_ts(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def user_text(entry):
    content = entry["message"]["content"]
    if isinstance(content, str):
        parts = [content]
    else:
        parts = []
        for block in content:
            if block.get("type") == "text":
                parts.append(block["text"])
            elif block.get("type") == "image":
                parts.append("（画像を添付）")
    return REMINDER_RE.sub("", "\n\n".join(parts)).strip()


def assistant_text(entry):
    content = entry["message"].get("content", [])
    if isinstance(content, str):
        return content.strip()
    return "\n\n".join(b["text"] for b in content if b.get("type") == "text").strip()


def load_turns(transcript_path):
    """人が書いたメッセージごとに、Claude の返事の文章をまとめる。"""
    turns = []
    with open(transcript_path, encoding="utf-8") as f:
        for line in f:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("isSidechain"):
                continue
            kind = entry.get("type")
            if kind == "user" and (entry.get("origin") or {}).get("kind") == "human":
                text = user_text(entry)
                if text:
                    turns.append({"ts": entry["timestamp"], "user": text, "replies": []})
            elif kind == "assistant" and turns:
                text = assistant_text(entry)
                if text:
                    turns[-1]["replies"].append(text)
            elif kind == "queue-operation" and entry.get("operation") == "enqueue" and turns:
                # 返事の途中で送られたメッセージ。あとで普通のメッセージとして届いた場合は、そちらだけを書く
                text = (entry.get("content") or "").strip()
                # システムからの通知（<task-notification> など）やコマンド（/〜）は人のメッセージではない
                if text and not text.startswith(("<", "/")):
                    turns[-1]["replies"].append({"ts": entry["timestamp"], "user": text})
    # 途中で送ったメッセージが、あとで（まとめて・空白が違う形で）届いた場合も二重に書かない
    squash = lambda s: re.sub(r"\s+", "", s)
    delivered = [squash(turn["user"]) for turn in turns]
    for turn in turns:
        turn["replies"] = [
            r for r in turn["replies"]
            if not (isinstance(r, dict) and any(squash(r["user"]) in d for d in delivered))
        ]
    return turns


def format_reply(reply):
    if isinstance(reply, str):
        return reply
    time = parse_ts(reply["ts"]).astimezone(JST).strftime("%H:%M")
    return "**私:**（{}・作業中に追加で送ったメッセージ）\n{}\n\n**Claude:**".format(time, reply["user"])


def format_turn(turn):
    time = parse_ts(turn["ts"]).astimezone(JST).strftime("%H:%M")
    return "\n---\n\n**私:**（{}）\n{}\n\n**Claude:**\n{}\n".format(
        time, turn["user"], "\n\n".join(format_reply(r) for r in turn["replies"])
    )


def daily_settings(vault):
    """Obsidian のデイリーノート設定（フォルダと日付の書式）。設定がなければVault直下・YYYY-MM-DD。"""
    try:
        with open(os.path.join(vault, ".obsidian", "daily-notes.json"), encoding="utf-8") as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = {}
    folder = settings.get("folder", "").strip("/")
    fmt = settings.get("format") or "YYYY-MM-DD"
    fmt = fmt.replace("YYYY", "%Y").replace("MM", "%m").replace("DD", "%d")
    return folder, fmt


def append_to_note(vault, day, text):
    folder, fmt = daily_settings(vault)
    folder = os.path.join(vault, folder)
    os.makedirs(folder, exist_ok=True)
    date = day.strftime(fmt)
    path = os.path.join(folder, date + ".md")
    is_new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8") as f:
        if is_new:
            f.write("# {}\n".format(date))
        f.write(text)
    return path


def push(vault, paths):
    """コミットとプッシュは裏で動かし、Claude の返事を待たせない。"""
    files = " ".join('"{}"'.format(os.path.relpath(p, vault)) for p in paths)
    script = (
        "git add -f -- {files} && "
        "git -c user.name=Claude -c user.email=noreply@anthropic.com "
        "commit -q -m 'デイリーノートに会話を自動記録'; "
        # 保存前の変更があっても取り込めるよう --autostash。2台のMacの記録がぶつかったら
        # merge.gitattributes のルールで両方残す。コミットが無くても、たまった分は push する。
        "(git -c core.attributesFile=.claude/hooks/merge.gitattributes "
        "-c 'merge.dailystate.driver=python3 .claude/hooks/merge_state.py %O %A %B' "
        "pull -q --rebase --autostash || git rebase --abort) && git push -q"
    ).format(files=files)
    subprocess.Popen(
        ["bash", "-c", script],
        cwd=vault,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    hook = json.loads(raw)
    vault = os.environ.get("CLAUDE_PROJECT_DIR") or hook.get("cwd") or os.getcwd()
    transcript = hook.get("transcript_path")
    session = hook.get("session_id")
    if not transcript or not session or not os.path.exists(transcript):
        return

    state_path = os.path.join(vault, STATE_FILE)
    state = {}
    if os.path.exists(state_path):
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
    last = state.get(session)

    turns = load_turns(transcript)
    # 返事が終わっていない最後のやり取りは、Stop（返事の完了）のときだけ書く
    if hook.get("hook_event_name") != "Stop" and turns:
        turns = turns[:-1]

    written = []
    for turn in turns:
        if not any(isinstance(r, str) for r in turn["replies"]) or (last and turn["ts"] <= last):
            continue
        day = parse_ts(turn["ts"]).astimezone(JST)
        path = append_to_note(vault, day, format_turn(turn))
        if path not in written:
            written.append(path)
        last = turn["ts"]

    if not written:
        return
    state[session] = last
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    push(vault, written + [state_path])


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # 記録に失敗しても、会話は止めない
