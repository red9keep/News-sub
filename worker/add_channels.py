"""채널 찾기 · 등록 (trial 모드 `channels`, 11-13). 웹 화면은 limitGroup · language를 못 넣어서 한국 채널은 여기서 등록한다.

    python worker/add_channels.py --find "하나TV 하나증권"   # Data API로 채널 후보 · 최근 업로드 제목 (유튜브 페이지 요청 없음)
    python worker/add_channels.py                            # NEW 목록을 미리 보기만
    python worker/add_channels.py --add                      # NEW 목록을 Firestore channels에 등록 (같은 이름은 건너뜀)
    python worker/add_channels.py --add-time 16:00 --names "뉴스15,증시인사이트"   # 수집 예약에 시각 더하기 미리 보기
    python worker/add_channels.py --add-time 16:00 --names "…" --add               # 저장 (12-09, 요청 문서 67절)

필드는 TEMPLATE 채널(기존 한국 채널)에서 복사한다: 수집 시각 · 묶음(kr) · 언어(ko) 등. 채널별로 다른 것만 NEW에 적는다.
"""
import argparse
import json

from firebase_admin import firestore

import store
import youtube

TEMPLATE = "SBS Biz 증시인사이트"
# 채널마다 다른 값. 나머지(times · limitGroup · language · enabled …)는 TEMPLATE에서 복사
IB_RULE = ("투자은행 공식 채널이다. 전략가 · 이코노미스트 · 애널리스트가 시장 · 경제 · 금리 · 업종 · 종목 · 자산배분 전망을 말하는 "
           "영상만 keep=true. 경영자 · 창업자 대담, 리더십 · 조직 · 채용 · 경력, 사회공헌, 회사 홍보, 개인 재무 상식은 keep=false")
# 12-10 (요청-투자은행-공식-채널-추가.md, 사용자 결정): 투자은행 공식 채널 셋. 블로그 칼럼 재료, 시황 해설 재료에서는 뺌
# 묶음 ib (세 채널 합 하루 5편) · 하루 두 번(07:20 미국 채널 마지막 회차 · 19:00 한국 채널 회차) · 언어 en
# 3분 이하(발췌 · Shorts)는 받지 않는다 — 골드만삭스 발췌, JP모건 같은 제목 두 번째 편이 모두 Shorts (12-10 피드 확인)
IB = {"limitGroup": "ib", "times": ["07:20", "19:00"], "language": "en", "count": 10, "minSec": 181, "topicRule": IB_RULE}
# 12-23 (사용자 결정): 라이크북 TV — 주식책 오디오북, 주 1편(토요일). 블로그가 대본 원문을 쓴다. 시황 해설 재료에서는 뺌
# 묶음 book (하루 2편) · 하루 한 번 19:00 · 언어 ko · 3분 이하(Shorts)는 받지 않음
# 12-23 같은 날 사용자 결정: 정기 수집은 하지 않는다 — 블로그가 요청할 때만 그 영상 대본을 받아 전달. 그래서 중지(enabled false)로 둔다
BOOK_RULE = "주식 · 투자 · 트레이딩 책을 소개 · 요약 · 낭독하는 영상은 모두 keep=true. 채널 공지 · 광고 · 투자와 무관한 영상만 keep=false"
NEW = [
    {"name": "라이크북 TV", "url": "https://www.youtube.com/channel/UClPMxhjK_shyu0zRbhHlFuw",
     "limitGroup": "book", "times": ["19:00"], "language": "ko", "count": 5, "minSec": 181, "topicRule": BOOK_RULE,
     "enabled": False},
]
# 복사하지 않는 필드 (채널마다 다르거나 수집기가 채우는 것)
NO_COPY = {"name", "url", "playlistId", "lastRunAt", "createdAt", "count", "dayMax", "titleMatch", "required",
           "doneDay", "doneCount", "weekdays"}


