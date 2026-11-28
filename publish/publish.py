# -*- coding: utf-8 -*-
"""GitHub Actionsから定期的に走る投稿スクリプト

plan.json の予定を見て、まだ出していないものを投稿する。
画像と動画はこのリポジトリのraw URLをMetaに渡すだけなので、実行時のアップロードは無い。

GitHubのスケジュール実行は数時間遅れることがある（実測で9〜11時間遅れ、1日飛んだこともある）。
そのため2時間おきに起動し、**日本時間20時以降になってから**その日の分を出す。
前の日までの取りこぼしは、見つけ次第すぐ出す。
投稿済みの記録は publish/posted.json に残し、ワークフローがコミットして戻す。

環境変数：META_ACCESS_TOKEN / INSTAGRAM_ACCOUNT_ID（GitHubのSecrets）
引数 --dry-run でコンテナ作成まで（公開しない）／--date=YYYY-MM-DD で日付を指定
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

JST = timezone(timedelta(hours=9))
API = "https://graph.facebook.com/v21.0"
ROOT = Path(__file__).resolve().parent.parent
PLAN = json.loads((ROOT / "plan.json").read_text(encoding="utf-8"))
STATE = Path(__file__).resolve().parent / "posted.json"
TOKEN = os.environ["META_ACCESS_TOKEN"]
IG = os.environ["INSTAGRAM_ACCOUNT_ID"]
DRY = "--dry-run" in sys.argv
_d = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--date=")]
FORCE_DATE = _d[0] if _d else None

POST_HOUR = 20       # この時刻（JST）以降にその日の分を出す
CATCH_UP_DAYS = 5    # 何日前の取りこぼしまで拾うか


def call(method, path, **params):
    """一時的な通信エラーで落ちないように再試行する"""
    params["access_token"] = TOKEN
    last = None
    for attempt in range(5):
        try:
            if method == "GET":
                r = requests.get(f"{API}/{path}", params=params, timeout=90)
            else:
                r = requests.post(f"{API}/{path}", data=params, timeout=180)
            if r.status_code == 200:
                return r.json()
            body = r.text[:300]
            if 400 <= r.status_code < 500 and "rate limit" not in body.lower():
                raise RuntimeError(f"{path}: {r.status_code} {body}")
            last = RuntimeError(f"{path}: {r.status_code} {body}")
        except requests.RequestException as e:
            last = e
        wait = 5 * (attempt + 1)
        print(f"  再試行します（{attempt + 1}回目／{wait}秒待機）: {last}")
        time.sleep(wait)
    raise last


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def already_posted_today(today):
    d = call("GET", f"{IG}/media", fields="timestamp", limit=3)
    for m in d.get("data", []):
        ts = datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00"))
        if ts.astimezone(JST).date() == today:
            return True
    return False


def url_of(path):
    return PLAN["repo_raw"].rstrip("/") + "/" + path.lstrip("/")


def wait_finished(cid, tries=40):
    for _ in range(tries):
        st = call("GET", cid, fields="status_code")
        code = st.get("status_code")
        if code == "FINISHED":
            return
        if code == "ERROR":
            raise RuntimeError(f"コンテナがエラーになりました: {st}")
        time.sleep(6)
    raise RuntimeError("処理が終わりませんでした")


def publish_carousel(item):
    children = []
    for p in item["images"]:
        d = call("POST", f"{IG}/media", image_url=url_of(p), is_carousel_item="true")
        children.append(d["id"])
    print(f"  画像コンテナ {len(children)}件")
    car = call("POST", f"{IG}/media", media_type="CAROUSEL",
               children=",".join(children), caption=item["caption"])
    wait_finished(car["id"])
    return car["id"]


def publish_reel(item):
    cont = call("POST", f"{IG}/media", media_type="REELS",
                video_url=url_of(item["video"]), cover_url=url_of(item["cover"]),
                caption=item["caption"], share_to_feed="false", audio_name="withWine")
    print("  動画の処理を待ちます")
    wait_finished(cont["id"])
    return cont["id"]


def pick(now, state):
    """出すべき予定を1件選ぶ。古い取りこぼしを先に拾う"""
    today = now.date()
    oldest = today - timedelta(days=CATCH_UP_DAYS)
    for item in sorted(PLAN["items"], key=lambda x: x["date"]):
        d = datetime.fromisoformat(item["date"]).date()
        if item["date"] in state or d > today or d < oldest:
            continue
        if d == today and now.hour < POST_HOUR:
            print(f"{item['date']} の予定はあるが、まだ{POST_HOUR}時前（現在{now.hour}時）なので待ちます")
            return None
        return item
    return None


def main():
    now = datetime.now(JST)
    if FORCE_DATE:
        now = datetime.fromisoformat(FORCE_DATE).replace(hour=21, tzinfo=JST)
        print(f"（指定された日付 {now.date()} で動かします）")
    state = load_state()
    item = pick(now, state)
    if not item:
        print(f"{now.date()} {now.hour}時：出すものはありません")
        return 0
    print(f"{item['date']} {item['kind']} {item['folder']}")
    if already_posted_today(now.date()):
        print("今日すでに投稿があるので見送ります（1日1本まで）")
        return 0

    cid = publish_carousel(item) if item["kind"] == "carousel" else publish_reel(item)
    if DRY:
        print(f"--dry-run のため公開していません（creation_id={cid}）")
        return 0
    res = call("POST", f"{IG}/media_publish", creation_id=cid)
    link = call("GET", res["id"], fields="permalink")
    url = link.get("permalink")
    print("投稿しました:", url)
    state[item["date"]] = {"posted_at": now.isoformat(timespec="seconds"),
                           "kind": item["kind"], "folder": item["folder"], "url": url}
    save_state(state)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("NG 投稿に失敗しました:", e)
        sys.exit(1)
