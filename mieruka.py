#!/usr/bin/env python3
"""リレーション未処理の見える化 — 1時間ごとのSlack配信用画像を作る試作。

リレーション（Re:lation）のAPIを「読むだけ」で使い、チーム全体の数字を1枚の画像にします。
リレーションへの書き込みは一切しません（使うのは検索とチケット取得だけ）。

使い方:
  python3 mieruka.py --demo                # 架空の数字で画像だけ作る（API・Slackとも使わない）
  python3 mieruka.py                       # リレーションを読んで画像を作る（Slackには投稿しない）
  python3 mieruka.py --post                # 画像を作り、Slackにも投稿する（社内の了承後に）

設定は環境変数で渡します（README.md を参照）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
HERE = Path(__file__).resolve().parent


def load_env_file(path: Path) -> None:
    """プログラムと同じフォルダの mieruka.env（KEY=値 の行）を読み込む。すでにある環境変数が優先。"""
    if not path.is_file():
        return
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")  # メモ帳の「Unicode」で保存した場合
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp932")  # メモ帳の「ANSI」で保存した場合
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()  # 行の途中のメモは捨てる
        if value.startswith("ここに"):
            value = ""  # ひな形の「ここに書く／ここに貼る」のままなら未設定として扱う
        os.environ.setdefault(key, value)


# 設定ファイル：MIERUKA_ENV で指定がなければ、同じフォルダの次の名前を順に探す
_env_candidates = ([Path(os.environ["MIERUKA_ENV"])] if os.environ.get("MIERUKA_ENV") else
                   [HERE / n for n in ("mieruka-settings.txt", "mieruka-settings.txt.txt", "mieruka.env", "mieruka.env.txt")])
load_env_file(next((c for c in _env_candidates if c.is_file()), _env_candidates[0]))

# ---------------------------------------------------------------- 設定
SUBDOMAIN = os.environ.get("RELATION_SUBDOMAIN", "")
TOKEN = os.environ.get("RELATION_TOKEN", "")
BOX_IDS = [b.strip() for b in os.environ.get("RELATION_BOX_IDS", "").split(",") if b.strip()]
CALL_INTERVAL = float(os.environ.get("RELATION_CALL_INTERVAL", "2.0"))  # 2秒に1回＝1分30回まで
DAY_START_HOUR = int(os.environ.get("MIERUKA_DAY_START_HOUR", "9"))  # 「朝から」の基準時刻
MIN_REPLY_SECONDS = int(os.environ.get("MIERUKA_MIN_REPLY_SECONDS", "60"))  # これより速い送信は自動返信とみなして除く
STATE_PATH = Path(os.environ.get("MIERUKA_STATE", HERE / "state.json"))
FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf",          # Linux（fonts-ipafont-gothic）
    r"C:\Windows\Fonts\meiryo.ttc",                               # Windows
    r"C:\Windows\Fonts\YuGothM.ttc",
    r"C:\Windows\Fonts\msgothic.ttc",
    "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",              # Mac
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
]
FONT_PATH = os.environ.get("MIERUKA_FONT") or next(
    (p for p in FONT_CANDIDATES if Path(p).exists()), FONT_CANDIDATES[0])
MAX_PAGES = int(os.environ.get("MIERUKA_MAX_PAGES", "100"))  # 1検索あたりの上限（100ページ＝5,000件）
MAX_FETCH = int(os.environ.get("MIERUKA_MAX_FETCH", "300"))  # 1回の実行で中身を読むチケットの上限
SLACK_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL = os.environ.get("SLACK_CHANNEL_ID", "")


# ---------------------------------------------------------------- 日時
def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(JST)


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_minutes(minutes: float | None) -> str:
    if minutes is None:
        return "—"
    m = int(round(minutes))
    if m < 60:
        return f"{m}分"
    h, r = divmod(m, 60)
    return f"{h}時間{r}分" if r else f"{h}時間"


# ---------------------------------------------------------------- リレーションAPI（読むだけ）
class Relation:
    """検索（POST .../tickets/search）と取得（GET）だけを使う。書き込み系の呼び出しは持たない。"""

    def __init__(self, subdomain: str, token: str, interval: float):
        import requests  # 実データのときだけ必要

        self.requests = requests
        self.base = f"https://{subdomain}.relationapp.jp/api/v2"
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self.interval = interval
        self._last = 0.0
        self.calls = 0

    def _request(self, method: str, path: str, **kw):
        for attempt in range(5):
            wait = self.interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            if self.calls == 1 or self.calls % 20 == 0:
                print(f"リレーションを読んでいます…（APIの呼び出し {self.calls}回目）", file=sys.stderr, flush=True)
            try:
                r = self.session.request(method, self.base + path, timeout=30, **kw)
            except self.requests.RequestException as e:  # 通信の一時的な失敗は少し待ってやり直す
                print(f"通信エラーのためやり直します: {e}", file=sys.stderr)
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code == 403 and r.headers.get("X-RateLimit-Remaining") == "0":
                reset = r.headers.get("X-RateLimit-Reset")
                try:
                    v = float(reset) if reset else 60.0
                    # 時刻（エポック秒）でも残り秒数でも動くようにする
                    sleep_s = max(1.0, (v - time.time()) if v > 1e9 else v)
                except ValueError:
                    sleep_s = 60.0
                print(f"上限に達したので {sleep_s:.0f} 秒待ちます", file=sys.stderr)
                time.sleep(min(sleep_s, 120))
                continue
            if r.status_code in (500, 503):
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"{method} {path} が繰り返し失敗しました")

    def message_boxes(self) -> list[dict]:
        return self._request("GET", "/message_boxes")

    def search(self, box_id: str, **filters) -> list[dict]:
        """条件に合うチケットを全ページ取る（1ページ50件）。"""
        out, page, seen = [], 1, set()
        while True:
            body = dict(filters, per_page=50, page=page)
            rows = self._request("POST", f"/{box_id}/tickets/search", data=json.dumps(body))
            if not isinstance(rows, list):
                sys.exit(f"検索の返事が想定と違う形でした（{type(rows).__name__}）。止めます。")
            new = [r for r in rows if r.get("ticket_id") not in seen]
            if rows and not new:
                # 同じページが繰り返し返ってくる＝ページ送りが効いていない。無限に読まないよう止める
                print("同じ検索結果が続いたので、この検索はここで打ち切ります", file=sys.stderr, flush=True)
                return out
            seen.update(r.get("ticket_id") for r in new)
            out.extend(new)
            if len(rows) < 50:
                return out
            if page >= MAX_PAGES:
                print(f"検索が{MAX_PAGES}ページを超えたので打ち切ります（件数は実際より少なく出ます）",
                      file=sys.stderr, flush=True)
                return out
            page += 1

    def ticket(self, box_id: str, ticket_id) -> dict:
        return self._request("GET", f"/{box_id}/tickets/{ticket_id}")


# ---------------------------------------------------------------- 1チケットの時刻を要約（本文は保存しない）
def summarize_ticket(t: dict) -> dict:
    msgs = []
    for m in t.get("messages") or []:
        ts = parse_ts(m.get("sent_at"))
        if ts and m.get("action_cd") in ("received", "sent"):
            msgs.append((ts, m["action_cd"]))
    msgs.sort()
    # お客様の「ひと区切り」ごとに、最初の受信 → その後の最初の送信 を組にする
    pairs = []
    waiting_since = last_received = None
    for ts, kind in msgs:
        if kind == "received":
            last_received = ts
            if waiting_since is None:
                waiting_since = ts
        elif kind == "sent" and waiting_since is not None:
            # 最後の受信から MIN_REPLY_SECONDS 未満の送信は自動返信とみなして飛ばす
            if (ts - last_received).total_seconds() >= MIN_REPLY_SECONDS:
                pairs.append([waiting_since.isoformat(), ts.isoformat()])
                waiting_since = None
    return {
        "last_updated_at": t.get("last_updated_at"),
        "status_cd": t.get("status_cd"),
        "pairs": pairs,  # [受信時刻, 最初の返信時刻]
        "waiting_since": waiting_since.isoformat() if waiting_since else None,  # 未返信のお客様の最初の受信時刻
    }


# ---------------------------------------------------------------- 状態ファイル
def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"tickets": {}, "snapshots": []}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------- 実データで数える
def collect(now: datetime) -> dict:
    if not (SUBDOMAIN and TOKEN):
        sys.exit("RELATION_SUBDOMAIN と RELATION_TOKEN を設定してください（--demo なら不要）")
    api = Relation(SUBDOMAIN, TOKEN, CALL_INTERVAL)
    boxes = BOX_IDS or [str(b["message_box_id"]) for b in api.message_boxes()]
    state = load_state()
    cache: dict = state["tickets"]
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)

    open_count = ongoing_count = closed_today = 0
    still_open: set[str] = set()  # いま未対応・保留のチケット（待ち時間はこの中だけで見る）
    fetched = 0
    skipped: set[str] = set()
    for box in boxes:
        print(f"受信箱 {box} の件数を数えています…", file=sys.stderr, flush=True)
        rows_open = api.search(box, status_cds=["open"])
        rows_ongoing = api.search(box, status_cds=["ongoing"])
        open_count += len(rows_open)
        ongoing_count += len(rows_ongoing)
        still_open |= {f"{box}:{r['ticket_id']}" for r in rows_open + rows_ongoing}
        # 完了日時はAPIにないので「今日更新された完了チケット」で近似する
        closed_today += len(api.search(box, status_cds=["closed"], last_updated_since=iso_utc(today0)))
        # 今日更新されたチケットのうち、前回から変わったものだけ中身を読む
        updated = api.search(box, status_cds=["open", "ongoing", "closed"], last_updated_since=iso_utc(today0))
        print(f"受信箱 {box}：今日更新されたチケット {len(updated)}件の返信時刻を読みます…", file=sys.stderr, flush=True)
        for row in updated:
            key = f"{box}:{row['ticket_id']}"
            if cache.get(key, {}).get("last_updated_at") == row.get("last_updated_at"):
                continue
            if fetched >= MAX_FETCH:
                if not skipped:
                    print(f"中身を読むのは1回{MAX_FETCH}件までにしています。残りは次の回に読みます",
                          file=sys.stderr, flush=True)
                skipped.add(key)  # 古い中身のまま数えないよう、今回の集計からは外す
                continue
            fetched += 1
            cache[key] = summarize_ticket(api.ticket(box, row["ticket_id"]))
            cache[key]["status_cd"] = row.get("status_cd")

    # 今日の初回返信までの時間（今日届いて今日返したもの）
    reply_minutes, oldest_wait = [], None
    for key, v in cache.items():
        if key in skipped:
            continue
        for rec, rep in v.get("pairs", []):
            r0, r1 = datetime.fromisoformat(rec), datetime.fromisoformat(rep)
            if r0 >= today0:
                reply_minutes.append((r1 - r0).total_seconds() / 60)
        ws = v.get("waiting_since")
        if ws and key in still_open:
            w0 = datetime.fromisoformat(ws)
            if w0 >= today0:
                mins = (now - w0).total_seconds() / 60
                oldest_wait = mins if oldest_wait is None else max(oldest_wait, mins)

    # 古いキャッシュ（7日より前に更新）は捨てる
    cutoff = now - timedelta(days=7)
    for k in [k for k, v in cache.items()
              if not v.get("last_updated_at") or parse_ts(v["last_updated_at"]) < cutoff]:
        del cache[k]

    metrics = {
        "at": now.isoformat(),
        "open": open_count,
        "ongoing": ongoing_count,
        "closed_today": closed_today,
        "avg_reply_min": sum(reply_minutes) / len(reply_minutes) if reply_minutes else None,
        "replies_today": len(reply_minutes),
        "oldest_wait_min": oldest_wait,
        "api_calls": api.calls,
    }
    state["snapshots"] = [s for s in state["snapshots"] if s["at"] >= (now - timedelta(days=8)).isoformat()]
    state["snapshots"].append(metrics)
    save_state(state)
    return with_comparisons(metrics, state["snapshots"][:-1], now)  # 今回の値とは比べない


def with_comparisons(m: dict, snaps: list[dict], now: datetime) -> dict:
    """朝の基準時刻の値・昨日の同じ時刻の値を探して添える。"""
    def nearest(target: datetime, tol_min: int = 40):
        best = None
        for s in snaps:
            d = abs((datetime.fromisoformat(s["at"]) - target).total_seconds()) / 60
            if d <= tol_min and (best is None or d < best[0]):
                best = (d, s)
        return best[1] if best else None

    base_time = now.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    morning = nearest(base_time) if now > base_time else None
    # 前日がない日（月曜など）は、さかのぼって一番近い日の同じ時刻と比べる
    yesterday, back = None, 0
    for back in range(1, 5):
        yesterday = nearest(now - timedelta(days=back))
        if yesterday:
            break
    m = dict(m)
    m["prev_label"] = "昨日の同じ時刻" if back == 1 else "前の営業日の同じ時刻"
    m["open_morning"] = morning["open"] if morning else None
    m["avg_reply_yesterday"] = yesterday.get("avg_reply_min") if yesterday else None
    m["closed_yesterday"] = yesterday.get("closed_today") if yesterday else None
    return m


def demo_metrics(now: datetime) -> dict:
    return {
        "at": now.isoformat(), "open": 128, "ongoing": 1112, "closed_today": 214,
        "avg_reply_min": 38, "replies_today": 176, "oldest_wait_min": 110, "api_calls": 0,
        "open_morning": 170, "avg_reply_yesterday": 52, "closed_yesterday": 190, "prev_label": "昨日の同じ時刻",
    }


# ---------------------------------------------------------------- ひと言（チームの数字だけ、責めない）
def cheer(m: dict) -> str:
    a, y = m.get("avg_reply_min"), m.get("avg_reply_yesterday")
    if a is not None and y is not None and a < y - 1:
        prev = "昨日" if m.get("prev_label", "").startswith("昨日") else "前の営業日"
        return f"今日の返信は{prev}より{int(round(y - a))}分速いペースです。"
    c, cy = m.get("closed_today"), m.get("closed_yesterday")
    if c is not None and cy is not None and c > cy:
        return f"今日はもう{m.get('prev_label', '昨日の同じ時刻')}より{c - cy}件多く片付いています。"
    if m.get("open_morning") is not None and m["open"] < m["open_morning"]:
        return f"朝から未対応が{m['open_morning'] - m['open']}件減りました。"
    return "今日もおつかれさまです。この調子でいきましょう。"


# ---------------------------------------------------------------- 画像
def render(m: dict, path: Path, demo: bool) -> Path:
    from PIL import Image, ImageDraw, ImageFont

    W, H, S = 900, 640, 1  # 横長1枚。Slackのプレビューで読める大きさ
    img = Image.new("RGB", (W, H), "#ffffff")
    d = ImageDraw.Draw(img)
    f = lambda size: ImageFont.truetype(FONT_PATH, size)  # noqa: E731
    ink, quiet, line, accent = "#1f2328", "#5b6470", "#d9dee4", "#2f6fdb"

    at = datetime.fromisoformat(m["at"])
    d.rectangle([0, 0, W, 8], fill=accent)
    d.text((40, 32), "リレーション　チーム全体の状況", font=f(30), fill=ink)
    d.text((40, 76), f"{at.month:02d}月{at.day:02d}日 {at:%H:%M} 時点 · 1時間ごとに自動でお知らせ", font=f(18), fill=quiet)
    if demo:
        d.text((W - 40, 40), "架空の数字（見本）", font=f(18), fill="#b5470b", anchor="ra")

    def sub_cmp(now_v, base_v, unit, label, better_lower):
        if now_v is None or base_v is None:
            return ""
        diff = now_v - base_v
        if abs(diff) < 1:
            return f"{label}と同じ"
        word = ("減" if diff < 0 else "増") if unit == "件" else ("速い" if diff < 0 else "遅い")
        if unit == "件":
            return f"{label}より{abs(int(round(diff)))}件{word}"
        return f"{label}は{fmt_minutes(base_v)}"

    tiles = [
        ("残りの未対応（保留を除く）", f"{m['open']:,}件",
         sub_cmp(m["open"], m.get("open_morning"), "件", f"朝{DAY_START_HOUR}時", True)),
        ("最初の返信まで（今日の平均）", fmt_minutes(m.get("avg_reply_min")),
         sub_cmp(m.get("avg_reply_min"), m.get("avg_reply_yesterday"), "分", m.get("prev_label", "昨日の同じ時刻"), True)),
        ("今日届いた分で一番長い待ち", fmt_minutes(m.get("oldest_wait_min")), "まだ返信していないもののうち"),
        ("今日片付けた件数", f"{m['closed_today']:,}件",
         (f"{m.get('prev_label', '昨日の同じ時刻')}は{m['closed_yesterday']:,}件" if m.get("closed_yesterday") is not None else "")),
    ]
    tw, th, gx, gy, x0, y0 = 400, 170, 20, 20, 40, 130
    for i, (label, value, sub) in enumerate(tiles):
        x = x0 + (i % 2) * (tw + gx)
        y = y0 + (i // 2) * (th + gy)
        d.rounded_rectangle([x, y, x + tw, y + th], radius=14, outline=line, width=2)
        d.text((x + 24, y + 22), label, font=f(19), fill=quiet)
        d.text((x + 24, y + 58), value, font=f(48), fill=ink)
        if sub:
            d.text((x + 24, y + 128), sub, font=f(17), fill=quiet)

    cy = y0 + 2 * (th + gy) + 6
    d.rounded_rectangle([40, cy, W - 40, cy + 64], radius=14, fill="#eef4fd")
    d.text((64, cy + 18), cheer(m), font=f(22), fill=ink)
    d.text((40, H - 36), f"保留 {m['ongoing']:,}件は別に管理者向けボードで見ます · リレーションのAPIを読むだけで集計（書き込みなし）",
           font=f(14), fill=quiet)
    img.save(path)
    return path


# ---------------------------------------------------------------- Slack投稿（--post のときだけ）
def post_to_slack(png: Path, m: dict) -> None:
    import requests

    if not (SLACK_TOKEN and SLACK_CHANNEL):
        sys.exit("SLACK_BOT_TOKEN と SLACK_CHANNEL_ID を設定してください")
    h = {"Authorization": f"Bearer {SLACK_TOKEN}"}
    size = png.stat().st_size
    r = requests.post("https://slack.com/api/files.getUploadURLExternal", headers=h,
                      data={"filename": png.name, "length": size}, timeout=30).json()
    if not r.get("ok"):
        sys.exit(f"Slackの準備に失敗: {r.get('error')}")
    with png.open("rb") as fh:
        requests.post(r["upload_url"], files={"file": (png.name, fh, "image/png")}, timeout=60).raise_for_status()
    at = datetime.fromisoformat(m["at"])
    done = requests.post("https://slack.com/api/files.completeUploadExternal", headers=h, json={
        "files": [{"id": r["file_id"], "title": f"チーム全体の状況 {at:%H:%M}"}],
        "channel_id": SLACK_CHANNEL,
        "initial_comment": f"{at:%H:%M} 時点の状況です。{cheer(m)}",
    }, timeout=30).json()
    if not done.get("ok"):
        sys.exit(f"Slackへの投稿に失敗: {done.get('error')}")


# ---------------------------------------------------------------- 入口
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--demo", action="store_true", help="架空の数字で画像だけ作る")
    p.add_argument("--post", action="store_true", help="作った画像をSlackに投稿する")
    p.add_argument("--out", default=str(HERE / "mieruka.png"), help="画像の保存先")
    a = p.parse_args()
    if a.demo and a.post:
        sys.exit("見本（--demo）はSlackに投稿しません")

    now = datetime.now(JST)
    m = demo_metrics(now.replace(hour=14, minute=0, second=0, microsecond=0)) if a.demo else collect(now)
    png = render(m, Path(a.out), a.demo)
    print(f"画像を作りました: {png}  （APIの呼び出し {m['api_calls']}回）")
    if a.post:
        post_to_slack(png, m)
        print("Slackに投稿しました")


if __name__ == "__main__":
    main()