def find(query):
    found = youtube._get("search", part="snippet", type="channel", q=query, maxResults=5).get("items", [])
    for it in found:
        cid = it["snippet"]["channelId"]
        ch = (youtube._get("channels", part="snippet,contentDetails", id=cid).get("items") or [{}])[0]
        handle = ch.get("snippet", {}).get("customUrl", "")
        uploads = ch.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
        print(f"\n== {it['snippet']['title']}  {handle}  https://www.youtube.com/channel/{cid}")
        if not uploads:
            continue
        items = youtube._get("playlistItems", part="snippet", playlistId=uploads, maxResults=15).get("items", [])
        for v in items:
            s = v["snippet"]
            print(f"   {s.get('publishedAt', '')[:10]}  {s['title'][:80]}")


def add(apply):
    db = store.init()
    col = db.collection("channels")
    docs = [(d.id, d.to_dict()) for d in col.stream()]
    names = {c.get("name") for _, c in docs}
    tpl = next((c for _, c in docs if c.get("name") == TEMPLATE), None)
    if not tpl:
        raise SystemExit(f"TEMPLATE 채널 '{TEMPLATE}'이 없음")
    base = {k: v for k, v in tpl.items() if k not in NO_COPY}
    print("TEMPLATE에서 복사:", json.dumps(base, ensure_ascii=False, default=str))
    for ch in NEW:
        if not ch["url"]:
            print(f"[건너뜀] {ch['name']}: url이 비어 있음 (--find로 찾아 NEW에 적기)")
            continue
        if ch["name"] in names:
            if ch.get("enabled") is False:   # 이미 있는 채널을 중지로 (12-23 라이크북 TV)
                did = next(i for i, c in docs if c.get("name") == ch["name"])
                print(("[중지] " if apply else "[미리 보기: 중지] ") + ch["name"])
                if apply:
                    col.document(did).update({"enabled": False})
                continue
            print(f"[건너뜀] {ch['name']}: 이미 있음")
            continue
        data = {"enabled": True, **base, **ch}
        print(("[등록] " if apply else "[미리 보기] ") + json.dumps(data, ensure_ascii=False, default=str))
        if apply:
            col.add({**data, "createdAt": firestore.SERVER_TIMESTAMP})


def add_time(at, names, apply):
    """채널 times에 at(HH:MM)을 더한다. names = 이름 일부(쉼표). 한국 채널(limitGroup kr)을 모두 찍고, 고를 채널에 표시."""
    h, m = (int(x) for x in at.split(":"))
    at = f"{h:02d}:{m:02d}"
    parts = [n.strip() for n in names.split(",") if n.strip()]
    col = store.init().collection("channels")
    hit = {p: [] for p in parts}
    for d in col.stream():
        c = d.to_dict() or {}
        name, times = c.get("name", ""), list(c.get("times") or [])
        mine = [p for p in parts if p in name]
        for p in mine:
            hit[p].append(name)
        if c.get("limitGroup") != "kr" and not mine:
            continue
        if not mine:
            print(f"  {name}: {times}")
            continue
        if at in times:
            print(f"* {name}: {times} (이미 있음)")
            continue
        new = sorted(times + [at])
        print(f"{'[저장]' if apply else '[미리 보기]'} {name}: {times} → {new}")
        if apply:
            col.document(d.id).update({"times": new})
    for p, found in hit.items():
        if len(found) != 1:
            print(f"!! '{p}' 에 맞는 채널 {len(found)}개: {found}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--find", default="")
    ap.add_argument("--add", action="store_true")
    ap.add_argument("--add-time", default="", help="HH:MM — --names 채널 times에 더함 (--add면 저장)")
    ap.add_argument("--names", default="")
    a = ap.parse_args()
    if a.add_time:
        add_time(a.add_time, a.names, a.add)
    elif a.find:
        find(a.find)
    else:
        add(a.add)


if __name__ == "__main__":
    main()
