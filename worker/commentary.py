"""알파스코프 시황 해설 (11-16, News-doc 요청-알파스코프-시황-해설.md).

하루 두 편. 그 편 시간대에 받은 방송 요약(summaries) + 블로그 묶음 파일(briefing)을 재료로
'이어 쓰는 시황 기사'(17 ~ 22절, format "story") 한 편을 쓰고, Firestore columns/{날짜}-{am|pm}에 칸으로 나눠 저장한다.
블로그는 status가 ready인 것만 발행한다. 옛 틀(facts · views, 오름 · 내림 시각 따로)은 11-19에 버림 (18절 Q19).

    am  아침 편: 미국 마감 해설 + 오늘 한국장 관전 포인트. 재료 = 전날 17:40 ~ 당일 08:30, 마감 08:30
    pm  저녁 편: 한국 마감 해설 + 오늘 밤 미국장 관전 포인트. 재료 = 당일 08:30 ~ (올림 17:40 전 영상), 마감 18:00 (78절, 12-16)
        장 전 방송(올림 09:00 전 · 아침 프로그램)은 저녁 편 재료에서 뺀다 (79절, pm_material)

무엇이 중요한지(변수 후보 순위 · 글의 무게)는 AI가 아니라 여기서 먼저 정한다 (driver_candidates · day_shape).

    python worker/commentary.py --slot am                 # 예약 실행 (이미 있으면 그냥 끝냄)
    python worker/commentary.py --slot pm --date 2026-11-16 --dry   # 지난 편 시험, 저장 안 함 (--story도 같음)
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta

import requests

import config
import hedge_check
import llm
import number_style
import private

BRIEFING_URL = "https://raw.githubusercontent.com/red6keep-droid/alphascope/gh-pages/briefing/{key}.json"

# 편별 재료 시간대 · 마감 (KST). start는 (며칠 전, 시, 분)
SLOTS = {
    # 67절 (12-09): 저녁 2차 20:30 → 18:30, 마감 20:40 → 18:40. 아침 편 재료도 18:40부터 (그 사이 한국 저녁 방송이 빠지지 않게)
    # 78절 (12-16): 저녁 2차 18:30 → 17:50, 마감 18:40 → 18:00. 재료는 올림 17:40 전 영상(PM_CUT), 아침 편은 전날 17:40부터
    "am": {"start": (-1, 17, 40), "end": (0, 8, 30), "market": "US", "next": "KR"},
    "pm": {"start": (0, 8, 30), "end": (0, 18, 0), "market": "KR", "next": "US"},
}
# 78절 Q78-1 · Q78-2: 저녁 편 재료 = 올림(publishedAt) 17:40 전 영상. 증시인사이트(18:00) 등 그 뒤 영상은 다음 날 아침 편.
# 요약 저장(createdAt)은 2차 실행(17:50) 때까지 받은 것을 다 읽고 올림 시각으로 자른다 (17:3x 수집 회차가 17:40을 조금 넘겨도 들게).
# 아침 편은 전날 17:40부터 받은 요약에서, 전날 저녁 편이 읽을 수 있었던 것(저장 18:00 전 · 올림 17:40 전)을 뺀다 — 구멍 · 겹침 없음
PM_CUT = (17, 40)
# 79절 (12-16): 저녁 편 재료에서 장 전 방송을 뺀다. 올림이 그날 09:00 전이면 채널 상관없이,
# 아침 프로그램(KB증권 모닝미팅 · 하나증권 모닝브리프 · 삼성증권 모닝브리핑 · 한국투자증권 핫리포트)은 올림 시각과 상관없이.
# 수집 · 요약은 그대로 (아침 편 · 리포트 · 칼럼 · 종목 페이지가 씀). 채널 이름 + 제목에서 찾는다 (삼성증권 마감브리핑은 남음)
PM_OPEN = (9, 0)
MORNING_SHOW = re.compile(r"모닝\s*(?:미팅|브리프|브리핑)|핫\s*리포트|morning\s*(?:meeting|brief)", re.I)
MAX_MATERIAL_CHARS = 60_000
# 마감 몇 분 전부터 쓸 수 있는지 (am 08:00 · pm 20:20부터). 11-20: 몇 시간 늦게 돈 예비 cron이 slot auto로
# 다른 편을 미리 써 버림 (아침 편 04:35 = 미국 마감 전, 저녁 편 12:58 = 한국 마감 전) → 이보다 이르면 쓰지 않는다
WRITE_OPEN_MIN = {"am": 30, "pm": 20}
# 저녁 편 1차 · 2차 (31 · 32절, 11-20): 1차는 16:40에 써서 16:55까지 저장 (블로그 17:00 발행),
# 2차는 20:30에 저녁 방송을 보태 같은 문서를 rev 올려 다시 씀 (블로그 21:00이 rev가 오르면 고쳐 씀).
# 67절 (12-09): 2차 18:30 (마감 18:40, 18:20부터 씀). 블로그 안전망은 19:00
# 78절 (12-16): 2차 17:50 (마감 18:00, 17:40부터 씀). 블로그 안전망은 18:20
PM1_END = (0, 16, 55)
PM1_BRIEFING_WAIT = (16, 50)   # 35절 Q33: 1차 때 묶음이 없으면 이 시각까지 기다리며 다시 본다
BRIEFING_POLL_SEC = 150
# 아침 편 1차 · 2차 (43 · 44절 Q40, 11-25): 11-24 아침 편이 08:11 ~ 08:27 Gemini 혼잡으로 통째로 빠짐 → 쓸 기회를 한 번 더.
# 1차는 07:10에 써서 07:40까지 저장 (묶음은 06:42 ~ 07:07에 올라옴), 2차는 08:10에 당잠사 07:35 회차를 보태 다시 씀.
# 2차가 안 되면 1차 글이 그대로 남는다 (run의 '이미 있는 ready 글을 그대로 둠')
AM1_END = (0, 7, 40)
AM1_BRIEFING_WAIT = (7, 25)
ROUND1 = {"am": (AM1_END, AM1_BRIEFING_WAIT), "pm": (PM1_END, PM1_BRIEFING_WAIT)}
# 정시 실행 시각 (cron-trigger COMMENTARY 표와 같게). 61절 다시 쓰기 한도 셈 · 기한에 쓴다
RUN_TIMES = {("am", 1): (7, 10), ("am", 2): (8, 10), ("pm", 1): (16, 40), ("pm", 2): (17, 50)}
# 61절 다시 쓰기 (12-04): Hydrogen 하루(17:00 ~ 17:00) 키마다 20회에서 정시 실행 상한 · 받아쓰기 예비 몫을 늘 남긴다
HYDROGEN_DAY = 20
RETRY_RESERVE = 3   # 받아쓰기 예비(4-hydrogen) · 손 시험 몫
RETRY_MIN = 2       # 이만큼 남은 키만 쓴다 (글 1 + 고쳐 쓰기 1)
RETRY_MAX = 5
RETRY_NEED_MIN = 8  # 다시 쓰기를 시작하려면 끝내야 하는 시각까지 이만큼 남아야 한다
# 83절 Q83-2: 저녁 1차가 빠진 날 17:15 바퀴(round 1)의 Hydrogen 몫, 키마다. 17:00에 새 하루가 막 시작돼 61절 셈으로는 0
# (20 − 남은 정시 실행 17 − 예비 3) → 예비 3에서 글 1 + 고쳐 쓰기 1을 떼어 준다 (정시 상한 17 + 2 = 19 ≤ 20)
RETRY_R1_HYDROGEN = 2
# 81절: 다시 쓰기의 3.6 Flash 시황 몫, 키마다 하루(17:00 ~) 이만큼까지 (정시 실행 예비 3 × 4번 = 12). 실행마다는 STORY_FALLBACK_BUDGET
STORY_FB_DAY = 12
# 다시 쓰기를 할 수 있는 때 (시작, 끝내야 하는 시각). 정시 실행 뒤 · 다시 쓰기 실행 (61 · 81절, cron-trigger COMMENTARY 표)
# 81절 (12-18): 혼잡한 날 바퀴 = 아침 08:50 · 09:10 · 09:30 · 09:50 (10:00까지), 저녁 1차 뒤 17:15 (2차 전),
#   저녁 2차 뒤 18:10 ~ 20:30 20분마다. 12:20은 그대로 (지난 편)
RETRY_WINDOWS = [((7, 0), (7, 55)), ((8, 0), (8, 40)), ((8, 40), (10, 5)), ((12, 0), (13, 0)),
                 ((16, 30), (17, 0)), ((17, 5), (17, 38)), ((17, 40), (18, 8)), ((18, 8), (20, 50))]
# 81절 Q81-3: 블로그가 낸 편 목록 (gh-pages). 사람이 손으로 낸 편은 columns가 skip이어도 다시 쓰지 않는다
PUBLISHED_URL = "https://raw.githubusercontent.com/red6keep-droid/alphascope/gh-pages/commentary/published.json"
HAND_PUBLISHED = {"2026-12-18-pm"}   # 81절: 블로그가 19:02에 손으로 냄 (목록 파일이 생기기 전)


def pm_round(now):
    """저녁 편 몇 차인가. 17:30 전이면 1차 (1차 마감 16:55 · 2차는 17:40부터 씀, 78절)."""
    return 1 if (now.hour, now.minute) < (17, 30) else 2


def am_round(now):
    """아침 편 몇 차인가. 07:50 전이면 1차 (1차 마감 07:40 · 2차는 08:00부터 씀)."""
    return 1 if (now.hour, now.minute) < (7, 50) else 2


class Skip(Exception):
    """이 편은 쓰지 않는다. reason은 columns.reason에 그대로 들어간다."""


# ---------- 시간 ----------

def window(day, slot):
    """(재료 시작, 재료 끝 = 작성 마감) KST datetime."""
    base = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=config.KST)

    def at(t):
        d, h, m = t
        return base + timedelta(days=d, hours=h, minutes=m)
    s = SLOTS[slot]
    return at(s["start"]), at(s["end"])


def points_title(day, slot):
    """관전 포인트 칸 제목. 다음 장이 주말이면 '다음 주 관전 포인트'."""
    wd = datetime.strptime(day, "%Y-%m-%d").weekday()   # 월 0 ~ 일 6
    if slot == "am":   # 오늘 한국장
        return "다음 주 관전 포인트" if wd >= 5 else "오늘 한국장 관전 포인트"
    return "다음 주 관전 포인트" if wd >= 5 else "오늘 밤 미국장 관전 포인트"


# ---------- 재료 ----------

def load_summaries(start, end):
    """그 편 시간대에 받은(요약이 저장된) 영상. createdAt 범위 쿼리 하나."""
    import store
    from google.cloud.firestore_v1.base_query import FieldFilter
    q = (store.init().collection("summaries")
         .where(filter=FieldFilter("createdAt", ">=", start))
         .where(filter=FieldFilter("createdAt", "<", end)))
    items = []
    for d in q.stream():
        r = d.to_dict() or {}
        if r.get("group") in config.COMMENTARY_EXCLUDE_GROUPS:   # 12-10: 투자은행 채널은 블로그 칼럼용만 (시황 재료 아님)
            continue
        r["id"] = d.id
        items.append(r)
    items.sort(key=lambda r: r.get("createdAt") or start)
    return items


def published(it):
    """요약의 영상 올림 시각 (KST datetime). 없거나 읽을 수 없으면 None."""
    p = it.get("publishedAt")
    if isinstance(p, datetime):
        return p.astimezone(config.KST)
    try:
        return datetime.fromisoformat(str(p).replace("Z", "+00:00")).astimezone(config.KST)
    except ValueError:
        return None


def morning_show(it):
    """79절: 아침 프로그램 (채널 이름 · 제목에 모닝미팅 · 모닝브리프 · 모닝브리핑 · 핫리포트)."""
    return bool(MORNING_SHOW.search(f"{it.get('channelName') or ''} {it.get('title') or ''}"))


def slot_material(day, slot, items, log=print):
    """편 재료 고르기 (78 · 79절). pm: 올림 09:00 전 · 아침 프로그램 · 올림 17:40 뒤를 뺌.
    am: 전날 저녁 편이 읽을 수 있었던 영상(저장 18:00 전 · 올림 17:40 전)을 뺌. 올림 시각이 없는 요약은 남긴다."""
    base = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=config.KST)
    keep, why = [], Counter()
    if slot == "pm":
        opens = base.replace(hour=PM_OPEN[0], minute=PM_OPEN[1])
        cut = base.replace(hour=PM_CUT[0], minute=PM_CUT[1])
        for it in items:
            p = published(it)
            if p is not None and p < opens:
                why["장 전 올림"] += 1
            elif morning_show(it):
                why["아침 프로그램"] += 1
            elif p is not None and p >= cut:
                why[f"올림 {PM_CUT[0]}:{PM_CUT[1]:02d} 뒤 → 다음 날 아침 편"] += 1
            else:
                keep.append(it)
    else:
        prev = base - timedelta(days=1)
        cut = prev.replace(hour=PM_CUT[0], minute=PM_CUT[1])
        pm_end = window(prev.strftime("%Y-%m-%d"), "pm")[1]
        for it in items:
            p, made = published(it), it.get("createdAt")
            if p is not None and p < cut and made and made < pm_end:
                why["전날 저녁 편 재료"] += 1
            else:
                keep.append(it)
    if why:
        log(f"재료에서 뺌 {len(items) - len(keep)}개: " + " · ".join(f"{k} {n}" for k, n in why.items()))
    return keep


# 70절 Q65: 블로그 주간 묶음 칸. 월요일 아침 묶음에도 붙는다 (kind: week-preview). 평일 틀 글은 이 칸 없이 쓴다
WEEK_KEYS = ("kind", "week", "records", "earnings", "us_last")


def weekday_briefing(b, log=print):
    """평일 틀로 쓸 때: 묶음에서 주간 칸을 뺀다 (글 재료 · 숫자 대조에 주간 숫자가 섞이지 않게)."""
    drop = [k for k in WEEK_KEYS if k in b]
    if not drop:
        return b
    log(f"묶음의 주간 칸 {' · '.join(drop)} → 평일 글이라 빼고 씀")
    return {k: v for k, v in b.items() if k not in WEEK_KEYS}


# 67 · 68절: 저녁 2차는 블로그 news 칸 18:20 판을 읽는다 (옛 판이면 NEWS_WAIT까지 다시 받음)
# 78절: 블로그 news 다시 쓰기가 2차 재료 마감 전(17:30 대)으로 → 17:30 뒤 판이면 새 판, 아니면 17:53까지 다시 받음
NEWS_FRESH = (17, 30)
NEWS_WAIT = (17, 53)
NEWS_POLL_SEC = 60


def news_at(b):
    """묶음 news 칸을 쓴 시각 (KST datetime) 또는 None."""
    try:
        t = datetime.fromisoformat(str((b or {}).get("news_at") or ""))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=config.KST)


def dry_files(key, doc, md, log=print):
    """77절 ①: dry 결과를 DRY_OUT_DIR 폴더에 {key}.json · {key}.md 로도 남긴다 (Actions artifact로 받음). 비우면 안 씀"""
    d = os.environ.get("DRY_OUT_DIR")
    if not d:
        return
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{key}.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, ensure_ascii=False, indent=2, default=str) + "\n")
    if md:
        with open(os.path.join(d, f"{key}.md"), "w", encoding="utf-8") as f:
            f.write(md + "\n")
    log(f"dry 파일: {d}/{key}.json" + (" · .md" if md else ""))


def load_briefing(day, slot, log=print):
    """블로그 묶음 파일. 없음(404) · 깨짐 · 그날 것이 아님이면 None → 방송만으로 쓴다."""
    key = f"{day}-{slot}"
    local = os.environ.get("BRIEFING_DIR")   # 59절: 표본 묶음 시험 (gh-pages에 없는 묶음을 저장소 폴더에서 읽음, dry 전용)
    if local:
        path = os.path.join(local, f"{key}.json")
        if not os.path.exists(path):
            log(f"묶음 파일 없음 ({path}) → 방송만으로")
            return None
        with open(path, encoding="utf-8") as f:
            b = json.load(f)
        log(f"묶음 파일: {path} (표본)")
        return b if b.get("date") == day and b.get("slot") == slot else None
    try:
        r = requests.get(BRIEFING_URL.format(key=key), timeout=15)
    except requests.RequestException as e:
        log(f"묶음 파일 받기 실패 ({e.__class__.__name__}) → 방송만으로")
        return None
    if r.status_code != 200:
        log(f"묶음 파일 없음 (HTTP {r.status_code}) → 방송만으로")
        return None
    try:
        b = r.json()
    except ValueError:
        log("묶음 파일이 JSON이 아님 → 방송만으로")
        return None
    if b.get("date") != day or b.get("slot") != slot:   # 14절 Q18: ahead 묶음은 generated가 이틀 전이라 date만 본다
        log(f"묶음 파일이 그날 것이 아님 (date {b.get('date')}, generated {b.get('generated')}) → 방송만으로")
        return None
    return b


def session_label(day, slot, briefing, plain=False):
    """사실 칸 첫 줄의 장 이름 (Q15). 묶음이 있으면 trade_date, 없으면 직전 평일 (am = 미국장, pm = 한국장).

    장 날짜와 글 날짜 사이에 주말이 끼면(월요일 아침 편 등) '지난 금요일 미국장과 주말 사이 소식'."""
    d = datetime.strptime(day, "%Y-%m-%d")
    td = None
    if briefing and briefing.get("trade_date"):
        try:
            td = datetime.strptime(str(briefing["trade_date"])[:10], "%Y-%m-%d")
        except ValueError:
            td = None
    if td is None:
        td = d - timedelta(days=1) if slot == "am" else d
        while td.weekday() >= 5:
            td -= timedelta(days=1)
    mk = "미국장" if slot == "am" else "한국장"
    wd = "월화수목금토일"[td.weekday()]
    gap = (d - td).days - (1 if slot == "am" else 0)   # 장 날짜 뒤 글 날짜까지 빈 날 수
    if gap >= 1 and not plain:
        return f"지난 {wd}요일({td.month}월 {td.day}일) {mk}과 주말 사이 소식"
    return f"{td.month}월 {td.day}일({wd}) {mk}"


def _pct(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    return f"{'+' if v > 0 else '−' if v < 0 else ''}{abs(v):.2f}%"


def _move(v):
    """등락을 부호 없이 '1.82% 하락' · '0.40% 상승' · '보합' (11-19 블로그: 발행기가 방향 낱말을 ▲▼로 바꾼다)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    return f"{abs(v):.2f}% {'상승' if v > 0 else '하락'}" if round(v, 2) else "보합"


# 본문의 부호 붙은 등락 '−1.82%' · '+0.05%p' → '1.82% 하락' · '0.05%p 상승'. 바로 뒤에 방향 말이 있으면 부호만 뗀다
SIGNED = re.compile(r"(?<![\w\d.,])([+\-−–])\s?(\d[\d,]*(?:\.\d+)?)(%p|%)(\s*)(?=(하락|상승|내림|오름|내렸|올랐|내린|오른|떨어|올라|빠졌|빠진|급락|급등|반등|약세|강세|밀렸|밀린)?)")


def unsign(t):
    def f(m):
        sign, num, unit, sp, after = m.groups()
        if after:
            return f"{num}{unit}{sp}"
        return f"{num}{unit} {'상승' if sign == '+' else '하락'}{sp}"
    t = SIGNED.sub(f, t or "")
    # '하락' · '상승'은 받침이 있다: '1.82% 하락로' → '하락으로'
    return re.sub(r"(%p? (?:하락|상승))(로|가|는|를|와)(?![가-힣])",
                  lambda m: m.group(1) + {"로": "으로", "가": "이", "는": "은", "를": "을", "와": "과"}[m.group(2)], t)


def index_line(label, briefing):
    """묶음 close.indices가 있으면 지수 등락 한 줄 (Q15). 숫자는 묶음 그대로라 AI를 거치지 않는다."""
    xs = [f"{x.get('name')} {_move(x.get('chg_pct'))}" for x in ((briefing or {}).get("close") or {}).get("indices") or []
          if x.get("name") and _pct(x.get("chg_pct"))]
    return f"{label}: {' · '.join(xs)}" if xs else ""


def add_center(by, c, n, ch, it):
    b = by.setdefault(c, {"channels": set(), "moved": set(), "issues": 0, "videos": set(), "topics": Counter()})
    b["channels"].add(ch)
    if it.get("stance") in ("bullish", "bearish"):
        b["moved"].add(ch)
    b["issues"] += 1
    b["videos"].add(n)
    t = str(it.get("topic") or "").strip()
    if t:
        b["topics"][t] += 1


def center_event(items, briefing, market, log=None):
    """그날의 중심 사건 (Q11): 해설 시장(또는 나라 없음) 이슈 중 가장 많은 채널이 방향(오름 · 내림)을 붙여 다룬 큰 분류.

    같으면 그 분류를 다룬 채널 수 → 이슈 수. 방향 없는 이슈만 많은 분류(11-16 시험: 빅테크 CEO 스파이 위협)가
    그날 시장을 움직인 사건(반도체 급락)보다 앞서지 않게 방향 있는 채널을 먼저 본다.
    topic은 자유 문구라 잘 겹치지 않아 큰 분류로 고르고, 그 안에서 많이 나온 topic을 같이 준다."""
    from summarize import CATEGORIES
    by = {}
    for n, s in enumerate(items, 1):   # 종목 범위도 넣는다 (11-16: 반도체 급락이 엔비디아 종목 이슈로만 적힘)
        ch = s.get("channelName") or s.get("channelId") or "?"
        for it in s.get("issues") or []:
            c, country = it.get("category"), (it.get("country") or "").upper()
            if not c or c == "OTHER" or (country and country != market):
                continue
            add_center(by, c, n, ch, it)
    if not by:
        return None
    ranked = sorted(by.items(), key=lambda kv: (len(kv[1]["moved"]), len(kv[1]["channels"]), kv[1]["issues"]), reverse=True)
    if log:
        for c, b in ranked[:5]:
            # log의 둘째 인자부터는 본문(문장 · 주제 · 이름)이다. 공개 로그에는 글자 수만 찍힌다 (private.Report.log, 11-18)
            log(f"  중심 사건 후보 {c}: 방향 채널 {len(b['moved'])} · 채널 {len(b['channels'])} · 이슈 {b['issues']} —",
                ", ".join(t for t, _ in b["topics"].most_common(4)))
    cat, b = ranked[0]
    label = CATEGORIES.get(cat, cat).split(" (")[0]
    move = ""
    close = (briefing or {}).get("close") or {}
    for k, name in (("sectors", "업종"), ("movers", "종목")):
        xs = [x for x in close.get(k) or [] if _pct(x.get("chg_pct"))]
        if xs:
            x = max(xs, key=lambda x: abs(float(x["chg_pct"])))
            move += f" 묶음에서 가장 크게 움직인 {name}: {x.get('name')} {_pct(x['chg_pct'])}."
    return {
        "category": cat, "label": label, "channels": len(b["channels"]), "videos": sorted(b["videos"]),
        "text": (f"{label} — 채널 {len(b['channels'])}곳 · 영상 {', '.join(map(str, sorted(b['videos'])))}에서 다룸. "
                 f"주로 나온 주제: {', '.join(t for t, _ in b['topics'].most_common(3)) or '(없음)'}.{move}"),
    }


WEEKDAY = "월화수목금토일"


def rel_day(us_day, day):
    """미국 날짜 us_day를 한국 독자(그 편 날짜 day에 읽음) 말로: 오늘 밤 · 내일 밤 · 11월 19일(목) 밤."""
    try:
        u = datetime.strptime(us_day, "%Y-%m-%d").date()
        d = datetime.strptime(day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    n = (u - d).days
    return {0: "오늘 밤", 1: "내일 밤"}.get(n, f"{u.month}월 {u.day}일({WEEKDAY[u.weekday()]}) 밤")


def date_words(us_day, day, after_close=False):
    """그 일정에 써도 되는 날짜 말 (14절 1번: 본문 '다음 주 엔비디아 실적' ↔ 실제는 그날 밤)."""
    u = datetime.strptime(us_day, "%Y-%m-%d").date()
    d = datetime.strptime(day, "%Y-%m-%d").date()
    n = (u - d).days
    ok = set()
    if n == 0:
        ok |= {"오늘", "오늘 밤"} | ({"내일"} if after_close else set())
    elif n == 1:
        ok |= {"내일", "내일 밤"} | ({"모레"} if after_close else set())
    elif n == 2:
        ok |= {"모레"}
    wk = u.isocalendar()[1] - d.isocalendar()[1] + 52 * (u.isocalendar()[0] - d.isocalendar()[0])
    ok |= {0: {"이번 주"}, 1: {"다음 주"}}.get(wk, set())
    return ok


DATE_WORDS = ("다음 주", "이번 주", "오늘", "내일", "모레", "다음 달")
KIND_NAME = {"CLAIMS": ("신규 실업수당 청구", ["실업수당"]), "GDP": ("GDP", ["GDP"]), "PCE": ("PCE 물가", ["PCE"]),
             "OPEX": ("옵션 만기", ["옵션 만기"]), "CPI": ("소비자물가(CPI)", ["CPI", "소비자물가"]),
             "PPI": ("생산자물가(PPI)", ["PPI", "생산자물가"]), "FOMC": ("FOMC", ["FOMC", "연준 회의", "금리 결정"]),
             "JOBS": ("고용 보고서", ["고용 보고서", "비농업"]), "NFP": ("고용 보고서", ["고용 보고서", "비농업"]),
             "RETAIL": ("소매판매", ["소매판매"])}


def schedule(day, briefing, names):
    """묶음 calendar → [{name, keys, label, ok}] (파이썬이 날짜 말을 정해 재료로 준다 · 본문 날짜 말을 대조한다)."""
    out = []
    for x in ((briefing or {}).get("calendar") or {}).get("items") or []:
        k, us_day = str(x.get("kind") or "").upper(), x.get("day")
        if not us_day:
            continue
        if k == "EARNINGS":
            sym = str(x.get("symbol") or "").upper()
            nm = sorted(names.get(sym) or [], key=len)
            name, keys = f"{nm[0] if nm else sym} 실적", [sym, *nm]
        elif k in KIND_NAME:
            name, keys = KIND_NAME[k]
        else:
            continue
        try:
            ok = date_words(us_day, day, bool(x.get("after_close")))
        except ValueError:
            continue
        u = datetime.strptime(us_day, "%Y-%m-%d")
        when = f"{name}: 미국 {u.month}월 {u.day}일({WEEKDAY[u.weekday()]}){' 장 마감 뒤' if x.get('after_close') else ''}"
        done = (u.date() - datetime.strptime(day, "%Y-%m-%d").date()).days < 0   # 11-18 시험: 지난밤 장 마감 뒤 엔비디아 실적
        if done:
            ok |= {"오늘", "오늘 새벽", "지난밤"}
            label = (f"{when} — 이미 발표됨 (한국 시각 이 글 전). 지수 마감 뒤라 지수 흐름에는 반영되지 않았다"
                     f", 써도 되는 날짜 말: {' · '.join(sorted(ok))}")
        else:
            label = when + f" — 한국 독자에게는 '{rel_day(us_day, day)}'" + (f", 써도 되는 날짜 말: {' · '.join(sorted(ok))}" if ok else "")
        out.append({"name": name, "keys": [k for k in keys if k], "label": label, "ok": ok, "done": done, "kind": k})
    return out


def point_candidates(items, briefing, next_market, limit_topics=4, day=None):
    """관전 포인트 후보: 묶음 next_session 일정 + 방송에서 많이 나온 주제 (2-2절). AI는 이 중에서만 고른다.

    묶음의 장 시작 줄('… 첫 반응', Q16)은 must → 늘 첫 관전 포인트. 방송 주제는 다음 장 나라(또는 나라 없음) 이슈만."""
    out = []   # [{"text", "time", "must"}]
    for x in ((briefing or {}).get("next_session") or {}).get("items") or []:
        t, w = str(x.get("time") or "").strip(), str(x.get("what") or "").strip()
        kind = x.get("kind")
        must = kind == "open" if kind else "첫 반응" in w   # 14절 Q17: 장 시작 줄은 kind로 알아본다
        if kind == "event" and x.get("us_day") and day:   # 14절 1번: '장 마감 뒤' → '오늘 밤 미국 장 마감 뒤'
            r = rel_day(x["us_day"], day)
            t = f"{r} 미국 {t}".strip() if r else t
        if w:
            out.append({"text": f"{t} {w}" if t else w, "time": t, "what": w, "must": must})
    topics, cats = Counter(), Counter()
    for s in items:
        issues = [it for it in s.get("issues") or []
                  if it.get("scope") in ("market", "sector") and (it.get("country") or "").upper() in ("", next_market)]
        for t in {str(it.get("topic") or "").strip() for it in issues} - {""}:
            topics[t] += 1
        for c in {it.get("category") for it in issues} - {None, "OTHER"}:
            cats[c] += 1
    top = [(t, n) for t, n in topics.most_common(limit_topics) if n >= 2]
    if len(top) < 2:
        from summarize import CATEGORIES
        top += [(CATEGORIES.get(c, c).split(" (")[0], n) for c, n in cats.most_common(limit_topics - len(top)) if n >= 2]
    out += [{"text": f"방송에서 많이 다룬 주제: {t} (영상 {n}개)", "time": "", "what": "", "must": False} for t, n in top]
    return out


def material_text(items, only=None):
    """방송 요약을 번호 붙인 글로. 자막 원문 인용(picks.quote)은 넣지 않는다 (2-3절 4). only = 넣을 영상 번호 (번호는 그대로)"""
    blocks = []
    for n, s in enumerate(items, 1):
        if only is not None and n not in only:
            continue
        at = s.get("createdAt")
        at = at.astimezone(config.KST).strftime("%m-%d %H:%M") if hasattr(at, "astimezone") else ""
        lines = [f"[영상 {n}] {s.get('channelName', '')} · {s.get('titleKo') or s.get('title', '')} · 받은 시각 {at}",
                 f"요약: {s.get('summary', '')}"]
        for it in s.get("issues") or []:
            lines.append(f"- 이슈 [{it.get('category')} · {it.get('scope') or '?'} · {it.get('stance')} · "
                         f"{it.get('country') or '나라 없음'}] {it.get('topic', '')}: {it.get('note', '')}")
            lines += [f"    · {x}" for x in it.get("lines") or []]
        for p in s.get("picks") or []:
            lines.append(f"- 종목 의견: {p.get('name')}({p.get('ticker') or ''}) {p.get('action')} — "
                         f"{p.get('speaker') or '발언자 모름'}: {p.get('reason', '')}")
        for x in s.get("numbers") or []:
            lines.append(f"- 숫자: {x.get('what')} {x.get('value')} {x.get('period') or ''}".rstrip())
        if s.get("speakers"):
            lines.append(f"- 발언자: {', '.join(s['speakers'])}")
        blocks.append("\n".join(lines))
    out, used = [], 0
    for b in blocks:
        if used + len(b) > MAX_MATERIAL_CHARS:
            out.append(f"(뒤 영상 {len(blocks) - len(out)}개는 분량 때문에 뺌)")
            break
        out.append(b)
        used += len(b)
    return "\n\n".join(out)


# ---------- 재료 묶음 (프롬프트 · 검사에 같이 씀) ----------

class Ctx:
    def __init__(self, day, slot, items, briefing, log=None):
        import summarize
        self.day, self.slot, self.items, self.briefing, self.log = day, slot, items, briefing, log
        self.market, self.next = SLOTS[slot]["market"], SLOTS[slot]["next"]
        self.material = material_text(items)
        self.briefing_json = (json.dumps({k: v for k, v in briefing.items() if k != "links"}, ensure_ascii=False)
                              if briefing else "")
        self.label = session_label(day, slot, briefing)
        self.index_line = index_line(session_label(day, slot, briefing, plain=True), briefing)
        self.center = center_event(items, briefing, self.market, log)
        self.candidates = point_candidates(items, briefing, self.next, day=day)
        self.tickers = known_tickers(items, briefing)
        self.schedule = schedule(day, briefing, self.tickers)
        m = re.search(r"주로 나온 주제: ([^.]*)", self.center["text"]) if self.center else None
        self.center_keys = keys_of((m.group(1) if m else "") + " " + (self.center["label"] if self.center else ""))
        for t in unlisted_tickers(items, briefing):   # 11-17 시험: 상장 전 앤트로픽 'ANTH'
            if t in self.tickers:
                del self.tickers[t]
                (log or print)(f"티커 뺌 (상장 전 · 비상장으로 보임): {t}")
        # 날짜 대조: 재료 · 묶음에 나온 'N일'과 재료 기간 앞뒤 날짜
        src = self.material + "\n" + self.briefing_json
        self.days = {int(x) for x in re.findall(r"(?<!\d)(\d{1,2})일", src)}
        self.days |= {int(x) for x in re.findall(r"\d{4}-\d{2}-(\d{2})", src)}
        start, end = window(day, slot)
        self.days |= {(start + timedelta(days=i)).day for i in range(-3, (end - start).days + 2)}
        # 숫자 대조: 방송 요약 + 묶음 숫자 (묶음 숫자는 % · 그냥 수 둘 다로) + 지수 이름 숫자
        self.numbers = summarize.source_numbers(self.material + "\n" + self.briefing_json)
        self.numbers += [(k, float(v)) for v in (500, 2000, 100, 200, 50, 30) for k in ("n",)]
        self.numbers += [(k, abs(v)) for v in _json_numbers(briefing) for k in ("n", "%")]
        # 비위 주장 대조: 채널별 재료 글 · 묶음 news 글
        self.channel_text = {}
        for s in items:
            ch = s.get("channelName") or s.get("channelId") or "?"
            self.channel_text[ch] = self.channel_text.get(ch, "") + json.dumps(
                {k: s.get(k) for k in ("summary", "issues", "picks", "titleKo", "title")}, ensure_ascii=False, default=str)
        self.news_text = json.dumps((briefing or {}).get("news") or [], ensure_ascii=False)


def _json_numbers(x):
    if isinstance(x, bool):
        return []
    if isinstance(x, (int, float)):
        return [float(x)]
    if isinstance(x, dict):
        return [v for y in x.values() for v in _json_numbers(y)]
    if isinstance(x, list):
        return [v for y in x for v in _json_numbers(y)]
    return []


# ---------- 프롬프트 ----------


def _common(ctx):
    start, end = window(ctx.day, ctx.slot)
    what = ("미국 마감 해설 + 오늘 한국장 관전 포인트 (한국 개장 전에 읽힘)" if ctx.slot == "am"
            else "한국 마감 해설 + 오늘 밤 미국장 관전 포인트 (미국 개장 전에 읽힘)")
    if ctx.briefing:
        numbers_rule = " 지수 · 업종 · 종목 등락 숫자는 블로그 데이터를 먼저 쓴다."
        if ctx.briefing.get("close", {}).get("figures"):   # 18절 Q20: pm 외국인 순매수 · 환율 · 금리
            numbers_rule += (" 외국인 순매수 · 환율 · 금리는 블로그 데이터 close.figures 값을 쓴다 (v가 음수면 순매도)."
                             " 그 값의 day가 장 날짜(trade_date)와 다르면 그 날짜를 밝혀 쓴다 ('11월 16일 외국인은 …').")
    else:
        numbers_rule = " 오늘은 블로그 데이터가 없다. 숫자는 방송에 나온 것만 쓴다."
    return dict(when=f"{ctx.day} {'아침' if ctx.slot == 'am' else '저녁'} 편", what=what,
                center=ctx.center["text"] if ctx.center else "(정하지 못함 — 가장 많이 다룬 시장 흐름을 중심으로)",
                numbers_rule=numbers_rule,
                briefing=ctx.briefing_json or "(없음)",
                schedule="\n".join(f"- {e['label']}" for e in ctx.schedule) or "(없음)",
                n=len(ctx.items), span=f"{start:%m-%d %H:%M} ~ {end:%m-%d %H:%M} KST 받음", material=ctx.material)


# ---------- 결과 검사 ----------

def _clean(x):
    return " ".join(str(x or "").split()).strip()


# 원고에 남은 재료 번호 '[영상 39]' · '(영상 25, 26)' (11-17 시험: 근거 끝에 붙고 마침표가 빠짐)
VIDEO_REF = re.compile(r"\s*(\[\s*(영상\s*)?[\d,\s·~-]+\]|[(（]\s*영상\s*[\d,\s·~-]+[)）])")  # '[39]'도 (11-17 두 번째 시험)


def _sent(x):
    """본문에 들어갈 한 문장: 재료 번호를 빼고, 끝에 마침표가 없으면 붙인다."""
    x = _clean(VIDEO_REF.sub("", str(x or "")))
    return x + "." if x and x[-1] not in ".!?。…" else x


def _cut_bytes(s, n):
    b = s.encode("utf-8")
    return s if len(b) <= n else b[:n].decode("utf-8", "ignore").rstrip() + "…"


def _ints(xs):
    out = []
    for x in xs if isinstance(xs, list) else []:
        try:
            out.append(int(str(x).strip("[] 영상번")))
        except ValueError:
            continue
    return out


# 2-3절 3 · 5 + Q14: 독자에게 내보내지 않는 말 (블로그 발행기도 같은 검사를 한다)
FORBIDDEN = re.compile(r"매수|매도|과매수|과매도|추천|목표 진입|D\+\d+|edition|stance|\bA/B\b|유보|테스트 중|"
                       r"강세론|약세론|칼럼|bullish|bearish|"
                       r"투자\s*기회|매력적|담을\s*만|사\s*둘\s*만|놓치면\s*안|유망", re.I)
# Q13: 인물 · 회사의 비위 · 사고 주장. 제목에는 금지, 본문은 채널 2곳 이상 또는 묶음 news에 있을 때만
ALLEGATION = re.compile(r"스캔들|의혹|비리|비위|수사|사임|소송|분식|횡령|배임|(?<!경)기소|사기|소환|조사에 착수|조사하")
ATTRIBUTED = re.compile(r"(전했다|보도했다|밝혔다|말했다|지적했다|주장했다|발표했다|봤다|"
                        r"전했습니다|보도했습니다|밝혔습니다|말했습니다|지적했습니다|주장했습니다|발표했습니다|봤습니다)[.。]?$")
# 말한 사람 없는 판단으로 끝나는 문장 (11-16 시험: '견고하다는 평가다' · '~로 전망된다')
JUDGMENT_END = re.compile(r"(전망된다|전망이다|보인다|예상된다|평가다|평가된다|기대된다|관측된다|분석된다|풀이된다|"
                          r"여겨진다|판단된다|전망이 나온다|전해졌다|알려졌다|나타났다고 한다|"
                          r"전망됩니다|전망입니다|보입니다|예상됩니다|평가입니다|평가됩니다|기대됩니다|관측됩니다|분석됩니다|"
                          r"풀이됩니다|여겨집니다|판단됩니다|전망이 나옵니다|전해졌습니다|알려졌습니다|"
                          # 19절 Q24 (11-17 시험: '…옮겨갔음을 보여준다' · '경계감이 형성되어 있다' · '지속되는 상태다')
                          r"보여준다|보여줍니다|형성되어 있다|형성되어 있습니다|형성돼 있다|형성돼 있습니다|상태다|상태입니다)[.。]?$")
# 말한 사람이 흐린 문장 (11-16 저녁 시험: '전문가들은 … 평가했다')
# 11-17 시험: '외신이 전했다' · '매경TV 뉴스에서 증권가는' · '은행권은'
VAGUE = re.compile(r"(^|\s)(외신|증권가|은행권|월가|시장 관계자|전문가들|전문가들은|시장에서는|시장 참여자들|업계에서는|일각에서는|투자자들은|분석가들은|애널리스트들은)")
SENT_SPLIT = re.compile(r"(?<=[.!?。])\s+")
# 이름 반쪽 (11-17 시험: '블룸버그에서 마크는'). 재료에는 'X Y'로만 나오는데 문장에는 X만
HALF_NAME = re.compile(r"에서\s+([가-힣]{2,4})(?:은|는)\s")
MEDIA = {"블룸버그", "로이터", "폭스", "야후", "월스트리트저널", "파이낸셜타임스", "연합뉴스", "한국경제", "매일경제"}
TITLES = {"이사", "본부장", "대표", "위원", "연구원", "애널리스트", "센터장", "팀장", "장관", "의원", "회장", "부장", "전략가",
          "교수", "총재", "의장", "사장", "부사장", "상무", "전무", "실장", "기자", "앵커", "위원장", "매니저", "수석", "고문"}
# 틀리는 조건이 본문과 이어지는지 볼 때 세지 않는 말
GENERIC = {"시장", "시각", "힘을", "잃는다", "실적", "발표", "확인", "확인되어", "주가", "증시", "기술주", "하락", "상승", "전반",
           "경우", "이후", "가능성", "우려", "전망", "기대", "예상", "투자자", "투자", "이번", "다음", "현재", "추가", "크게", "계속"}
# 이름 뒤에 붙어도 이름의 일부가 아닌 말 (11-17: 재료 '조슈아 발언' → '조슈아 발언은'으로 고쳐 씀)
NOT_NAME = {"발언", "발언자", "의견", "분석", "전망", "주장", "설명", "인터뷰", "출연", "측", "씨", "등", "역시", "또한", "이번",
            "외국인", "기관", "개인", "지수", "주가", "시장", "증시",
            "기업공개", "상장", "실적", "발표", "규제", "업종", "종목", "금리", "잔고", "통계",
            "상승률", "하락률", "등락률", "종가", "선물"}   # 11-19 시험: '코스피(…)가'를 '코스피 상승률'의 반쪽 이름으로 봄
SOFT = "[고쳐 보기만] "   # 고쳐 쓰게 하되, 그래도 남아도 문장은 빼지 않는다


def sentences(text):
    return [s for s in SENT_SPLIT.split(text or "") if s.strip()]


# 12-01 블로그 요청: 10 이하 정수라도 포인트 · 원 · 달러 같은 단위가 붙으면 검사한다 ('3%'는 원래 % 종류라 검사됨).
# '3거래일' · '2곳'처럼 세는 말은 지금처럼 보지 않는다
UNIT_INT = re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:포인트|pt|p(?![A-Za-z])|원|달러|엔|위안|유로|센트|bp|베이시스)")


def small_count(text, kind, v):
    """보지 않는 작은 수인가: 10 이하 정수이고 단위(포인트 · 원 · 달러 …)가 붙지 않음."""
    return (kind == "n" and v <= 10 and v == int(v)
            and int(v) not in {int(x) for x in UNIT_INT.findall(text or "")})


def bad_number(text, have):
    """문장의 숫자 중 재료(방송 요약 · 묶음)에 없는 것. 단위 없는 10 이하 정수(개수 · 순서)는 보지 않는다."""
    import summarize
    for kind, v in summarize._vals(text, hedge_check.KO_NUM, hedge_check.KO_UNIT, skip_dates=True):
        if small_count(text, kind, v):
            continue
        if not any(k == kind and abs(v - s) <= max(abs(s), 1e-9) * 0.02 for k, s in have):
            return f"{v:g}{'%' if kind == '%' else ''}"
    return None


PARTICLE = re.compile(r"(에서|으로|에게|까지|부터|이라는|라는|이다|의|은|는|이|가|을|를|과|와|에|로|도|만)$")
COMMON = {"관련", "대한", "통해", "따라", "있다", "했다", "전했다", "보도", "주장", "가능성", "우려", "논란", "대상", "최근"}


def backing(sent, word, texts):
    """비위 주장 sent를 뒷받침하는 글 수: word와 sent의 고유 낱말 2개 이상이 한 문장에 같이 나온 글.

    낱말만 세면 '의혹'이 다른 일로 두 채널에 나와도 통과한다 (11-16 시험: 엔비디아 칩 유출 의혹)."""
    keys = set()
    for t in re.findall(r"[가-힣A-Za-z][가-힣A-Za-z0-9&]+", sent):
        t = PARTICLE.sub("", t)
        if len(t) >= 2 and t not in COMMON and not ALLEGATION.fullmatch(t):
            keys.add(t)
    n = 0
    for text in texts:
        for x in re.split(r"(?<=[.!?。])\s+|\\n|\n|\", \"", text):
            if word in x and sum(1 for k in keys if k in x) >= 2:
                n += 1
                break
    return n


def half_name(s, ctx):
    """'○○에서 마크는'의 '마크'가 재료에는 '마크 뉴턴'처럼 더 긴 이름으로만 나오면 → (마크, 마크 뉴턴)."""
    src = ctx.material
    for m in HALF_NAME.finditer(s):
        x = m.group(1)
        before = s[:m.start()].split()[-1:] or [""]   # '블룸버그에서'의 '블룸버그' — 채널 · 매체일 때만 (11-17: '속에서 주가가')
        w = before[0]
        if not (re.search(r"[A-Za-z]", w) or w in MEDIA or any(w and (w in ch or ch.split()[0] in w) for ch in ctx.channel_text)):
            continue
        fulls = {f"{x} {y}" for y in re.findall(rf"(?<![가-힣]){re.escape(x)} ([가-힣]{{2,5}})", src)
                 if not any(PARTICLE.sub("", y).endswith(t) for t in TITLES)   # '베센트 재무장관'은 이름 아님
                 and PARTICLE.sub("", y) not in NOT_NAME and y not in NOT_NAME}
        if fulls and not any(f in s for f in fulls):
            return x, sorted(fulls)[0]
    return None


def bad_day(s, ctx):
    """재료 · 묶음 · 재료 기간에 없는 'N일' (11-17 시험: 관전 포인트 '26일 금통위'를 대조할 길이 없었음)."""
    for x in re.findall(r"(?<!\d)(\d{1,2})일", s):
        if int(x) not in ctx.days:
            return f"{x}일"
    return None


def bad_when(s, ctx):
    """일정 표에 있는 일정을 다른 날짜 말로 쓴 것 (14절 1번)."""
    hit = {}   # 이름 → 그 이름의 일정들 (11-18: 실업수당 청구가 11-19 · 11-25 두 번 → 한쪽만 보고 다른 날짜 말을 막았음)
    for e in ctx.schedule:
        if any(k in s for k in e["keys"]):
            hit.setdefault(e["name"], []).append(e)
    for name, es in hit.items():
        ok = set().union(*(e["ok"] for e in es))
        for w in DATE_WORDS:
            if w in s and w not in ok:
                return f"'{name}' 날짜 말 '{w}'가 일정과 다름 ({' / '.join(e['label'] for e in es)})"
    return None


def keys_of(text):
    out = set()
    for t in re.findall(r"[가-힣A-Za-z][가-힣A-Za-z0-9&]+", text):
        t = PARTICLE.sub("", t)
        if len(t) >= 2 and t not in COMMON and t not in GENERIC:
            out.add(t)
    return out


def sentence_problems(s, ctx, title, forbidden=None):
    out = []
    m = (forbidden or FORBIDDEN).search(s)
    if m:
        out.append(f"쓰면 안 되는 말 '{m.group()}'")
    m = ALLEGATION.search(s)
    if m:
        w = m.group()
        if title:
            out.append(f"제목에 '{w}' 같은 말을 넣지 않는다")
        else:
            n = backing(s, w, ctx.channel_text.values())
            if n < 2 and backing(s, w, [ctx.news_text]) == 0:
                out.append(f"'{w}' 주장은 서로 다른 채널 2곳 이상이 다룬 것만 쓴다 (재료에서 {n}곳)")
            elif not ATTRIBUTED.search(s.strip()):
                out.append(f"'{w}' 주장은 '~라고 ○○(채널 · 매체)가 전했다'로 쓴다")
    if not title and JUDGMENT_END.search(s.strip()):
        out.append("말한 사람 없는 판단으로 끝남")
    if not title and VAGUE.search(s):
        out.append("말한 사람이 흐림 ('전문가들' 대신 이름 · 채널)")
    x = bad_number(s, ctx.numbers)
    if x:
        out.append(f"재료에 없는 숫자 {x}")
    x = bad_day(s, ctx)
    if x:
        out.append(f"재료에 없는 날짜 {x}")
    x = bad_when(s, ctx)
    if x:
        out.append(x)
    if not title:
        h = half_name(s, ctx)
        if h:
            out.append(f"이름이 반쪽 ('{h[0]}' → 재료에 나온 '{h[1]}'처럼 전체 이름으로)")
    return out


def known_tickers(items, briefing):
    """재료에 나온 티커 → 알려진 종목 이름들 (picks · 묶음 movers에서). 이름을 모르면 빈 집합."""
    out = {}

    def add(t, name=""):
        t = str(t or "").strip().upper()
        if t:
            out.setdefault(t, set())
            if name:
                out[t].add(" ".join(str(name).split()))
    for s in items:
        for t in s.get("tickers") or []:
            add(t)
        for it in s.get("issues") or []:
            for t in it.get("tickers") or []:
                add(t)
        for p in s.get("picks") or []:
            add(p.get("ticker"), p.get("name"))
    for m in ((briefing or {}).get("close") or {}).get("movers") or []:
        add(m.get("ticker"), m.get("name"))
    return out


UNLISTED_MARK = re.compile(r"^(.+?)\s*\((비상장|상장\s*전|상장\s*예정)\)$")


def unlisted_tickers(items, briefing):
    """재료에 '(비상장)' 표시가 붙은 티커 → 표시를 뗀 티커 (그 자체 · 뗀 것 둘 다).

    요약 지시문은 비상장사를 '회사명(비상장)'으로 적게 한다. 11-17 시험: 재료 'ANTH(비상장)'를 AI가 'ANTH'로 옮겨 씀.
    (IPO 이야기에만 나온 티커를 빼는 방식은 MSFT · ARKK처럼 상장 종목까지 빼서 버림)"""
    movers = {str(m.get("ticker") or "").upper() for m in ((briefing or {}).get("close") or {}).get("movers") or []}
    out = set()
    for s in items:
        ts = list(s.get("tickers") or [])
        for it in s.get("issues") or []:
            ts += it.get("tickers") or []
        for p in s.get("picks") or []:
            ts.append(p.get("ticker"))
            m = UNLISTED_MARK.match(" ".join(str(p.get("name") or "").split()))
            if m and p.get("ticker"):
                ts.append(f"{p.get('ticker')}(비상장)")
        for t in ts:
            m = UNLISTED_MARK.match(str(t or "").strip().upper())
            if m:
                out |= {m.group(0), m.group(1).strip()}
    return out - movers


def mentioned(t, names, text):
    """티커나 그 종목 이름이 글에 실제로 나왔는가 (AI가 본문에 없는 종목까지 tickers에 넣는다, 11-16 시험)."""
    if re.search(rf"(?<![A-Z]){re.escape(t)}(?![A-Z])", text):
        return True
    return any(n and n in text for n in names)


# ---------- 한 편 ----------

# 14절 2번: 한 글 안 같은 지표 두 값 (11-16 저녁: 신용잔고 '20조 원' · '25조 7,729억 원')
INDICATORS = {"신용잔고": ("신용잔고", "신용 잔고", "신용거래융자", "신용거래 융자", "신용융자", "신용 융자"), "마이너스 통장": ("마이너스 통장", "마이너스통장"),
              "예탁금": ("예탁금",), "PBR": ("PBR",), "PER": ("PER",), "VIX": ("VIX",), "환율": ("환율",),
              "국채 금리": ("국채 금리", "국채 10년", "10년물"), "유가": ("유가", "WTI", "브렌트")}
AMOUNT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(조)(?:\s*(\d[\d,]*)\s*억)?|(\d[\d,]*(?:\.\d+)?)\s*(억|%|배|포인트|선|달러|원)")
SCALE = {"조": 1e12, "억": 1e8}


def indicator_values(text):
    """글 → [(지표, 단위 종류, 값, 원문)] — 숫자 바로 앞 25자 안에 가장 가까이 나온 지표."""
    out = []
    for m in AMOUNT.finditer(text):
        if m.group(2):
            v = float(m.group(1).replace(",", "")) * 1e12 + float((m.group(3) or "0").replace(",", "")) * 1e8
            kind = "amt"
        else:
            v, u = float(m.group(4).replace(",", "")), m.group(5)
            kind = "amt" if u in ("억", "달러", "원") else u
            v *= SCALE.get(u, 1)
        before = text[max(0, m.start() - 25):m.start()]
        best = None
        for name, words in INDICATORS.items():
            for w in words:
                i = before.rfind(w)
                if i >= 0 and (best is None or i > best[1]):
                    best = (name, i)
        if best:
            out.append((best[0], kind, v, m.group(0)))
    return out


def resolve_conflicts(facts, views, ctx, log, protect=True):
    """같은 지표가 다른 값으로 나오면 재료(묶음 · 채널)에서 더 많이 받친 값만 남기고, 다른 값이 든 문장을 뺀다.

    같으면 사실 칸에 있는 값을 남긴다. 장 줄(사실 첫 줄) · 주장(본문 첫 문장) · 틀리는 조건(끝 문장)은 빼지 않고 로그만."""
    places = []   # (지표, 종류, 값, 원문, ('facts', i) | ('view', j, k))
    for i, f in enumerate(facts):
        places += [(*x, ("facts", i)) for x in indicator_values(f)]
    for j, v in enumerate(views):
        for k, sent in enumerate(sentences(v["body"])):
            places += [(*x, ("view", j, k)) for x in indicator_values(sent)]
    src = [ctx.briefing_json] * 3 + list(ctx.channel_text.values())   # 묶음은 세 채널 몫
    drop = set()
    for name in {p[0] for p in places}:
        for kind in {p[1] for p in places if p[0] == name}:
            ps = [p for p in places if p[0] == name and p[1] == kind]
            vals = []
            for p in ps:
                if not any(abs(p[2] - v) <= abs(v) * 0.05 for v in vals):
                    vals.append(p[2])
            if len(vals) < 2:
                continue

            def support(v):
                return sum(1 for t in src if any(x[0] == name and x[1] == kind and abs(x[2] - v) <= abs(v) * 0.02
                                                 for x in indicator_values(t)))
            in_facts = {p[2] for p in ps if p[4][0] == "facts"}
            def detail(v):   # 같으면 더 자세한 숫자 ('25조 7,729억' > '20조'). 11-17: 사실 칸이 없는 이어 쓰는 글에서 어림값이 남음
                return max(len(re.sub(r"[^1-9]", "", p[3])) for p in ps if abs(p[2] - v) <= abs(v) * 0.05)
            keep = max(vals, key=lambda v: (support(v), any(abs(v - f) <= abs(v) * 0.05 for f in in_facts), detail(v)))
            for p in ps:
                if abs(p[2] - keep) > abs(keep) * 0.05:
                    where = p[4]
                    fixed = protect and ((where[0] == "facts" and where[1] == 0) or (
                        where[0] == "view" and where[2] in (0, len(sentences(views[where[1]]["body"])) - 1)))
                    log("같은 지표 두 값" + (" → 장 줄 · 주장 · 조건 문장이라 둠" if fixed else " → 그 문장 뺌") + ":",
                        f"{name} '{p[3]}' (남길 값 쪽 재료 {support(keep)}곳 · 이 값 {support(p[2])}곳)")
                    if not fixed:
                        drop.add(where)
    facts = [f for i, f in enumerate(facts) if ("facts", i) not in drop]
    for j, v in enumerate(views):
        ss = sentences(v["body"])
        v["body"] = " ".join(x for k, x in enumerate(ss) if ("view", j, k) not in drop)
    return facts, views


# 14절 7번: 같은 사람 두 표기 (만딥 싱 · 만디프 싱) → 처음 나온 표기로
NAME_PAIR = re.compile(r"(?<![가-힣])([가-힣]{1,5}) ([가-힣]{1,4}?)(?=(?:은|는|이|가|의)\s|\(|,)")


def unify_names(texts, log):
    from difflib import SequenceMatcher
    first, reps = {}, {}
    for t in texts:
        for a, b in NAME_PAIR.findall(t):
            if b in TITLES or a in TITLES or b in NOT_NAME or a in NOT_NAME or PARTICLE.search(a):
                continue   # '코스피가 외국인' · '코스피는 외국인'을 같은 사람 두 표기로 본 일 (11-17)
            for a0 in first.get(b, []):
                if a0 != a and a0[0] == a[0] and SequenceMatcher(None, a0, a).ratio() >= 0.4:
                    reps[f"{a} {b}"] = f"{a0} {b}"
                    break
            else:
                if a not in first.get(b, []):
                    first.setdefault(b, []).append(a)
    for x, y in reps.items():
        log("이름 표기 하나로:", f"'{x}' → '{y}'")
    return reps


# ---------- 이어 쓰는 글 (11-17 사용자: 칸 채우기 글은 맥락이 없다 → 흐름이 있는 시황으로) ----------
# 지금은 시험 모드(--story, 저장 안 함). 블로그와 새 칸 형식을 맞춘 뒤 compose를 이 틀로 바꾼다 (요청 문서 17절).
# 호출: 글 전체 1번 → 걸린 문장이 있으면 그 문장만 고쳐 쓰게 1번 → 그래도 남으면 그 문장을 문단에서 뺀다.

STORY_MODEL = "gemini-4-hydrogen"   # 11-18 사용자 결정: 3.6 flash보다 글이 낫고 503 기다림 없음 · 받아쓰기(3.6 flash)와 한도가 갈림
                                    # flash-lite로는 넘어가지 않는다 (11-17: 문단이 얇고, 고쳐 쓰다 출처를 지어냄)
# 81절 Q81-1 (12-18): 한 바퀴 = 기본 모델(Hydrogen) 1번 → 예비 모델(3.6 Flash) 1번. 503 · 504 · 응답 없음(혼잡)은 키를 바꿔도
# 같은 모델이면 같이 막히므로(12-18 두 키 모두) 예비 키로 넘기지 않고 바로 다음 모델로. 429(한도)만 키를 바꾼다.
# 둘 다 안 되면 ROUND_GAP_SEC 쉬고 다음 바퀴 — 마감(deadline) 안에서만. 마감이 없는 손 실행은 STORY_WAIT_MIN까지
ROUND_GAP_SEC = 15 * 60
ROUND_NEED_SEC = 3 * 60   # 쉰 뒤 마감까지 이만큼은 남아야 다음 바퀴를 돈다
# 83절 Q83-1 (12-24): 82절 뒤 저녁 1차 · 17:15 · 2차가 사흘(12-21 ~ 23) 내리 빠짐 — 바퀴마다 1 ~ 2번만 두드리고 15 ~ 35분을 쉬어서.
# 그 사흘 실행 로그의 503은 모두 1 ~ 50초 안에 돌아왔다 (3.6 Flash 1 ~ 17초). 빨리 돌아온 503뿐인 바퀴는 15분 쉬지 않고
# QUICK_GAPS 만큼만 쉬고 바로 다음 바퀴 (다른 키부터, 다시 쓰기 실행도). 504 · 응답 없음 · QUICK_SEC 넘겨 온 503이 낀 바퀴는 82절대로
QUICK_SEC = 90
QUICK_GAPS = (20, 40, 80, 120)   # 실행 하나에 짧은 바퀴 4번까지 → 혼잡한 날 요청 많아야 (1 + 4) × 2 = 10번, 쉬는 시간 합 4분 20초
STORY_WAIT_MIN = 40
# 요청 하나의 응답 대기 상한 (81절, 그전 10분). 11-18 ~ 12-18 시황 로그: Hydrogen 답 72 ~ 106초 · 가장 늦은 성공 약 240초 (12-17 저녁 2차),
# 3.6 Flash 44 ~ 100초. 504는 늘 600초째(대기 상한)에 왔고 503도 길면 8분 걸림 → 5분이면 성공한 답은 모두 받고 막힌 요청에 덜 매달린다
STORY_TIMEOUT_SEC = 300
STORY_REWRITES = 2     # 틀이 어긋나면(제목에 걸린 점 등) 처음부터 다시 쓰는 횟수
# 편당 요청 상한 (키마다, 재시도 · 고쳐 쓰기 · 다시 쓰기 · 기다린 뒤 다시 모두 포함). Hydrogen 무료 하루 20회 (11-18 AI Studio)
# → 두 편 12회 + 받아쓰기 예비(4-hydrogen) · 손 시험 몫 8회. 보통 편은 글 1 + 고쳐 쓰기 0 ~ 2 = 1 ~ 3회
STORY_BUDGET = 6
# 44절 (11-25): 상한은 실행마다 따로라 한 하루(KST 17:00 ~ 17:00)에 저녁 2차 · 아침 1차 · 아침 2차 · 저녁 1차 네 번이 든다.
# 6 × 4 = 24로 하루 20을 넘으므로 편 · 차마다 나눈다 (합 17, 남는 3은 받아쓰기 예비 · 손 시험)
STORY_BUDGETS = {("am", 1): 3, ("am", 2): 5, ("pm", 1): 4, ("pm", 2): 5}
# 43절 Q41: Hydrogen이 두 키 모두 안 되면 쉬기 전에 이 모델로 그 편을 써 본다 (11-18까지 시황을 쓰던 모델, 한도를 따로 셈).
# 받아쓰기(GEMINI_MODEL)와 하루 20회를 나눠 쓰므로 편당 키마다 STORY_FALLBACK_BUDGET번까지. flash-lite로는 여전히 안 간다
STORY_FALLBACK = "gemini-3.6-flash"
STORY_FALLBACK_BUDGET = 3
STORY_ATTEMPTS = 1     # 81절: 키 하나에 보내는 요청 수 (그전 2 — 503이면 20초 뒤 같은 모델로 한 번 더). 429는 기다리지 않고 바로 다음 키


class OutOfBudget(llm.LLMError):
    """모든 키가 이 편 요청 상한을 다 씀. 기다려도 소용없다."""


# 61절 다시 쓰기: 키마다 남은 몫 {키 이름: 상한}. 있으면 기본 모델 상한을 키마다 이 값으로 (budget보다 작을 때)
RETRY_CAPS = None
# 81절: 다시 쓰기의 3.6 Flash 몫 {키 이름: 상한} (하루 STORY_FB_DAY에서 이미 쓴 것을 뺌). None이면 STORY_FALLBACK_BUDGET
RETRY_FB_CAPS = None
# 61절 다시 쓰기 · 64절 18:00 다시 쓰기: 한 바퀴만 — 안 되면 쉬지 않고 바로 skip (81절: 바퀴 안에서 3.6 Flash로는 넘어감)
NO_WAIT = False
# 64절 Q57: 저녁 1차가 빠진 평일 18:00에 3.6 Flash로만 한 번 더 (COMMENTARY_EVENING 켜야 저장)
EVENING_AT = (18, 0)
# 67절 (12-09): 2차가 18:30으로 당겨져 18:00 실행은 cron-trigger 표에서 뺐다 (2차가 그 일을 함). 아래는 --evening dry 시험용
EVENING_OPEN = ((17, 30), (19, 30))   # 이 사이에 시작한 실행만 쓴다 (늦게 돈 실행이 20:30 2차와 겹치지 않게)
EVENING_STOP = (19, 50)               # 이 시각까지 저장 못 하면 skip (20:20부터 쓰는 2차 앞)
EVENING_BUDGET = 3                    # 3.6 Flash 키마다 상한 (정시 실행 예비와 같은 값)
# 이번 실행에서 쓴 키 목록 (story_keys가 채움). run이 tries 칸에 키별 요청 수를 적을 때 본다
RUN_KEYS = []
# 83절 Q83-3: 이번 실행이 보낸 요청마다 한 줄 {"at", "model", "key", "code", "sec"} (story_call이 채움 → tries 칸 reqs)
RUN_REQS = []


def quick_busy(err):
    """83절 Q83-1: 이 실패가 QUICK_SEC 안에 돌아온 혼잡(5xx)인가. 응답 없음 · 늦게 온 504 · 한도 · 상한은 아니다."""
    last = llm.request_log[-1] if llm.request_log else None
    return bool(last and llm.congested(err) and not llm.timed_out(err) and last["sec"] <= QUICK_SEC)


def story_keys():
    """[{name, key, used}] — 기본 키, 그다음 예비 키(GEMINI_API_KEY_BACKUP, 있으면). used = 이 편에서 보낸 요청 수."""
    global RUN_KEYS
    if config.LLM_PROVIDER == "nvidia":
        keys = [{"name": "NVIDIA 키", "key": None, "used": 0, "fb": 0}]
    else:
        keys = [{"name": "기본 키", "key": config.GEMINI_API_KEY, "used": 0, "fb": 0}]
        if config.GEMINI_API_KEY_BACKUP and config.GEMINI_API_KEY_BACKUP != config.GEMINI_API_KEY:
            keys.append({"name": "예비 키", "key": config.GEMINI_API_KEY_BACKUP, "used": 0, "fb": 0})
    if RETRY_CAPS is not None:
        for k in keys:
            k["cap"] = RETRY_CAPS.get(k["name"], 0)
        keys.sort(key=lambda k: -k["cap"])   # 81절: 몫이 많이 남은 키부터 (바퀴가 여러 번 돌아도 한 키에 몰리지 않게)
    RUN_KEYS = keys
    return keys


def story_call(prompt, what, keys, log, budget=STORY_BUDGET, field="used", model=None):
    """기본 키로 429(한도)면 예비 키로. 혼잡(503 · 504 · 응답 없음)이면 키를 바꾸지 않고 바로 LLMError (81절).
    안 되면 LLMError (모든 키가 상한을 다 썼으면 OutOfBudget).
    된 키를 맨 앞으로 옮겨 다음 호출도 그 키부터 쓴다.
    field: 요청 수를 세는 칸 ("used" 기본 모델 · "fb" 예비 모델), budget: 그 칸의 키마다 상한. model을 주면 그 Gemini 모델로.
    83절 Q83-4: 혼잡(5xx · 응답 없음)으로 끝난 요청은 그 칸에 세지 않고 busy 칸에 따로 센다 (Google 한도에 안 듦)."""
    import transcribe
    if model:
        config.GEMINI_TEXT_MODEL = model
    last = None

    def cap(k):   # 61절 다시 쓰기는 키마다 남은 몫이 상한 (81절: 3.6 Flash도 하루 몫 RETRY_FB_CAPS)
        if field == "used" and "cap" in k:
            return min(budget, k["cap"])
        if field == "fb" and RETRY_FB_CAPS is not None:
            return min(budget, RETRY_FB_CAPS.get(k["name"], 0))
        return budget
    for i, k in enumerate(list(keys)):
        left = cap(k) - k[field]
        if left <= 0:
            log(f"  {k['name']}: 이 편 요청 {cap(k)}번을 다 씀" + (" → 다음 키로" if i + 1 < len(keys) else ""))
            continue
        if k["key"] is not None:
            config.GEMINI_API_KEY, transcribe._client = k["key"], None
        before, before_busy, before_log = llm.requests_made, llm.congested_made, len(llm.request_log)
        try:
            r = llm.generate_json(prompt, log=log, what=f"{what} ({k['name']})",
                                  attempts=min(STORY_ATTEMPTS, left), wait_429=False)
        except llm.LLMError as e:
            last = e
            if llm.congested(e):   # 64 · 81절: 503 · 504 · 응답 없음은 키 탓이 아니다. 예비 키로 넘기지 않고 부르는 쪽이 다음 모델로
                log(f"  {k['name']}: 호출 실패 ({e}) → 혼잡이라 다음 키로 넘어가지 않음")
                raise
            log(f"  {k['name']}: 호출 실패 ({e})" + (" → 다음 키로" if i + 1 < len(keys) else ""))
            continue
        finally:
            busy = llm.congested_made - before_busy
            k[field] += llm.requests_made - before - busy
            k["busy"] = k.get("busy", 0) + busy
            RUN_REQS.extend({**r, "key": k["name"]} for r in llm.request_log[before_log:])
        if i:
            keys.insert(0, keys.pop(i))
        return r
    if all(k[field] >= cap(k) for k in keys):
        caps = " · ".join("%s %d" % (k["name"], cap(k)) for k in keys)
        raise OutOfBudget(f"모든 키가 이 편 요청 상한을 다 씀 ({caps})")
    raise last

STORY_RULES = """글쓰기 규칙:
1. 재료에 없는 숫자 · 사건 · 종목은 쓰지 않는다.{numbers_rule}
   같은 지표(신용잔고 · 환율 등)의 값이 재료마다 다르면 더 많은 재료가 받치는 값 하나만 쓴다.
   지수가 어느 선을 지켰는지 · 깨졌는지는 재료에 적힌 대로 쓰고, 제목과 본문이 서로 어긋나지 않게 한다 ('턱걸이 마감'을 '붕괴'로 쓰지 않는다).
2. 글은 이어지게 쓴다. 문단 안에서 '무슨 일이 있었나 → 왜 그랬나 → 그래서 무엇이 달라지나'가 읽혀야 한다.
   원인 설명('…영향으로', '…때문에')은 재료(방송 · 블로그 데이터 news)에 그렇게 나온 것만 쓴다. 재료에 없는 원인을 지어내지 않는다.
3. 앞으로의 전망 · 평가는 누가 말했는지 붙인다 ('톰 리(펀드스트랫)는 …라고 봤습니다'). 사람 · 채널 이름은 문단마다 한두 번이면 된다.
   발언을 줄줄이 늘어놓지 말고, 시장 흐름을 설명하는 근거로 문장 속에 녹인다.
   말한 사람 없이 '~로 보입니다 · ~할 전망입니다 · ~로 예상됩니다 · ~라는 평가입니다'로 문장을 끝내지 않는다.
   다음 장에 미칠 영향은 예측이 아니라 사실로 쓴다 ('…가 한국 반도체주의 변수입니다', '갈림길은 …입니다').
   '전문가들 · 시장에서는 · 월가는 · 증권가는'처럼 흐린 주어를 쓰지 않는다.
4. 독자에게 사라 · 팔라 · 기다리라고 권하지 않는다. '…해야 합니다 · …할 필요가 있습니다'로 끝내지 않는다.
   추천 · 유망 · 매력적 · 투자 기회 같은 말은 쓰지 않는다. 수급은 '매도 · 매수 · 순매도 · 순매수 · 매도세'로 쓴다 ('팔자 · 사자'는 쓰지 않는다).
5. 실존 인물 · 회사의 비위 · 사고 주장(스캔들 · 의혹 · 수사 · 사임 · 소송 등)은 서로 다른 채널 2곳 이상이 다뤘거나 블로그 데이터 news에
   있을 때만 쓰고, 그 문장은 '~라고 ○○(채널 · 매체)가 전했습니다'로 끝낸다. 제목 · 소제목에는 넣지 않는다.
6. 자막 문장을 그대로 옮기지 않는다. 외국 사람은 글에서 처음 나올 때 '이름 성(소속 직함)'으로 쓴다 ('톰 리(펀드스트랫 리서치 대표)').
   재료에 이름이 한 토막뿐이면('이사벨') 그 이름은 쓰지 않고 소속 · 직함으로만 쓴다 ('BNP 파리바 전략가는').
   국내 사람은 이름을 쓰지 않고 '소속 직함'으로만 쓴다 ('대신증권 투자전략가는', '삼성증권 리서치센터장은').
   한 글에 같은 소속의 국내 사람이 둘 이상 나올 때만 '소속 이름 직함'으로 가른다 ('대신증권 홍길동 투자전략가는').
   재료에 소속(회사 · 채널)이 없는 국내 사람의 말은 인용하지 않는다.
   다만 누구나 아는 인물(국가 정상 · 세계적 기업 창업자 · CEO처럼 이름만으로 독자가 아는 사람: 트럼프 · 시진핑 · 푸틴 · 김정은 ·
   이재명 · 일론 머스크 · 젠슨 황 · 팀 쿡 · 워런 버핏 등)은 국내 · 외국 모두 괄호 없이 '이름 직함'으로 쓴다
   ('트럼프 대통령은', '푸틴 대통령과', '시진핑 국가주석은', '젠슨 황 CEO가'). 나라 · 회사 이름('미국 · 엔비디아')은 붙이지 않는다.
   자리가 소식 자체인 문장('CEO 복귀', '대통령 취임', '사임')과 지금 자리가 아닌 말('트럼프 전 대통령')은 그대로 쓴다. 연준 위원 · 장관 · 애널리스트 같은 다른 사람은 위 규칙대로 소속 · 직함을 쓴다.
7. 쉬운 말로 쓴다. '투심 · 하방 압력 · 유동성 재편 · 차익 실현세 · 견인 · 이중고 · 극대화' 같은 상투어 대신
   '투자 심리 · 내리는 힘 · 돈이 옮겨 간다 · 이익을 챙기려는 매도 · 이끌었습니다'처럼 풀어 쓴다.
   분류 코드 · scope · stance · bullish 같은 내부 말은 쓰지 않는다. 종목 이름은 한글, 숫자는 '2.04%' 식.
   등락은 부호(+ · − · -)를 붙이지 않고 방향 말로 쓴다 ('1.82% 하락', '0.40% 상승'). 블로그 데이터의 음수 등락도 이렇게 바꿔 쓴다.
""" + "   " + number_style.RULE_KO[2:] + """
   장이 며칠 이어졌는지는 거래일로 쓴다 ('3거래일 연속', '3거래일째', '4거래일 만에').
8. 문장은 모두 '-습니다'체로 끝낸다 ('마감했습니다', '이끌었습니다', '변수입니다'). '-다'체('마감했다')는 쓰지 않는다.
   제목 · 소제목 · 관전 포인트 · 표는 명사로 끝나는 구절이다. 설명이나 머리말 없이 JSON만 출력한다."""

STORY_PROMPT = """당신은 주식 투자 블로그 '알파스코프'의 시황 기자입니다. 재료는 아래 방송 요약과 블로그 데이터뿐입니다.
문체: 모든 문장을 '-습니다'체로 끝냅니다 ('마감했습니다', '이끌었습니다', '변수입니다'). '-다'체('마감했다')는 쓰지 않습니다.

이번 글: {when}. {what}
이 글이 다루는 장: {label}
오늘의 중심 사건: {center}

독자는 이 글 하나로 '장이 왜 그렇게 움직였고, 그래서 다음 장에서 무엇을 봐야 하는지'를 알고 싶어 합니다.
숫자 확인은 블로그의 지수 칸 · 업종 표가 맡습니다. 이 글은 사실을 줄 세운 기사 모음도, 글머리표 나열도 아닙니다.
짧게 쓰되 문장과 문장이 원인 → 결과 → 남은 것으로 이어지는 전문가 시황입니다.
먼저 아래 '변수 후보'에서 변수를 고르고, 그 변수들이 어떻게 이어지는지 정한 뒤 씁니다.

길이: overview · drivers 본문 · takeaway를 모두 합쳐 800~1,000자 (공백 포함, 강조 표시 빼고). 넘치면 문장을 줄인다.

JSON 객체 하나로만 답합니다:
{{
  "title": "그날 주제 (30자 안팎). 무슨 일로 장이 어떻게 됐는지. 날짜 · '시황' 같은 앞머리와 줄표(—)는 쓰지 않는다 (블로그가 붙임). 예: '앤트로픽 IPO와 엔비디아 악재에 기술주 급락, 나스닥 2.47% 하락'",
  "summary": "검색 설명용 한 문장, 45자 안",
  "overview": "한눈에 보기. 3문장 한 문단, 이어지게: ① 무슨 일이 일어났나 ② 왜 (원인 한두 가지를 인과로) ③ 그래서 다음 장에 무엇이 남았나. 지수 종가 · 등락 숫자는 쓰지 않는다 (화면에 지수 칸이 따로 있다). 제목 문장을 되풀이하지 않고, 제목이 말하지 않은 앞뒤(며칠째였나 · 무엇이 돌려세웠나)를 쓴다. 강조 표시를 넣는다 (아래 강조 규칙)",
  "drivers": [
    {{"cand": 변수 후보 번호 (숫자),
      "heading": "변수 이름 (15자 안. 예: '실적 발표를 앞둔 경계')",
      "body": "한 문단 3문장 (많아도 4): ① 무슨 일 (핵심 숫자 하나) ② 그것이 시장에 왜 중요했나, 앞 문장 · 앞 변수와 이어서 ('그러자' · '여기에' · '다만') ③ 엇갈리는 시각 또는 남은 것. 인용은 가장 맞서는 한 쌍까지 (말한 사람을 붙여서). 2번째 변수의 첫 문장은 1번째 변수와의 관계로 시작한다 (예: '반도체가 지수를 끌어올린 날, 오름폭을 넓힌 것은 …'). 강조 표시를 넣는다 (아래 강조 규칙)"}}
  ],
  "takeaway": "그날 업종 · 종목 흐름의 뜻 한 문장 ('-습니다'체). 숫자 없이, 앞 글 없이도 혼자 읽히게: '이는 · 이 같은 · 이처럼 · 이러한 · 결국'으로 시작하지 않고, '…음을 보여줍니다' 대신 그 일 자체를 쓴다 (예: '기술주와 일부 대형주에만 매수세가 몰렸고, 헬스케어와 소재로는 번지지 않았습니다.'). 강조 표시는 넣지 않는다",
  "sectors": [{{"name": "업종 이름 (블로그 데이터 close.sectors에 적힌 그대로)", "check": "다음 장에서 볼 것 한 구절 (20자 안)"}}],
  "checks": ["다음 장에서 확인할 것 1~2줄. 아래 후보와 일정 표에서 고른다. 각 줄은 '무엇 — 왜 보는지'를 명사로 끝나는 한 구절로 (예: '엔비디아 실적 — 데이터센터 매출이 예상을 넘는지'). 40자 안"],
  "banner": {{"titles": [["첫 줄", "2번째 줄"], ["첫 줄", "2번째 줄"]], "keys": ["무엇 + 방향 낱말", "…"]}},
  "tickers": ["본문에 이름이 나온 종목의 티커 (재료에 적힌 그대로)"],
  "sources": [근거로 쓴 영상 번호 (숫자)]
}}

drivers: 변수는 아래 '변수 후보'에서만 고르고 후보 번호를 cand에 적는다. 번호가 앞선 후보부터 쓰고, 1번 후보는 꼭 다룬다.
한 후보에 여러 주제가 묶여 있으면 그 가운데 장과 가장 가까운 이야기를 중심으로 쓴다. 변수끼리 내용이 겹치지 않게 한다.
{drivers_rule}
강조 표시 (overview · drivers[].body에만. 다른 칸에는 넣지 않는다):
- **말** = 결과 · 핵심 사실: 그날 일어난 일 자체 (지수 · 종목의 결정적 움직임, 실적 숫자, 발표된 결정 · 합의). 문단마다 1곳.
- ==말== = 원인 · 변수 · 해석: 시장이 왜 그렇게 반응했나, 엇갈리는 시각의 핵심 주장, 남은 위험. 문단마다 1~2곳.
- 나머지(잇는 말 · 배경 · 날짜 · 말한 사람 · 소속 · 출처)는 표시하지 않는다.
- 감싸는 것은 5~25자 안팎의 짧은 말 덩어리. 문장 전체 · 사람 이름만 · 소속 괄호 · 숫자 하나만 · 꾸밈말은 감싸지 않는다.
- 표시 안에 다른 표시를 넣지 않는다. 마침표는 표시 밖에 둔다.
- 예: 4거래일 연속 내리며 5,000선을 내줬던 코스피가 **엔비디아 호실적에 힘입어 하루 만에 5,000선을 되찾았습니다**. ==AI 수요가 꺾이지 않았다는 확인==이 삼성전자와 SK하이닉스로 매수세를 불러왔고, ==한중 FTA 후속 협상 타결== 소식이 오름폭을 키웠습니다.
sectors: {sectors_rule}
checks: {checks_rule}
banner (글 맨 위 그림에 얹는 짧은 글자. 그날 주제(title)를 짧게 줄인 말이고 새 주장을 넣지 않는다):
- titles: 제목 후보 2~3개, 좋은 것부터. 후보마다 [첫 줄, 2번째 줄]. 첫 줄 = 무슨 일, 2번째 줄 = 그래서 지금.
  띄어쓰기를 빼고 줄마다 한글 10자 이내 (예: ["기술주 내림 뒤", "엔비디아 실적 기다림"], ["기술주 급락", "실적 대기"]).
- keys: 시장 요약 2~3개, 띄어쓰기를 빼고 다 합쳐 한글 20자 이내. '무엇 + 방향 낱말' 꼴로, 방향 낱말
  (강세 · 약세 · 오름 · 내림 · 상승 · 하락 · 반등 · 관망 · 급락 · 급등 · 보합)을 끝에 둔다 (예: "미국 기술 업종 약세").
- 숫자 · % · 금액을 넣지 않는다 ('사흘 연속' · '세 번째' 같은 세는 말도). 줄표(—)를 쓰지 않는다. 비위 · 사고 낱말과 권하는 말은 제목과 같이 쓰지 않는다.

{rules}

변수 후보 (파이썬이 점수 순으로 매김: 다룬 채널 · 영상 수 + 그날 실제로 움직인 종목 · 업종과의 연결):
{driver_cands}

다음 장에서 확인할 것 후보 ({points_title}):
{candidates}

일정 표 (파이썬이 계산함. 일정의 날짜 말은 이 표대로만 쓰고, 표에 없는 일정에는 오늘 · 내일 · 이번 주 · 다음 주 같은 날짜 말을 붙이지 않는다):
{schedule}

블로그 데이터 (묶음 파일):
{briefing}

방송 요약 ({n}개, {span}):
{material}
"""

STORY_FIX_PROMPT = """아래 JSON은 시황 기사 원고입니다. 다음 문장에 걸린 점이 있습니다.

{problems}

걸린 문장만 고쳐 씁니다. 문단의 앞뒤 문장과 자연스럽게 이어지게 고치고, 나머지 문장과 칸은 그대로 둡니다.
- 말한 사람 없는 판단: 재료에서 그렇게 말한 사람 · 채널을 붙이거나, 예측을 빼고 사실로 고친다 ('…가 변수입니다', '갈림길은 …입니다')
- 비위 · 사고 주장: 문장을 '~라고 ○○(채널 · 매체)가 전했습니다'로 끝낸다. ○○는 재료에 나온 채널 · 매체 이름이다 ('외신 · 업계'는 안 됨).
  재료에서 한 곳만 말했으면 그 내용을 빼고 문장을 다시 쓴다
- 말한 사람이 흐림: '외신 · 증권가 · 투자자들은' 대신 재료의 이름 · 채널을 쓰거나, 주어를 사실(지수 · 종목 · 기관)로 바꾼다
- 재료에 없는 숫자 · 날짜, 원본(자막)에서 확인되지 않는 숫자: 그 숫자 · 날짜를 뺀다. 다른 숫자로 바꿔 넣지 않는다.
  숫자를 빼면 알맹이가 없어지는 문장('외국인이 물량을 내놓으며 수급을 흔들었습니다')은 문장째 빼고 앞뒤 문장을 잇는다
- 소속 · 직함이 재료와 다름: 재료에 적힌 소속 · 직함으로 고치거나 괄호 · 직함을 뺀다
- 이름 한 토막: 재료에 성까지 있으면 '이름 성(소속 직함)'으로, 없으면 이름을 빼고 '소속 직함'으로 쓴다 ('BNP 파리바 전략가는')
- 국내 사람 이름: 이름을 빼고 '소속 직함'으로 쓴다 ('대신증권 투자전략가는'). 같은 소속이 둘 이상이면 '소속 이름 직함'으로 ('대신증권 홍길동 투자전략가는').
  재료에 소속이 없으면 그 사람의 말을 빼고 앞뒤를 잇는다
- takeaway가 혼자 읽히지 않음: '이는 · 이 같은 · 이처럼 · 이러한 · 결국'을 빼고, '…음을 보여줍니다' 대신 그 일 자체를 쓴다. 숫자는 뺀다
- 문단이 김: 그 문단만 3문장(많아도 4)으로 줄인다. 강조 표시(**말** · ==말==)는 남긴다
- 강조 표시(**말** · ==말==)는 고친 문장에도 그대로 둔다. 걸린 점은 표시를 뗀 글을 보고 판단한 것이다
- 재료에 없는 이름 · 말한 곳: 재료에 적힌 이름 · 채널로 고친다. 재료에서 찾을 수 없으면 그 문장을 빼고 앞뒤를 잇는다
- 권하는 말투: 명사로 끝나는 구절이나 사실 문장으로 고친다
- 상투어: 같은 뜻의 쉬운 말로 풀어 쓴다
- '-습니다'체가 아님: 그 문장을 '-습니다'체로 고친다 ('내렸다' → '내렸습니다'). 걸리지 않은 문장에도 '-다'체가 있으면 모두 고친다
같은 틀의 JSON 하나로만 답합니다. 문장은 '-습니다'체를 지킨다.

{draft}
"""

ADVICE_END = re.compile(r"(해야 한다|할 필요가 있다|필요가 있다|주시해야 한다|유효하다|바람직하다|"
                        r"해야 합니다|필요가 있습니다|유효합니다|바람직합니다)[.。]?$")
STORY_FORBIDDEN = re.compile(r"과매수|과매도|추천|목표 진입|D\+\d+|edition|stance|\bA/B\b|유보|테스트 중|"
                             r"강세론|약세론|칼럼|bullish|bearish|"
                             r"투자\s*기회|매력적|담을\s*만|사\s*둘\s*만|놓치면\s*안|유망", re.I)
PLAIN = {"순팔자": "순매도", "순사자": "순매수", "팔자세": "매도세", "사자세": "매수세", "팔자": "매도",
         "디위스킹": "위험 줄이기", "디리스킹": "위험 줄이기"}
CLICHE = re.compile(r"하방 압력|하방 압박|유동성 재편|차익 실현세|이중고|극대화|면치 못했다|직격탄|옥석 가리기|상존")
JOSA = {"과": "와", "이": "가", "을": "를", "은": "는"}   # '투심' → '투자 심리'로 바꾸면 받침이 없어짐 ('투심과' → '투자 심리와')


def plain(t):
    for a, b in PLAIN.items():
        t = t.replace(a, b)
    return re.sub(r"투심(과|이|을|은)?(?=[\s,.]|$)", lambda m: "투자 심리" + JOSA.get(m.group(1), ""), t).replace("투심", "투자 심리")


POLITE_END = re.compile(r"니다[.。]?$")
STORY_PARAS = ("overview", "takeaway")   # 28절: market · one_line은 쓰지 않음 (블로그가 표를 그림 · 제목과 같은 말)

# ---------- 28절 강조 표시: **결과** (검정 굵게) · ==원인 · 해석== (보라). overview · drivers[].body에만 ----------
MARK = re.compile(r"\*\*(.+?)\*\*|==(.+?)==")
MARK_MIN, MARK_MAX = 3, 40   # 감싼 말 길이 (블로그 기준 5 ~ 25자, 넘거나 모자라도 그 표시만 뗀다)
MARK_PER_PARA = {"**": 1, "==": 2}
STORY_LEN = (800, 1000)       # overview + drivers 본문 + takeaway, 표시 뗀 글 (공백 포함)
TAKEAWAY_LEAD = re.compile(r"^(이는|이 같은|이같은|이처럼|이러한|이런|결국|이에|이로써)\s*")
SHOWS_END = re.compile(r"(음을|ㅁ을|것을|을|를)?\s*(보여줍니다|보여 줍니다|시사합니다|방증합니다|의미합니다|드러냅니다)[.。]?$")


def unmark(t):
    """강조 표시를 뗀 글 (검사 · 길이 · 다른 칸)."""
    return re.sub(r"\*\*|==", "", t or "")


def marks_clean(t, where="", log=None):
    """강조 표시 규칙을 파이썬이 마지막에 맞춘다. 어긋난 표시는 떼고 글자는 남긴다 (고쳐 쓰기 호출 없음).
    짝이 안 맞음 · 겹침 · 문장 전체 · 너무 짧거나 김 · 문단마다 개수 넘음."""
    t = t or ""
    if t.count("**") % 2 or t.count("==") % 2:
        if log:
            log(f"  강조 표시 짝이 안 맞음 → 모두 뗌 ({where})")
        return unmark(t)
    used = {"**": 0, "==": 0}
    dropped = []

    def one(m):
        mark = "**" if m.group(1) is not None else "=="
        inner = m.group(1) if m.group(1) is not None else m.group(2)
        bare = unmark(inner).strip()
        whole = len(sentences(unmark(t))) and any(bare.rstrip(".") == s.rstrip(".") for s in sentences(unmark(t)))
        bad = ("**" in inner or "==" in inner or whole or not (MARK_MIN <= len(bare) <= MARK_MAX)
               or used[mark] >= MARK_PER_PARA[mark] or re.fullmatch(r"[+\-−–]?[\d.,]+\s*(%p|%|배|원|달러)?", bare))
        if bad:
            dropped.append(bare)
            return unmark(inner)
        used[mark] += 1
        return f"{mark}{inner}{mark}"
    out = MARK.sub(one, t)
    if dropped and log:
        log(f"  강조 표시 뗌 ({where}):", " · ".join(dropped))
    return out


# 변수 후보 순위 · 그날 글의 무게 (11-17 사용자: 무엇이 중요한지는 AI가 아니라 파이썬이 먼저 정한다)
MACRO = {"RATES_FED", "INFLATION", "GROWTH_JOBS", "TARIFF_TRADE", "GEOPOLITICS", "FISCAL_POLITICS", "MARKET_STRUCTURE",
         "FX_GLOBAL"}


# 닻으로 삼기에는 너무 넓은 낱말
ANCHOR_STOP = {"AI", "미국", "중국", "한국", "글로벌", "리스크", "영향", "강화", "확대", "변화", "사태", "문제", "이슈", "관련주",
               "기업", "산업", "업종", "종목", "정부", "경제", "정책", "예정", "임박", "지속", "심화", "둔화", "부각"}


def driver_candidates(items, briefing, market, log=None, limit=6):
    """장을 움직인 변수 후보를 점수 순으로. AI는 이 안에서만 변수를 고른다.

    방송 이슈의 주제(topic, 자유 문구)를 겹치는 낱말로 묶고, 묶음마다
    점수 = 다룬 채널 수 ×3 + 시장 · 업종 이야기로 다룬 채널 수 ×2 + 방향(오름 · 내림)을 붙인 채널 수 + 영상 수(10까지)
           + 시장 연결(그날 크게 움직인 종목 · 업종 · 지수).
    '많이 말한 것'만이 아니라 '시장에서 실제로 움직인 것과 이어진 것'이 앞에 오게 한다."""
    close = (briefing or {}).get("close") or {}
    movers = [m for m in close.get("movers") or [] if _pct(m.get("chg_pct"))]
    sectors = [x for x in close.get("sectors") or [] if _pct(x.get("chg_pct"))]
    idx = max((abs(float(x["chg_pct"])) for x in close.get("indices") or [] if _pct(x.get("chg_pct"))), default=0)
    # 주제(topic)는 자유 문구라 글자로는 잘 안 겹친다 → 여러 영상에 나온 낱말(엔비디아 · 앤트로픽 · 연준)을 닻으로 삼아 묶는다
    rows = []   # (영상 번호, 채널, 이슈, 낱말들)
    for n, v in enumerate(items, 1):
        ch = v.get("channelName") or v.get("channelId") or "?"
        for it in v.get("issues") or []:
            cat, country = it.get("category"), (it.get("country") or "").upper()
            ks = keys_of(str(it.get("topic") or "")) - ANCHOR_STOP
            if cat and cat != "OTHER" and not (country and country != market) and ks:
                rows.append((n, ch, it, ks))
    df = Counter(k for n, k in {(n, k) for n, _, _, ks in rows for k in ks})   # 낱말 → 나온 영상 수
    anchors = {k for k, c in df.items() if c >= 2}
    group = {k: k for k in anchors}   # 늘 같이 나오는 닻(연준 · 금리)은 하나로

    def root(k):
        while group[k] != k:
            k = group[k]
        return k
    count = Counter(k for _, _, _, ks in rows for k in ks & anchors)
    both = Counter((a, b) for _, _, _, ks in rows for a in ks & anchors for b in ks & anchors if a < b)
    for (a, b), c in both.items():
        if c / min(count[a], count[b]) >= 0.6:
            group[root(b)] = root(a)
    by = {}
    for n, ch, it, ks in rows:
        mine = ks & anchors
        if not mine:
            continue
        k = root(max(mine, key=lambda k: (df[k], k)))
        c = by.setdefault(k, {"keys": Counter(), "topics": Counter(), "channels": set(), "moved": set(), "videos": set(),
                              "tickers": Counter(), "cats": Counter(), "issues": 0, "wide": set()})
        c["issues"] += 1
        if it.get("scope") in ("market", "sector"):   # 종목 하나가 아니라 시장 · 업종 이야기로 다룬 채널
            c["wide"].add(ch)
        c["keys"].update(ks)
        c["topics"][str(it.get("topic")).strip()] += 1
        c["channels"].add(ch)
        c["videos"].add(n)
        c["cats"][it.get("category")] += 1
        c["tickers"].update({str(t).strip().upper() for t in it.get("tickers") or []})
        if it.get("stance") in ("bullish", "bearish"):
            c["moved"].add(ch)
    clusters = list(by.values())
    out = []
    for c in clusters:
        if len(c["channels"]) < 2 and len(c["videos"]) < 2:
            continue
        # 시장 연결은 그 묶음의 중심 낱말 · 중심 종목일 때만 (11-17: 한두 번 스친 '엔비디아'로 앤트로픽 · 비트코인 묶음까지 연결됨)
        keys, bonus, link = {k for k, _ in c["keys"].most_common(4)}, 0.0, []
        main = {t for t, k in c["tickers"].items() if k * 3 >= c["issues"]}
        hit = [m for m in movers if str(m.get("ticker") or "").upper() in main or m.get("name") in keys]
        if hit:
            m = max(hit, key=lambda m: abs(float(m["chg_pct"])))
            bonus += min(abs(float(m["chg_pct"])), 4)
            link.append(f"{m.get('name')} {_pct(m['chg_pct'])}")
        hit = [x for x in sectors if x.get("name") in keys]
        if hit:
            x = max(hit, key=lambda x: abs(float(x["chg_pct"])))
            bonus += min(abs(float(x["chg_pct"])), 3)
            link.append(f"{x.get('name')} 업종 {_pct(x['chg_pct'])}")
        if not link and idx >= 1 and c["cats"].most_common(1)[0][0] in MACRO:
            bonus += 2
            link.append("지수 전체가 1% 넘게 움직인 날의 거시 변수")
        # 11-17 한국장 시험: 종목 추천(철강 톱픽 · 가스공사 실적)이 '코스피 급락'과 같은 점수 → 시장 · 업종 이야기에 점수를 더 준다
        if not c["moved"] and not link:   # 11-17 한국장: '국가자격시험 부정행위 전수조사'가 후보 3번
            if log:
                log("  변수 후보에서 뺌 (방향 · 시장 연결 없음):", c['topics'].most_common(1)[0][0])
            continue
        score = 3 * len(c["channels"]) + 2 * len(c["wide"]) + len(c["moved"]) + min(len(c["videos"]), 10) + bonus
        tops = [t for t, _ in c["topics"].most_common(3)]
        out.append({"score": round(score, 1), "topic": tops[0], "more": tops[1:], "channels": len(c["channels"]),
                    "videos": sorted(c["videos"]), "link": " · ".join(link)})
    out.sort(key=lambda c: (c["score"], len(c["videos"])), reverse=True)
    out = out[:limit]
    for n, c in enumerate(out, 1):
        c["text"] = (f"{n}. {c['topic']}" + (f" (같이 나온 주제: {', '.join(c['more'])})" if c["more"] else "")
                     + f" — 채널 {c['channels']}곳 · 영상 {len(c['videos'])}개 (영상 {', '.join(map(str, c['videos'][:12]))})"
                     + (f" · 시장 연결: {c['link']}" if c["link"] else " · 시장 연결: 없음"))
        if log:
            log(f"  변수 후보 [점수 {c['score']}]", c['text'])
    return out


def day_shape(briefing, cands, log=None):
    """그날 글의 무게: 큰 사건 하나가 압도한 날 · 조용한 날 · 보통 날. 업종 표는 업종 사이 차이가 클 때만."""
    close = (briefing or {}).get("close") or {}
    idx = [abs(float(x["chg_pct"])) for x in close.get("indices") or [] if _pct(x.get("chg_pct"))]
    sec = [float(x["chg_pct"]) for x in close.get("sectors") or [] if _pct(x.get("chg_pct"))]
    big, spread = (max(idx) if idx else None), (max(sec) - min(sec) if sec else 0)
    lead = cands[0]["score"] / cands[1]["score"] if len(cands) > 1 and cands[1]["score"] else (9 if cands else 0)
    if lead >= 1.6 and (big is None or big >= 1):
        mode = "focus"
        rule = ("오늘은 후보 1번이 다른 후보를 크게 앞선 날이다. drivers 첫 문단은 후보 1번을 4문장으로 쓴다. "
                "꼭 필요하면 다른 후보 하나를 3문장으로 덧붙인다. drivers는 1~2개.")
        lo, hi, ov = 1, 2, "3문장"
    elif big is not None and big < 0.4 and spread < 1.5:
        mode = "quiet"
        rule = ("오늘은 지수 · 업종이 거의 움직이지 않은 조용한 날이다. 억지로 큰 사건처럼 쓰지 않는다. "
                "drivers는 1~2개, 문단마다 3문장으로 짧게 쓴다.")
        lo, hi, ov = 1, 2, "3문장"
    else:
        mode = "normal"
        rule = "drivers는 2개 (많아도 3개), 문단마다 3문장 (많아도 4). 점수 차이가 큰 후보를 억지로 채우지 않는다."
        lo, hi, ov = 2, 3, "3문장"
    if 0 < len(cands) < lo:
        # 81절 Q81-2 (12-18 pm): 후보가 최소 문단 수보다 적으면 story_out이 같은 후보 문단을 하나만 남겨 늘 '틀 어긋남'
        # → 문단 최소 = min(규칙 최소, 후보 수). 후보 1개면 focus처럼 첫 문단 4문장
        lo, hi = len(cands), max(len(cands), 1)
        rule = (f"오늘 변수 후보는 {len(cands)}개뿐이다. drivers 첫 문단은 후보 1번을 4문장으로 쓴다. "
                f"drivers는 {len(cands)}개, 후보 밖의 변수를 억지로 만들지 않는다.")
        mode += f" (후보 {len(cands)}개 → 문단 최소 {lo})"
    table = spread >= 2.0
    if log:
        log(f"글의 무게: {mode} (지수 최대 {big if big is not None else '모름'}% · 업종 차이 {spread:.2f}%p · "
            f"1번/2번 후보 점수 {lead:.2f}배) · 업종 표 {'넣음' if table else '안 넣음'}")
    return {"mode": mode.split(" ")[0], "rule": rule, "min": lo, "max": hi, "overview": ov, "table": table}


def story_out(raw, ctx):
    """AI 답을 다듬는다. 업종 등락은 묶음 숫자로 붙이고, 장 시작 줄과 겹치는 확인 줄은 뺀다."""
    from difflib import SequenceMatcher
    if not isinstance(raw, dict):
        raise ValueError("JSON 객체 아님")
    raw = famous_walk(raw)   # 54절 Q45: 누구나 아는 인물의 직함을 떼고 검사한다. 직함은 검사 뒤 story_doc에서 붙인다 (12-06)
    out = {k: plain(_clean(raw.get(k))) for k in ("title", "summary", *STORY_PARAS)}
    # 28절: 강조 표시는 overview · drivers 본문에만. 다른 칸은 뗀다. market · one_line은 쓰지 않는다
    for k in ("title", "summary", "takeaway"):
        out[k] = unmark(out[k])
    out["takeaway"] = (sentences(out["takeaway"]) or [""])[0]   # 한 문장
    out["market"] = out["one_line"] = ""
    out["title"] = undash(re.sub(r"^\d{1,2}\.\d{1,2}\s*(시황(\s*해설)?)?\s*[—–-]\s*", "", out["title"]))   # 19절 Q22: 주제만
    ds = [{"heading": undash(unmark(plain(_clean(d.get("heading"))))), "body": plain(_clean(d.get("body"))),
           "cand": (_ints([d.get("cand")]) or [0])[0]}
          for d in raw.get("drivers") or [] if isinstance(d, dict) and _clean(d.get("body"))]
    n = len(ctx.driver_cands)
    ok = [d for d in ds if 1 <= d["cand"] <= n]
    if ok:   # 후보 밖에서 고른 변수는 빼고, 같은 후보는 하나만, 순위대로 놓는다 (글마다 변수 · 순서가 흔들리지 않게)
        seen, ds = set(), []
        for d in sorted(ok, key=lambda d: d["cand"]):
            if d["cand"] not in seen:
                seen.add(d["cand"])
                ds.append(d)
    out["drivers"] = ds[:ctx.shape["max"]]
    out["min_drivers"] = ctx.shape["min"]
    # 18절 Q19: 등락은 글이 아니라 숫자 칸 chg_pct (묶음 close.sectors 값 그대로). 블로그가 색 · 부호를 그린다
    moves = {x.get("name"): x.get("chg_pct") for x in ((ctx.briefing or {}).get("close") or {}).get("sectors") or []
             if _pct(x.get("chg_pct"))}
    out["sectors"] = [{"name": _clean(x.get("name")), "chg_pct": float(moves[_clean(x.get("name"))]),
                       "check": unmark(plain(_clean(x.get("check"))))}
                      for x in raw.get("sectors") or [] if isinstance(x, dict) and _clean(x.get("name")) in moves][:5]
    if not ctx.shape["table"]:
        out["sectors"] = []
    must = [c for c in ctx.candidates if c["must"]]
    # 장 시작 줄은 시각 없이 묶음 글만 (11-19 블로그 목업 · 사용자 결정: 화면에 09:00 · 10:00을 쓰지 않음)
    first = [c.get("what") or c["text"] for c in must]
    checks = []
    for x in (unmark(plain(_clean(x))).rstrip(".") for x in raw.get("checks") or []):
        if x and "첫 반응" not in x and not any(SequenceMatcher(None, x, f).ratio() >= 0.5 for f in first + checks):
            checks.append(x)
    out["first"], out["checks"] = first, checks[:2]
    out["tickers"] = [str(x) for x in raw.get("tickers") or []]
    out["sources"] = _ints(raw.get("sources") or [])
    out["banner"] = raw.get("banner") if isinstance(raw.get("banner"), dict) else {}
    return out


def undash(t):
    """줄표 ' — '는 쓰지 않는다 (19절 블로그 디자인 규칙 — 쉼표로)."""
    return re.sub(r"\s*[—–]\s*", ", ", t or "").strip(", ")


def hangul_len(t):
    """띄어쓰기 · 가운뎃점을 뺀 글자 수 (22절 Q27 배너 길이)."""
    return len(re.sub(r"[\s·]", "", t or ""))


BANNER_BAD = re.compile(r"[\d%]|억|달러|조\s*원")


def banner_out(raw, log=print):
    """22절 Q27 banner 칸. 숫자 · 금지 낱말 · 비위 낱말 · 권하는 말이 든 후보는 버린다 (고쳐 쓰기 호출은 하지 않음).
    길이를 넘은 후보는 버리지 않고 뒤로 (블로그가 줄여 그린다). 다 버려지면 빈 칸 → 블로그는 글 제목으로 그린다."""
    def bad(t):
        m = BANNER_BAD.search(t) or STORY_FORBIDDEN.search(t) or ALLEGATION.search(t) or ADVICE_END.search(t)
        if m:
            return m.group()
        # 12-05: '사흘 연속' 같은 세는 말도 숫자다. 배너는 숫자를 넣지 않으므로 바로잡지 않고 후보를 버린다 (확인 안 된 수가 그림에 남지 않게)
        n = number_style.problems(t)
        return n[0].split(" → ")[0] if n else None
    titles = []
    for c in (raw or {}).get("titles") or []:
        lines = [undash(plain(_clean(x))) for x in (c if isinstance(c, list) else [c])][:2]
        lines = [x for x in lines if x]
        why = next((b for b in map(bad, lines) if b), None) if lines else "빈 후보"
        if why:
            log("  배너 제목 후보 뺌:", f"{' / '.join(lines)} ({why})")
            continue
        titles.append(lines)
    titles.sort(key=lambda c: any(hangul_len(x) > 10 for x in c))   # 길이 안에 드는 후보를 앞으로 (안에서는 원래 순서)
    keys = []
    for x in (raw or {}).get("keys") or []:
        x = undash(plain(_clean(x)))
        why = bad(x) if x else "빈 칸"
        if why:
            log("  배너 요약 뺌:", f"{x} ({why})")
            continue
        keys.append(x)
    keys = keys[:3]
    while len(keys) > 2 and sum(map(hangul_len, keys)) > 20:
        keys.pop()
    for c in titles:
        if any(hangul_len(x) > 10 for x in c):
            log("  배너 제목 후보가 줄마다 10자를 넘음 (블로그가 줄여 그림):", " / ".join(c))
    if sum(map(hangul_len, keys)) > 20:
        log("  배너 요약이 20자를 넘음 (블로그가 줄여 그림):", " · ".join(keys))
    return {"titles": titles[:3], "keys": keys}


def story_ok(out):
    if not out["title"] or len(sentences(out["overview"])) < 2:
        raise ValueError("제목 · 한눈에 보기가 모자람")
    out["drivers"] = [d for d in out["drivers"] if d["heading"] and len(sentences(d["body"])) >= 2]
    if len(out["drivers"]) < out.get("min_drivers", 2):
        raise ValueError(f"변수 문단이 {out.get('min_drivers', 2)}개가 안 됨")
    return out


# ---------- 발언자 대조 (11-17: '케빈 워시(연준 이사)' · '마크(블룸버그)' · flash-lite가 지어낸 '한국거래소는 … 분석했습니다') ----------
AFFIL = "[소속] "   # 고쳐 쓰게 하고, 그래도 남으면 문장을 빼지 않고 파이썬이 그 소속 · 직함만 지운다
PAREN_SPEAKER = re.compile(r"(?<![가-힣A-Za-z])([가-힣A-Za-z]+(?: [가-힣A-Za-z]+){0,2})\(([^()]{2,25})\)(?=(?:은|는|이|가)\s)")
TITLE_SPEAKER = re.compile(r"((?:[가-힣A-Za-z&]+ ){1,5})([가-힣]*(?:%s))(?=(?:은|는)\s)" % "|".join(sorted(TITLES, key=len, reverse=True)))
SPEECH_END = re.compile(r"((분석|평가|전망|지적|주장|설명|강조|경고|언급|예상|진단|해석|촉구|낙관)했습니다|"
                        r"봤습니다|보았습니다|밝혔습니다|말했습니다|전했습니다|내다봤습니다)[.。]?$")
# 11-20 사용자: 국내 사람은 이름보다 '소속 직함'이 앞서야 한다 (독자는 이름을 모르고, 이름만 앞세우면 가벼워 보임)
#   → '소속 직함'만. 한 글에 같은 소속이 둘 이상일 때만 '소속 이름 직함'. 외국 사람은 그대로 '이름 성(소속 직함)'
KR_SURNAME = set("김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민진나지엄채원천방공현함변염여추도소석선설마길연위표명기반왕금옥육인맹제모탁국어은편용예봉경사부가복태목형피두감음빈동온호범좌팽승간상갈단견당화창")
FOREIGN_SYL = set("스크트드프브즈츠르슈엘벨롬턴슨클켈샤셀젠잭펠")   # 외국 이름을 한글로 옮길 때 나오고 한국 이름에는 거의 없는 글자
ORG_END = re.compile(r"(증권|투자|운용|은행|리서치|연구소|연구원|센터|경제|방송|캐피탈|캐피털|그룹|금융|파트너스|자산|생명|화재|협회|거래소|TV|tv)$")


def korean_person(name, ctx):
    """'홍길동'처럼 한국 사람 이름인가 (성 + 두 글자, 외국 이름 글자 없음, 외국 방송에만 나온 이름 아님)."""
    return (bool(re.fullmatch(r"[가-힣]{3}", name)) and name[0] in KR_SURNAME and not (set(name) & FOREIGN_SYL)
            and not ORG_END.search(name) and not foreign_name(name, ctx))


def _org_of(aff):
    """'대신증권 투자전략가' → '대신증권' (직함 낱말을 뺀 앞부분)."""
    toks = aff.split()
    while toks and any(toks[-1].endswith(t) for t in TITLES):
        toks.pop()
    return " ".join(toks) or aff


def korean_orgs(sents, ctx):
    """글 전체에서 국내 사람이 나온 소속 → {이름}. 같은 소속에 이름이 둘 이상이면 '소속 이름 직함'을 허락한다."""
    orgs = {}
    for s in sents:
        for m in PAREN_SPEAKER.finditer(s):
            if korean_person(m.group(1), ctx) and any(t in m.group(2) for t in TITLES):
                orgs.setdefault(_org_of(m.group(2).strip()), set()).add(m.group(1))
        for m in TITLE_SPEAKER.finditer(s):
            toks = [t for t in m.group(1).split() if t not in LEAD_WORDS]
            if len(toks) >= 2 and korean_person(toks[-1], ctx):
                orgs.setdefault(" ".join(toks[:-1]), set()).add(toks[-1])
    return orgs


LEAD_WORDS = {"반면", "이에", "대해", "또한", "한편", "그러나", "다만", "특히", "이와", "관련해", "앞서", "이날", "여기에"}


def _blocks(ctx):
    if not hasattr(ctx, "_blocks"):
        ctx._blocks = [b for b in (ctx.material + "\n\n" + ctx.briefing_json).split("\n\n") if b.strip()]
    return ctx._blocks


def _blocks_with(ctx, words):
    return [b for b in _blocks(ctx) if all(w in b for w in words)]


def speaker_problems(s, ctx):
    """문장에 나온 말한 사람 · 소속 · 직함이 재료에 그렇게 있는지. → ([걸린 점], {지울 문자열: 바꿀 문자열})"""
    out, strip = [], {}
    src = ctx.material
    dup = {o for o, names in (getattr(ctx, "kr_orgs", None) or {}).items() if len(names) >= 2}
    for m in PAREN_SPEAKER.finditer(s):
        name, aff = m.group(1), m.group(2).strip()
        if re.search(r"[\d%]", aff) or not re.search(r"[가-힣A-Za-z]", aff):
            continue   # '삼성전자(005930.KS)가' · '에너지(−1.91%)와'
        if name in src and any(t in aff for t in TITLES) and korean_person(name, ctx):   # 11-20: '홍길동(대신증권 투자전략가)는'
            org = _org_of(aff)
            title = aff[len(org):].strip() if aff.startswith(org) else ""
            p = s[m.end():m.end() + 1]
            if org in dup and title:
                to = f"{org} {name} {title}"
                out.append(f"{AFFIL}국내 사람 '{name}': 같은 소속이 둘이라 '{to}'처럼 소속 · 이름 · 직함 순으로")
            else:
                to = aff
                out.append(f"{AFFIL}국내 사람 '{name}': 이름을 빼고 '{aff}'처럼 소속 · 직함만")
            strip[m.group(0) + p] = to + josa(to, p)
            continue
        toks = name.split()
        if len(toks) == 1:
            fulls = {f"{name} {y}" for y in re.findall(rf"(?<![가-힣]){re.escape(name)} ([가-힣]{{2,5}})", src)
                     if not any(PARTICLE.sub("", y).endswith(t) for t in TITLES) and PARTICLE.sub("", y) not in NOT_NAME}
            if fulls and name in src and aff.replace(" ", "") not in name:
                people = sorted(f for f in fulls if any(aff.replace(" ", "") in b.replace(" ", "") for b in _blocks_with(ctx, [f])))
                if people:
                    out.append(f"이름이 반쪽 ('{name}' → 재료에 나온 '{people[0]}'처럼 전체 이름으로)")
                    continue
            # 11-19 블로그: '이사벨(BNP 파리바)'처럼 외국 사람 이름 한 토막 → 성까지, 없으면 이름을 빼고 소속 · 직함만
            if not fulls and re.fullmatch(r"[가-힣]{2,5}", name) and foreign_name(name, ctx):
                out.append(f"{AFFIL}'{name}'은 이름 한 토막 (재료에 성까지 있으면 '이름 성({aff})'으로, 없으면 이름을 빼고 '{aff}'처럼 소속 · 직함만)")
                p = s[m.end():m.end() + 1]
                strip[m.group(0) + p] = aff + josa(aff, p)
                continue
        if not any(t in src for t in toks if len(t) >= 2) and name not in src:
            out.append(f"재료에 없는 이름 '{name}' (재료에 적힌 이름으로 쓰거나 그 문장을 뺀다)")
            continue
        blocks = _blocks_with(ctx, [name]) or _blocks_with(ctx, [toks[-1]])
        flat = aff.replace(" ", "")
        if blocks and not any(flat in b.replace(" ", "") or (keys_of(aff) and all(k in b for k in keys_of(aff))) for b in blocks):
            out.append(f"{AFFIL}'{name}'의 소속 · 직함 '{aff}'가 재료와 다름 (재료에 적힌 대로 쓰거나 괄호를 뺀다)")
            strip[m.group(0)] = name
    for m in TITLE_SPEAKER.finditer(s):
        toks = [t for t in m.group(1).split() if t not in LEAD_WORDS]
        title = m.group(2)
        base = next((t for t in TITLES if title.endswith(t)), title)
        if not toks or all(len(t) < 2 for t in toks):
            continue
        if toks[-1] in src and korean_person(toks[-1], ctx):   # 11-20: '대신증권 홍길동 투자전략가는' · '홍길동 투자전략가는'
            org = " ".join(toks[:-1])
            if not org:
                out.append(f"국내 사람 '{toks[-1]}'의 소속이 없음 (재료의 소속을 붙여 '소속 직함'으로 쓰거나 그 말을 뺀다)")
                continue
            if org not in dup:
                out.append(f"{AFFIL}국내 사람 '{toks[-1]}': 이름을 빼고 '{org} {title}'처럼 소속 · 직함만")
                strip[f"{toks[-1]} {title}"] = title
                continue
        blocks = _blocks_with(ctx, toks[:2]) or _blocks_with(ctx, toks[:1])
        if not blocks:
            if not any(t in src for t in toks if len(t) >= 2):
                out.append(f"재료에 없는 이름 '{' '.join(toks)}' (재료에 적힌 이름으로 쓰거나 그 문장을 뺀다)")
            continue
        if not any(base in b for b in blocks):
            out.append(f"{AFFIL}'{' '.join(toks)}'의 직함 '{title}'이 재료에 없음 (재료에 적힌 대로 쓰거나 직함을 뺀다)")
            strip[f"{toks[-1]} {title}"] = toks[-1]
    if not out and SPEECH_END.search(s.strip()) and not PAREN_SPEAKER.search(s) and not TITLE_SPEAKER.search(s):
        m = re.match(r"^(.{2,40}?)(?:은|는)\s", s.strip())   # 기관 · 매체가 말한 것으로 쓴 문장
        via = re.search(r"고 ((?:[^\s]+ )?[^\s]+?)(?:이|가) [가-힣]+니다[.。]?$", s.strip())   # '…라고 CNBC가 전했습니다'면 말한 곳은 CNBC
        if m or via:
            toks = [PARTICLE.sub("", t) for t in (via.group(1) if via else m.group(1)).split() if t not in LEAD_WORDS]
            who = next((t for t in toks if len(t) >= 2 and t in src), toks[-1] if toks else "")
            m = via or m
            if len(who) >= 2 and who not in src:
                out.append(f"재료에서 이 말을 한 곳을 찾지 못함 ('{who}'는 재료에 없음. 재료의 이름 · 채널로 쓰거나 그 문장을 뺀다)")
            elif len(who) >= 2:
                ks = keys_of(s[m.end():])
                if ks and not any(len([k for k in ks if k in b]) >= 2 for b in _blocks_with(ctx, [who])):
                    out.append(f"{SOFT}'{who}'가 이 말을 했는지 재료에서 확인되지 않음")
    return out, strip


def foreign_name(name, ctx):
    """그 이름이 나온 영상이 모두 외국 방송(원래 제목에 한글이 없음)이면 외국 사람 → 한 토막 이름은 성이 빠진 것."""
    hit = [it for n, it in enumerate(ctx.items, 1) if name in _video_block(ctx, n)]
    return bool(hit) and all(not re.search(r"[가-힣]", str(it.get("title") or "")) for it in hit)


def _video_block(ctx, n):
    if not hasattr(ctx, "_vblocks"):
        ctx._vblocks = {i: material_text(ctx.items, {i}) for i in range(1, len(ctx.items) + 1)}
    return ctx._vblocks.get(n, "")


def josa(word, p):
    """word 뒤에 붙일 조사 p (은/는 · 이/가)를 받침에 맞춘다. 마지막 글자가 한글이 아니면 그대로."""
    c = (word or " ")[-1]
    if not ("가" <= c <= "힣") or p not in ("은", "는", "이", "가"):
        return p
    has = (ord(c) - 0xAC00) % 28 != 0
    return {"은": "은", "는": "은", "이": "이", "가": "이"}[p] if has else {"은": "는", "는": "는", "이": "가", "가": "가"}[p]


# ---------- 누구나 아는 인물은 이름만 (54절 Q45, 사용자 12-02: '도널드 트럼프(미국 대통령)' → '도널드 트럼프') ----------
# 12-06 사용자: 다시 직함을 붙인다 — 괄호 없이 '이름 직함' ('트럼프 대통령', '푸틴 대통령', '젠슨 황 CEO').
# 검사 단계(story_out)에서는 지금처럼 떼고(직함 검사가 재료에 없는 'CEO'를 지우지 않게), 검사가 끝난 뒤 story_doc에서 famous_titled로 붙인다.
# (이름 표기들, 앞에 붙는 나라 · 회사, 직함들, 붙일 직함). 직함이 소식 자체인 말('취임 · 사임 · 복귀')과 '전 대통령'은 그대로 둔다
_BOSS = ["최고경영자\\(CEO\\)", "최고경영자", "CEO", "공동 창업자", "창업자", "이사회 의장", "회장"]
FAMOUS = [
    (["도널드 트럼프", "트럼프"], ["미국"], ["대통령"], "대통령"),
    (["시진핑"], ["중국"], ["국가주석", "주석"], "국가주석"),
    (["블라디미르 푸틴", "푸틴"], ["러시아"], ["대통령"], "대통령"),
    (["김정은"], ["북한"], ["국무위원장", "노동당 총비서", "총비서", "위원장"], "국무위원장"),
    (["이재명"], ["한국", "대한민국"], ["대통령"], "대통령"),
    (["볼로디미르 젤렌스키", "젤렌스키"], ["우크라이나"], ["대통령"], "대통령"),
    (["베냐민 네타냐후", "네타냐후"], ["이스라엘"], ["총리"], "총리"),
    (["일론 머스크", "머스크"], ["테슬라", "스페이스X", "xAI"], _BOSS, "CEO"),
    (["젠슨 황"], ["엔비디아"], _BOSS, "CEO"),
    (["팀 쿡"], ["애플"], _BOSS, "CEO"),
    (["마크 저커버그", "저커버그"], ["메타"], _BOSS, "CEO"),
    (["샘 올트먼", "올트먼", "샘 알트먼", "알트먼"], ["오픈AI", "OpenAI"], _BOSS, "CEO"),
    (["워런 버핏", "버핏"], ["버크셔 해서웨이", "버크셔"], _BOSS, "회장"),
    (["제프 베이조스", "베이조스"], ["아마존", "블루오리진"], _BOSS, "창업자"),
    (["빌 게이츠"], ["마이크로소프트", "MS"], _BOSS, "창업자"),
    (["이재용"], ["삼성전자", "삼성"], _BOSS, "회장"),
]
_NEWS = r"\s*(?:취임|당선|사임|복귀|퇴임|퇴진|선출|지명|재선|임기|해임|교체|선임|내정)"   # 자리가 소식인 말
_JOSA = r"(이라는|이라고|이라며|라는|라고|으로|에게|은|는|이|가|을|를|과|와|로|의|도|만|에)(?![가-힣])"
_EDGE = r"(?<![가-힣A-Za-z])"


def _alt(xs):
    return "|".join(sorted((x if "\\" in x else re.escape(x) for x in xs), key=len, reverse=True))


def _famous_patterns():
    pats = []
    for names, orgs, titles, _ in FAMOUS:
        n, tp = _alt(names), rf"(?:(?:{_alt(orgs)}) ?)?(?:{_alt(titles)})"
        pats += [
            # '트럼프(미국 대통령)는' · '젠슨 황(엔비디아 CEO)이'
            re.compile(rf"{_EDGE}({n})\s*\((?!전\s)[^()\d]{{1,25}}\)(?!{_NEWS})(?:{_JOSA})?"),
            # '트럼프 미국 대통령이' · '젠슨 황 엔비디아 CEO는'
            re.compile(rf"{_EDGE}({n}) {tp}(?![가-힣A-Za-z(])(?!{_NEWS})()"),
            re.compile(rf"{_EDGE}({n}) {tp}{_JOSA}(?!{_NEWS})"),
            # '미국 대통령 트럼프는' · '엔비디아 CEO 젠슨 황이' ('전 미국 대통령 트럼프'는 그대로)
            re.compile(rf"(?<!전 ){_EDGE}{tp} ({n})(?=$|[^가-힣A-Za-z]|{_JOSA.replace('(', '(?:', 1)})()"),
        ]
    return pats


def _josa_any(word, p):
    """josa()에 을/를 · 과/와 · (으)로 · (이)라는 까지."""
    if not p:
        return ""
    c = (word or " ")[-1]
    if not ("가" <= c <= "힣"):
        return p
    jong = (ord(c) - 0xAC00) % 28
    has = jong != 0
    pair = {"은": ("은", "는"), "는": ("은", "는"), "이": ("이", "가"), "가": ("이", "가"), "을": ("을", "를"), "를": ("을", "를"),
            "과": ("과", "와"), "와": ("과", "와"), "이라는": ("이라는", "라는"), "라는": ("이라는", "라는"),
            "이라고": ("이라고", "라고"), "라고": ("이라고", "라고"), "이라며": ("이라며", "라며")}
    if p in ("으로", "로"):
        return "으로" if has and jong != 8 else "로"   # ㄹ 받침은 '로'
    return pair[p][0 if has else 1] if p in pair else p


def famous_plain(t):
    """누구나 아는 인물 앞뒤의 직위 · 직함을 떼고 조사를 이름 받침에 맞춘다 ('트럼프 미국 대통령이' → '트럼프가')."""
    if not isinstance(t, str) or not t:
        return t
    if not hasattr(famous_plain, "pats"):
        famous_plain.pats = _famous_patterns()
    def one(m):
        if re.search(r"(?<![가-힣])전 (?:\S+ )?$", m.string[max(0, m.start() - 12):m.start()]):
            return m.group(0)   # '전 미국 대통령 트럼프' — 지금 자리가 아님
        return m.group(1) + _josa_any(m.group(1), m.group(2) or "")
    for p in famous_plain.pats:
        t = p.sub(one, t)
    return t


def famous_titled(t):
    """검사가 끝난 글에서 누구나 아는 인물 뒤에 직함을 붙인다 ('트럼프가' → '트럼프 대통령이', '젠슨 황의' → '젠슨 황 CEO의').
    famous_plain을 거친 글이라 이름은 맨 이름이다. 이름 바로 뒤에 조사가 올 때만 붙인다
    ('트럼프 행정부' · '트럼프 관세' · '트럼프, 시진핑 회담' · '트럼프 대통령 취임' · '트럼프 전 대통령'은 그대로)."""
    if not isinstance(t, str) or not t:
        return t
    if not hasattr(famous_titled, "pats"):
        famous_titled.pats = [(re.compile(rf"(?<!전 ){_EDGE}({_alt(names)}){_JOSA}"), title)
                              for names, _, _, title in FAMOUS]
    for p, title in famous_titled.pats:
        say = "씨이오" if title == "CEO" else title   # 'CEO가' · 'CEO는' (받침 없이 읽음)
        t = p.sub(lambda m: f"{m.group(1)} {title}" + _josa_any(say, m.group(2) or ""), t)
    return t


def famous_walk(x):
    """AI 답(JSON)의 모든 글자 칸에 famous_plain."""
    if isinstance(x, str):
        return famous_plain(x)
    if isinstance(x, list):
        return [famous_walk(y) for y in x]
    if isinstance(x, dict):
        return {k: famous_walk(v) for k, v in x.items()}
    return x


def raw_numbers(ctx):
    """원본 대조용 (11-19 블로그: 묶음에 없는 숫자는 수집기가 원본과 대조). 영상마다 요약 숫자 · 자막 숫자, 묶음 숫자."""
    if hasattr(ctx, "_raw"):
        return ctx._raw
    import store
    import summarize
    store.init()
    vids, subs = {}, {}
    for n, it in enumerate(ctx.items, 1):
        vids[n] = summarize.source_numbers(_video_block(ctx, n))
        try:
            t = store.get_transcript_text(it["id"])
        except Exception:   # 읽기 실패는 대조 못 함으로 둔다
            t = None
        subs[n] = summarize.source_numbers(t) if t else None
    brief = summarize.source_numbers(ctx.briefing_json) + [(k, abs(v)) for v in _json_numbers(ctx.briefing) for k in ("n", "%")]
    ctx._raw = {"videos": vids, "subs": subs, "brief": brief,
                "missing": sum(1 for v in subs.values() if v is None)}
    if ctx.log:
        ctx.log(f"원본 대조: 영상 {len(subs)}개 중 자막 없음 {ctx._raw['missing']}개")
    return ctx._raw


def raw_number_problem(s, ctx):
    """묶음에 없는 숫자가 그 숫자를 요약에 담은 영상의 자막(원본)에도 있는지. 없으면 그 숫자."""
    import summarize
    raw = raw_numbers(ctx)

    def has(v, kind, xs):
        return any(k == kind and abs(v - x) <= max(abs(x), 1e-9) * 0.02 for k, x in xs)
    for kind, v in summarize._vals(s, hedge_check.KO_NUM, hedge_check.KO_UNIT, skip_dates=True):
        if small_count(s, kind, v) or has(v, kind, raw["brief"]):
            continue   # 작은 정수는 안 봄 · 묶음 숫자는 블로그가 대조
        vids = [n for n, xs in raw["videos"].items() if has(v, kind, xs)]
        if vids and not any(raw["subs"][n] is None or has(v, kind, raw["subs"][n]) for n in vids):
            return f"{v:g}{'%' if kind == '%' else ''}"
    return None


# ---------- 묶음 칸 대조 (12-01 블로그 요청) ----------
# 블로그 발행기는 지수 줄 · 업종 표만 대조한다. 본문의 숫자는 '묶음 어딘가에 있는 숫자'면 통과해서
# 다른 종목 값을 붙이거나 오름 · 내림이 뒤집혀도 몰랐다 → 지수 · 업종 · 종목 이름 뒤에 붙은 등락은 그 칸 값과 부호까지 맞아야 한다.
# 묶음에 그 칸이 없는 이름(방송에만 나온 종목)은 여기서 보지 않는다 (재료 · 자막 대조 그대로)
FIELD_TAG = "[묶음 칸] "
FIELD_LOG_UNTIL = "2026-12-07"   # 이날까지(첫 일주일) 걸린 문장 수와 고쳐 쓴 결과를 쓰는 과정(trials)에 따로 남긴다
INDEX_ALIAS = {"나스닥 종합": ["나스닥"], "나스닥 종합지수": ["나스닥"], "다우존스": ["다우"], "S&P 500": ["S&P500", "S&P"],
               "러셀 2000": ["러셀"]}
FIELD_NUM = re.compile(r"(?<![\w.,])([+\-−▲▼]?)\s?(\d[\d,]*(?:\.\d+)?)\s*(%p|%|퍼센트|포인트|pt)?")
_FILL = r"^\s*(?:넘게|가까이|안팎|이상|가량|정도|씩|대|나|이나|가|이|씩이나)?\s*"
UP_AFTER = re.compile(_FILL + r"(?:올|오른|오르|상승|급등|뛰|뛴|반등|강세|치솟|오름)")
DOWN_AFTER = re.compile(_FILL + r"(?:내리|내린|내렸|내려|내림|하락|급락|떨어|빠지|빠진|빠졌|밀리|밀린|밀렸|약세|후퇴|주저앉|미끄러)")
CLOSE_AFTER = re.compile(r"^\s*(?:포인트|pt)?\s*(?:에|로|으로|선에서)\s*(?:마감|장을 마|거래를 마|마쳤|끝났|끝냈)")


def field_entries(ctx):
    """묶음 close의 지수 · 업종 · 종목 → [(이름, {label, chg, close})]. 긴 이름부터 (에코프로비엠이 에코프로보다 먼저)."""
    if hasattr(ctx, "_fields"):
        return ctx._fields
    close = (ctx.briefing or {}).get("close") or {}
    out = []

    def add(names, label, x):
        try:
            chg = float(x.get("chg_pct"))
        except (TypeError, ValueError):
            return
        try:
            lvl = float(x.get("close")) if x.get("close") is not None else None
        except (TypeError, ValueError):
            lvl = None
        e = {"label": label, "chg": chg, "close": lvl}
        for n in dict.fromkeys(" ".join(str(n).split()) for n in names if n):
            if len(n) >= 2:
                out.append((n, e))
    for x in close.get("indices") or []:
        nm = str(x.get("name") or "").strip()
        add([nm, nm.replace(" ", ""), *INDEX_ALIAS.get(nm, [])], nm, x)
    for x in close.get("sectors") or []:
        nm = str(x.get("name") or "").strip()
        add([nm], f"{nm} 업종", x)
    for x in close.get("movers") or []:
        nm, t = str(x.get("name") or "").strip(), str(x.get("ticker") or "").strip().upper()
        add([nm, t if re.fullmatch(r"[A-Z][A-Z.]{1,5}", t) else ""], nm or t, x)
    out.sort(key=lambda p: len(p[0]), reverse=True)
    ctx._fields = out
    return out


def field_number_problem(s, ctx):
    """지수 · 업종 · 종목 이름 바로 뒤 숫자가 묶음 그 칸 값(등락률 · 마감 지수 · 포인트)과 다르거나 부호가 반대면 그 까닭."""
    fields = field_entries(ctx)
    if not fields:
        return None
    spans = []   # (시작, 끝, 칸) — 이름이 겹치면 긴 것만
    for name, e in fields:
        for m in re.finditer(rf"(?<![가-힣A-Za-z0-9&]){re.escape(name)}", s):
            if not any(a < m.end() and m.start() < b for a, b, _ in spans):
                spans.append((m.start(), m.end(), e))
    if not spans:
        return None
    spans.sort(key=lambda x: x[0])
    for m in FIELD_NUM.finditer(s):
        sign, num, unit = m.group(1), m.group(2), (m.group(3) or "")
        if unit == "%p" or any(a <= m.start(2) < b for a, b, _ in spans):   # '%p' · 'S&P 500'의 500은 등락이 아님
            continue
        before = [x for x in spans if x[1] <= m.start()]
        if not before or m.start() - before[-1][1] > 40:
            continue
        e = before[-1][2]
        v = float(num.replace(",", ""))
        after = s[m.end():m.end() + 14]
        way = (1 if sign in "+▲" and sign else -1 if sign in "-−▼" and sign else
               1 if UP_AFTER.search(after) else -1 if DOWN_AFTER.search(after) else 0)
        chg = e["chg"]
        if unit in ("%", "퍼센트"):
            if not way:   # 방향 말 없는 %는 등락이 아닐 수 있다 ('매출 20%')
                continue
            ctx.field_n = getattr(ctx, "field_n", 0) + 1
            if abs(v - abs(chg)) > max(0.051, abs(chg) * 0.02):
                return f"{FIELD_TAG}{e['label']} 등락은 묶음에서 {_move(chg)}인데 글에는 {num}%"
        elif unit in ("포인트", "pt"):
            if not way or not e["close"] or not chg:
                continue
            ctx.field_n = getattr(ctx, "field_n", 0) + 1
            pts = e["close"] - e["close"] / (1 + chg / 100)
            if abs(v - abs(pts)) > max(0.6, abs(pts) * 0.02):
                return f"{FIELD_TAG}{e['label']} 등락폭은 묶음 값으로 약 {abs(pts):,.2f}포인트인데 글에는 {num}포인트"
        elif e["close"] and v >= 100 and CLOSE_AFTER.search(after):
            ctx.field_n = getattr(ctx, "field_n", 0) + 1
            if abs(v - e["close"]) > e["close"] * 0.002:
                return f"{FIELD_TAG}{e['label']} 마감은 묶음에서 {e['close']:,.2f}인데 글에는 {num}"
            continue
        else:
            continue
        if way and round(chg, 2) and (way > 0) != (chg > 0):
            return f"{FIELD_TAG}{e['label']}{josa(e['label'], '은')} 묶음에서 {_move(chg)}인데 글에는 반대 방향"
    return None


def recheck(day, slot, log=print):
    """12-01: 지난 시험(dry) 글을 모델 없이 묶음 칸 대조만 다시 해 본다. trials에 남은 마지막 시험 글의 JSON을 읽는다.
    공개 로그에는 대조 수 · 걸림 수 · 걸린 까닭만 (문장은 둘째 인자)."""
    import store
    key, title = f"{day}-{slot}", f"시황 해설 {day}-{slot} 시험 (dry)"
    db = store.init()
    docs = sorted((d for d in db.collection("trials").where("title", "==", title).stream()),
                  key=lambda d: (d.to_dict() or {}).get("createdAt"), reverse=True)
    if not docs:
        log(f"다시 대조 {key}: 시험 글 없음")
        return None
    parts = sorted(docs[0].reference.collection("parts").stream(), key=lambda p: p.id)
    text = "".join((p.to_dict() or {}).get("text", "") for p in parts)
    at = text.rfind("\n{\n")
    doc = json.loads(text[at + 1:text.rindex("}") + 1]) if at >= 0 else None
    if not doc or doc.get("status") == "skip":
        log(f"다시 대조 {key}: 시험 글이 없거나 skip")
        return None

    class C:
        pass
    ctx = C()
    ctx.briefing, ctx.field_n = load_briefing(day, slot, log), 0
    units = [doc.get("title", ""), doc.get("summary", "")] + sentences(doc.get("overview")) + [doc.get("takeaway", "")]
    for d in doc.get("drivers") or []:
        units += [d.get("heading", "")] + sentences(d.get("body"))
    hits = []
    for s in filter(None, units):
        x = field_number_problem(unmark(s), ctx)
        if x:
            hits.append((x, s))
    log(f"다시 대조 {key}: 대조 {ctx.field_n}개 · 걸림 {len(hits)}개 (시험 글 {docs[0].id})")
    for x, s in hits:
        log(f"  - {x}:", s)
    return ctx.field_n, hits


def field_hits(found):
    """story_problems 결과 중 묶음 칸 대조에 걸린 문장들 (로그용)."""
    return [x for x, _, pr in found if any(y.startswith(FIELD_TAG) for y in pr)]


def story_replace(out, old, new):
    for k in ("summary", *STORY_PARAS):
        out[k] = out[k].replace(old, new)
    for d in out["drivers"]:
        d["body"] = d["body"].replace(old, new)


def story_problems(out, ctx):
    """[(문장, 제목인가, [걸린 점])]. 제목 · 소제목은 title 규칙으로 본다."""
    units = [(out["title"], True)] + [(d["heading"], True) for d in out["drivers"]] + [(out["summary"], False)]
    one = out["takeaway"]   # 18절 Q19: 핵심 한 줄(28절부터 takeaway)도 제목 칸처럼 비위 낱말을 넣지 않는다
    units += [(x, False) for k in STORY_PARAS for x in sentences(out[k])]
    units += [(x, False) for d in out["drivers"] for x in sentences(d["body"])]
    prose = {x for x, title in units if not title}   # 문장으로 쓰는 칸만 '-습니다'체를 본다 (관전 포인트 · 표는 구절)
    ctx.kr_orgs = korean_orgs([unmark(x) for x in prose], ctx)   # 11-20: 같은 소속 국내 사람이 둘 이상인지
    units += [(x, False) for x in out["checks"]] + [(x["check"], False) for x in out["sectors"]]
    lists = set(out["checks"]) | {x["check"] for x in out["sectors"]}   # 관전 포인트 · 업종 표 구절 (묶음 칸 대조는 안 함)
    ctx.field_n = 0   # 이번 검사에서 묶음 칸과 대조한 숫자 수 (12-01: '맞아서 통과'와 '대조할 숫자 없음'을 가르려고)
    found = []
    for s, title in units:
        mark, s = s, unmark(s)   # 28절: 검사는 강조 표시를 뗀 글로. 걸린 문장은 원래(표시 있는) 글로 돌려준다
        p = sentence_problems(s, ctx, title, STORY_FORBIDDEN)
        if mark not in lists:   # 12-01: 지수 · 업종 · 종목 이름 뒤 숫자는 묶음 그 칸 값 · 부호와 맞아야 한다
            x = getattr(ctx, "field_check", field_number_problem)(s, ctx)   # 주간 편은 주간 · 요일별 값 (weekly.py)
            if x:
                p.append(x)
        if not any(x.startswith("재료에 없는 숫자") for x in p):
            x = raw_number_problem(s, ctx)
            if x:
                p.append(f"원본(자막)에서 확인되지 않는 숫자 {x} (요약에만 있음)")
        if s == one and ALLEGATION.search(s):
            p.append(f"핵심 한 줄에 '{ALLEGATION.search(s).group()}' 같은 말을 넣지 않는다")
        if s == one and (TAKEAWAY_LEAD.search(s) or SHOWS_END.search(s.strip())):
            p.append("takeaway가 혼자 읽히지 않음 ('이는 · 이처럼'으로 시작하거나 '…보여줍니다'로 끝남)")
        if s == one and re.search(r"\d", s):
            p.append(f"{SOFT}takeaway에 숫자를 넣지 않는다")
        if mark in prose and not POLITE_END.search(s.strip()):
            p.append("'-습니다'체가 아님 ('내렸다'를 '내렸습니다'로)")
        if not title and ADVICE_END.search(s.strip()):
            p.append("독자에게 권하는 말투 ('…해야 한다')")
        if mark in prose:
            sp, strip = speaker_problems(s, ctx)
            p += sp
            for a, b in strip.items():
                ctx.strips.setdefault(mark, {})[a] = b
        m = CLICHE.search(s)
        if m and not p:
            p.append(f"{SOFT}상투어 '{m.group()}'를 쉬운 말로")

        if p:
            found.append((mark, title, p))
    return found + length_problems(out, ctx) + (ctx.doc_check(out) if getattr(ctx, "doc_check", None) else [])   # 주간 미리 보기: 일정 빠짐 (weekly.py)


def length_problems(out, ctx=None):
    """28절 길이: 한눈에 보기 3문장 · 변수 3문장(많아도 4) · 다 합쳐 800 ~ 1,000자. 넘친 문단만 고쳐 쓰게 (빼지는 않음 → SOFT).
    주간 편은 ctx.shape 의 문단 · 글 길이를 따른다 (69절: 돌아보기 변수 6~7문장 · 1,100~1,400자)."""
    shape = getattr(ctx, "shape", None) or {}
    most_d, want, top = shape.get("driver_most", 4), shape.get("driver_want", "3문장"), shape.get("len_max", STORY_LEN[1])
    paras = [("overview", out["overview"], 4)] + [(f"변수 '{d['heading']}'", d["body"], most_d) for d in out["drivers"]]
    total = sum(len(unmark(t)) for _, t, _ in paras) + len(out["takeaway"])
    found = []
    for name, t, most in paras:
        n = len(sentences(t))
        if n > most:
            found.append((t, False, [f"{SOFT}문단이 김: {name} {n}문장 → {want if name != 'overview' else '3문장'}으로"]))
    if total > top + 100 and not found:   # 문장 수는 맞는데 긴 경우: 가장 긴 문단 하나만
        name, t, _ = max(paras, key=lambda x: len(unmark(x[1])))
        found.append((t, False, [f"{SOFT}글 전체 {total}자 ({'800' if top == STORY_LEN[1] else '1,100'}~{top:,}자) → {name} 문단을 줄인다"]))
    return found


def near_numbers(s, ctx):
    """로그용: 숫자가 걸린 문장이면 재료에서 가장 가까운 숫자."""
    import summarize
    x = bad_number(s, ctx.numbers)
    if not x:
        return ""
    kind = "%" if x.endswith("%") else "n"
    return f" (재료의 가까운 숫자: {summarize._near(kind, float(x.rstrip('%')), ctx.numbers)})"


def story_drop(out, found):
    bad = {s for s, _, _ in found}
    for k in STORY_PARAS:
        out[k] = " ".join(x for x in sentences(out[k]) if x not in bad)
    for d in out["drivers"]:
        d["body"] = " ".join(x for x in sentences(d["body"]) if x not in bad)
    out["checks"] = [x for x in out["checks"] if x not in bad]
    out["sectors"] = [x for x in out["sectors"] if x["check"] not in bad]
    if out["summary"] in bad:
        out["summary"] = unmark(sentences(out["overview"])[0]) if out["overview"] else ""
    return out


def story_compose(day, slot, items, briefing, model=None, log=print, deadline=None, budget=STORY_BUDGET):
    """재료 → columns 문서 칸 (status 제외). 쓰지 않을 편이면 Skip.

    호출: 글 전체 1번 → 걸린 문장만 고쳐 쓰기 최대 2번 → 그래도 남으면 그 문장을 뺀다. 틀이 어긋나면 처음부터 (STORY_REWRITES).
    호출이 안 되면 바퀴로 (81절): 기본 모델 1번 → STORY_FALLBACK 1번 → ROUND_GAP_SEC 쉬고 다음 바퀴, 마감(deadline) 안에서만.
    빨리 돌아온 503뿐인 바퀴는 QUICK_GAPS 만큼만 쉬고 바로 다음 바퀴 (83절).
    키마다 편당 요청 budget번까지. model을 따로 주면 그 모델만."""
    if briefing and briefing.get("session") == "closed":
        raise Skip("휴장")
    if not items:
        raise Skip("영상 없음")
    ctx = Ctx(day, slot, items, briefing, log)
    log(f"장: {ctx.label} · 중심 사건:", ctx.center['text'] if ctx.center else '없음')
    ctx.strips = {}
    ctx.driver_cands = driver_candidates(items, briefing, ctx.market, log)
    ctx.shape = day_shape(briefing, ctx.driver_cands, log)
    common = _common(ctx)
    common["rules"] = STORY_RULES.format(numbers_rule=common["numbers_rule"])
    sectors_rule = ("3~5개, 블로그 데이터에 있는 업종만. 등락 숫자는 따로 붙이니 쓰지 않는다." if ctx.shape["table"] else
                    "오늘은 업종 사이 차이가 작아 표를 넣지 않는다. 빈 배열.")
    cands = "\n".join(f"- {c['text']}" for c in ctx.candidates if not c["must"]) or "(없음)"
    has_first = any(c["must"] for c in ctx.candidates)
    checks_rule = ("장 시작 줄(지난밤 장 뒤 첫 반응)은 따로 들어가니 쓰지 않는다. " if has_first else "") + \
        "다음 장과 이어지지 않는 일정은 고르지 않는다. 고를 것이 없으면 빈 배열."
    done = [e["name"] for e in ctx.schedule if e.get("done") and e.get("kind") == "EARNINGS"]
    drivers_rule = ctx.shape["rule"]
    if done:   # 11-18 시험: 장 마감 뒤 나온 엔비디아 실적이 글 끝에 묻힘
        names = " · ".join(done)
        drivers_rule += (f" 일정 표에서 '이미 발표됨'인 {names}은 지수 마감 뒤에 나와 지수 흐름에는 반영되지 않았지만 다음 장의 큰 재료다."
                         " 재료에 그 결과가 있으면 overview 첫 문장이나 2번째 문장에서 결과(재료에 적힌 숫자 · 표현만)와 시간 외 주가 반응(재료에 있을 때만)을 쓰고,"
                         " 그 회사와 이어지는 변수 문단도 그 결과로 시작한다. 재료에 결과가 없으면 '발표됐다'는 사실만 쓰고 결과를 짐작하지 않는다.")
        checks_rule += f" {names} 발표 뒤 첫 반응을 한 줄 넣는다 (예: '{done[0]} 뒤 반도체주 — 실적 결과가 주가로 이어지는지')."
    prompt = STORY_PROMPT.format(**common, label=ctx.label, points_title=points_title(day, slot), candidates=cands,
                                 checks_rule=checks_rule, sectors_rule=sectors_rule,
                                 drivers_rule=drivers_rule,
                                 driver_cands="\n".join(c["text"] for c in ctx.driver_cands) or "(없음 → 재료에서 직접 고른다, cand는 0)")
    out, _, keys, m = story_write(ctx, prompt, model, log, deadline, budget)
    return story_doc(ctx, out, keys, m, log)


def story_write(ctx, prompt, model=None, log=print, deadline=None, budget=STORY_BUDGET):
    """프롬프트 → 검사를 마친 글 (out, 마지막 AI 답 raw, keys, 글을 쓴 모델). 주간 편(weekly.py)도 같이 쓴다."""
    import time
    m = model or STORY_MODEL
    if m.startswith("nvidia:"):
        config.LLM_PROVIDER, config.NVIDIA_MODEL = "nvidia", m.split(":", 1)[1]
    config.GEMINI_TEXT_MODEL, config.GEMINI_TEXT_FALLBACK = m, "off"
    keys, main_key = story_keys(), config.GEMINI_API_KEY
    import transcribe
    config.GEMINI_CALL_TIMEOUT_SEC, transcribe._client = STORY_TIMEOUT_SEC, None   # 81절: 요청 하나 5분까지만 기다림
    started, rewrites, rounds = time.monotonic(), 0, 1
    # 81절: 61절 다시 쓰기(NO_WAIT)도 한 바퀴 = Hydrogen 1 → 3.6 Flash 1 (그전에는 Hydrogen만)
    fb = STORY_FALLBACK if not model and config.LLM_PROVIDER != "nvidia" and STORY_FALLBACK != m else None
    if fb and RETRY_FB_CAPS is not None and not any(RETRY_FB_CAPS.values()):
        fb = None   # 다시 쓰기: 오늘 3.6 Flash 시황 몫을 다 씀
    cur, fb_out, main_out = m, False, False   # cur: 지금 쓰는 모델 · *_out: 그 모델 상한을 다 씀
    quick, slow = 0, False   # 83절: 짧게 쉬고 돈 바퀴 수 · 이 바퀴에 빨리 돌아온 503이 아닌 실패(504 · 응답 없음 · 한도)가 있었나

    def call(prompt, what):
        if cur == m:
            return story_call(prompt, f"{what} {m}", keys, log, budget, "used", None if m.startswith("nvidia:") else m)
        return story_call(prompt, f"{what} {cur}", keys, log, STORY_FALLBACK_BUDGET, "fb", cur)

    def late(extra=0):
        return deadline is not None and datetime.now(config.KST) + timedelta(seconds=extra) > deadline
    while True:
        if late():
            config.GEMINI_API_KEY = main_key
            raise Skip("마감 넘김")
        try:
            raw = call(prompt, "이어 쓰는 글")
            out = story_ok(story_out(raw, ctx))
            found = story_problems(out, ctx)
            trail, extra = [("처음", field_hits(found), ctx.field_n)], 0   # 12-01 묶음 칸 대조: 첫 일주일 걸린 문장 수 · 고쳐 쓴 결과를 남긴다
            for turn in (1, 2):   # 문단 첫 문장이 빠지면 글이 끊기므로 두 번까지 고쳐 쓰게 한다 (11-17 시험)
                if not found:
                    break
                if all(all(y.startswith(FIELD_TAG) for y in pr) for _, _, pr in found):
                    extra += 1   # 묶음 칸 대조가 아니었으면 부르지 않았을 고쳐 쓰기
                log(f"  {cur}: 걸린 문장 {len(found)}개 → 그 문장만 고쳐 쓰게 함 ({turn}번째)")
                for x, _, pr in found:
                    log(f"    - {' · '.join(pr)}:", f"{near_numbers(x, ctx)} {x}")
                probs = "\n".join(f'- "{x}" → {" · ".join(pr)}' for x, _, pr in found)
                try:
                    raw2 = call(STORY_FIX_PROMPT.format(problems=probs, draft=json.dumps(raw, ensure_ascii=False)),
                                "이어 쓰는 글 고쳐 쓰기")
                    out2 = story_ok(story_out(raw2, ctx))
                except ValueError as e:   # 고쳐 쓴 글의 틀이 어긋남 → 처음 쓴 글에서 걸린 문장만 뺀다
                    log(f"  {cur}: 고쳐 쓴 글이 틀에 안 맞음 ({e}) → 처음 쓴 글에서 걸린 문장만 뺌")
                    break
                except llm.LLMError as e:   # 81절: 고쳐 쓰기가 막혀도 다 쓴 글은 버리지 않는다 → 걸린 문장만 뺀다
                    log(f"  {cur}: 고쳐 쓰기 호출 실패 ({e}) → 처음 쓴 글에서 걸린 문장만 뺌")
                    break
                raw, out = raw2, out2
                found = story_problems(out, ctx)
                trail.append((f"{turn}번째 고쳐 쓰기 뒤", field_hits(found), ctx.field_n))
            if ctx.day <= FIELD_LOG_UNTIL:   # 숫자만이라 공개 로그에도 찍힌다. 걸린 문장은 둘째 인자 (trials에만)
                log("  묶음 칸 대조: " + " → ".join(f"{w} 대조 {n}개 · 걸림 {len(xs)}개" for w, xs, n in trail)
                    + ((" (남은 문장은 뺌 · 제목이면 처음부터 다시 씀)" if trail[-1][1] else " (고쳐 써서 모두 풀림)")
                       if any(xs for _, xs, _ in trail) else "")
                    + f" · 이 검사 때문에 늘어난 고쳐 쓰기 호출 {extra}번")
                for w, xs, _ in trail:
                    for x in xs:
                        log(f"    묶음 칸 대조 [{w}]:", x)
            for x, _, pr in found:
                if all(y.startswith(SOFT) for y in pr):
                    log(f"    그대로 둠 ({' · '.join(pr)}):", x)
            found = [f for f in found if not all(y.startswith(SOFT) for y in f[2])]
            for x, _, pr in found:
                if all(y.startswith((AFFIL, SOFT)) for y in pr):
                    new = x
                    for a, b in (ctx.strips.get(x) or {}).items():
                        new = new.replace(a, b)
                    log(f"    소속 · 직함만 지움 ({' · '.join(pr)}):", x)
                    story_replace(out, x, new)
            found = [f for f in found if not all(y.startswith((AFFIL, SOFT)) for y in f[2])]
            if found:
                if any(title for _, title, _ in found):
                    raise ValueError("제목 · 소제목에 걸린 점 남음: " + " · ".join(x for x, t, _ in found if t))
                for x, _, pr in found:
                    log(f"    문장 뺌 ({' · '.join(pr)}):", x)
                out = story_ok(story_drop(out, found))
            break
        except llm.LLMError as e:   # 81절 Q81-1: 이 모델이 안 됨 (혼잡 · 모든 키 한도 · 상한) → 이 바퀴의 다음 모델, 다 안 되면 쉬고 다음 바퀴
            if cur == m:
                main_out = main_out or isinstance(e, OutOfBudget)
            else:
                fb_out = fb_out or isinstance(e, OutOfBudget)
            slow = slow or not (quick_busy(e) or isinstance(e, OutOfBudget))
            if cur == m and fb and not fb_out and not late():
                log(f"  {m}: 호출 실패 ({e}) → {'혼잡이라 ' if llm.congested(e) else ''}이 바퀴는 {fb}로")
                cur = fb
                continue
            log(f"  {cur}: 호출 실패 ({e}) → {rounds}번째 바퀴 끝")
            all_out = main_out and (not fb or fb_out)
            waited = (time.monotonic() - started) / 60
            if not slow and not all_out and quick < len(QUICK_GAPS) and not late(QUICK_GAPS[quick] + ROUND_NEED_SEC):
                gap = QUICK_GAPS[quick]   # 83절 Q83-1: 503이 바로 돌아온 바퀴 → 짧게 쉬고 다른 키부터 다시 (다시 쓰기 실행도)
                keys.append(keys.pop(0))
                cur, quick, rounds = (fb if main_out else m), quick + 1, rounds + 1
                log(f"  503이 바로 돌아옴 → {gap}초 쉬고 {rounds}번째 바퀴 ({cur}부터, 짧은 바퀴 {quick}/{len(QUICK_GAPS)})")
                time.sleep(gap)
                continue
            if NO_WAIT or all_out or late(ROUND_GAP_SEC + ROUND_NEED_SEC) or \
                    (deadline is None and waited + ROUND_GAP_SEC / 60 > STORY_WAIT_MIN):
                config.GEMINI_API_KEY = main_key
                why = ("요청 상한" if all_out else "이번 실행은 한 바퀴만 (다음 바퀴는 다음 실행)" if NO_WAIT
                       else "마감 전에 다음 바퀴를 돌 시간 없음" if deadline is not None else f"{waited:.0f}분 기다림")
                log(f"  호출이 안 됨 · {why} → 그 편 건너뜀")
                raise Skip("호출 실패") from e
            keys.append(keys.pop(0))   # 다음 바퀴는 다른 키부터 (한 키에 몰리지 않게)
            cur = fb if main_out else m
            rounds, slow = rounds + 1, False
            log(f"  {ROUND_GAP_SEC // 60}분 쉬고 {rounds}번째 바퀴 ({cur}부터, 지금까지 {waited:.0f}분)")
            time.sleep(ROUND_GAP_SEC)
        except ValueError as e:
            rewrites += 1
            # 오류 글에 걸린 제목 · 소제목이 들어 있을 수 있어 뒤 인자로 뺀다
            log(f"  {cur}: 틀 어긋남 → " + ("처음부터 다시 씀" if rewrites < STORY_REWRITES else "그 편 건너뜀") + ":", e)
            if rewrites >= STORY_REWRITES:
                config.GEMINI_API_KEY = main_key
                raise Skip("틀 어긋남") from e
    config.GEMINI_API_KEY = main_key
    log(f"바퀴 {rounds}번 · " + "요청 수: " + " · ".join(f"{k['name']} {k['used']}번" for k in keys)
        + (" (상한 " + " · ".join("%s %d" % (k["name"], min(budget, k["cap"])) for k in keys) + ", 61절 다시 쓰기)"
           if any("cap" in k for k in keys) else f" (키마다 상한 {budget})")
        + (f" · {fb} " + " · ".join(f"{k['name']} {k['fb']}번" for k in keys) + f" (상한 {STORY_FALLBACK_BUDGET})"
           if any(k["fb"] for k in keys) else "")
        + (f" · 혼잡 실패 {sum(k.get('busy', 0) for k in keys)}번 (몫에서 안 셈, 83절)" if any(k.get("busy") for k in keys) else ""))
    return out, raw, keys, cur   # cur: 글을 쓴 모델 (예비 모델로 썼으면 model 칸에 그 모델)


def story_doc(ctx, out, keys, m, log=print):
    """검사를 마친 글 → columns 문서 칸 (status 제외)."""
    day, slot, items = ctx.day, ctx.slot, ctx.items
    size = len(unmark(out["overview"])) + sum(len(unmark(d["body"])) for d in out["drivers"]) + len(out["takeaway"])
    log(f"글 길이 {size}자 (28절 {STORY_LEN[0]} ~ {STORY_LEN[1]}자) · 변수 {len(out['drivers'])}개 · takeaway {'있음' if out['takeaway'] else '없음'}")
    # 같은 지표 두 값 · 이름 두 표기 (14절 2번 · 7번)
    paras = [{"body": out["overview"]}, {"body": out["market"]}, *out["drivers"]]
    _, paras = resolve_conflicts([], paras, ctx, log, protect=False)
    out["overview"], out["market"] = paras[0]["body"], paras[1]["body"]
    texts = [out["title"], out["summary"], out["overview"], out["takeaway"], *out["checks"],
             *(x for d in out["drivers"] for x in (d["heading"], d["body"]))]
    reps = unify_names(texts, log)

    def base(t):   # 이름 한 표기 · 부호 없는 등락 ('−1.82%' → '1.82% 하락', 11-19 블로그)
        for x, y in reps.items():
            t = t.replace(x, y)
        return unsign(t)
    nums = []

    def fix(t):   # + 숫자 표기 (12-05 블로그 요청: '세 번' → '3번'). 숫자 대조 검사가 모두 끝난 뒤라 새로 생긴 숫자로 걸리지 않는다
        return famous_titled(num_fix(base(t), nums))   # + 유명인 직함 '트럼프 대통령' (12-06, 배너는 이름만)
    text = base(" ".join(texts + out["first"]))
    tickers = [t for t in dict.fromkeys(x.strip().upper() for x in out["tickers"])
               if t in ctx.tickers and mentioned(t, ctx.tickers[t], text)]
    sources = list(dict.fromkeys(items[n - 1]["id"] for n in out["sources"] if 1 <= n <= len(items)))
    banner = banner_out(out["banner"], log)
    doc = {
        "date": day, "slot": slot, "reason": "", "format": "story", "briefing": f"{day}-{slot}" if ctx.briefing else None,
        "center": {"category": ctx.center["category"], "label": ctx.center["label"],
                   "channels": ctx.center["channels"]} if ctx.center else None,
        "title": undash(fix(out["title"])),   # 19절 Q22: 그날 주제만. 날짜 · 편 이름은 블로그가 붙인다
        "summary": fix(out["summary"]),
        "overview": fix(marks_clean(out["overview"], "한눈에 보기", log)),   # 28절 강조 **결과** · ==원인==
        "indexLine": ctx.index_line,   # 묶음 숫자, 부호 없이 '1.12% 하락' (index_line)
        "market": "",   # 28절: 쓰지 않음 (블로그가 묶음 숫자로 업종 · 종목 표)
        "shape": ctx.shape["mode"],
        "drivers": [{"heading": fix(d["heading"]), "body": fix(marks_clean(d["body"], d["heading"], log)),
                     "topic": ctx.driver_cands[d["cand"] - 1]["topic"] if 1 <= d["cand"] <= len(ctx.driver_cands) else ""}
                    for d in out["drivers"]],
        "sectors": [{**x, "check": num_fix(x["check"], nums)} for x in out["sectors"]],
        "pointsTitle": points_title(day, slot),
        "points": [fix(x) for x in out["first"] + out["checks"]],
        "takeaway": fix(out["takeaway"]),   # 28절 새 칸: 업종 · 종목 흐름의 뜻 한 문장, 혼자 읽히게
        "oneLine": "",   # 28절: 화면에 안 씀
        "banner": banner,
        "tickers": tickers, "sources": sources, "model": (m if m.startswith("nvidia:") else f"gemini:{m}") + (" (예비 키)" if keys[0]["name"] == "예비 키" else ""),
        "calls": {k["name"]: k["used"] + k["fb"] for k in keys},
    }
    num_log(nums, log)
    return doc


# 장 날짜 수 ('사흘 연속' · '나흘째' · '이틀 만에')는 거래일이다. number_style.fix는 '3일'로 바꾸므로 그 앞에 먼저 바꾼다.
# '이틀 뒤 FOMC'처럼 달력 날짜는 그대로 둔다 (fix가 '2일 뒤'로)
TRADE_DAYS = re.compile(r"(?<![가-힣])(" + "|".join(number_style._DAYS) + r")(?=째| ?연속| 만에)")


def num_fix(t, done):
    """숫자 표기 바로잡기 (number_style.fix, 12-05 블로그 요청). 바꾼 것은 done에 모은다."""
    if not isinstance(t, str):
        return t

    def trade(m):
        r = f"{number_style._DAYS[m.group(1)]}거래일"
        done.append(f"{m.group(1)} → {r}")
        return r
    t, d = number_style.fix(TRADE_DAYS.sub(trade, t))
    done.extend(d)
    return t


def num_log(done, log=print):
    if done:   # 바꾼 말은 본문 토막이라 둘째 인자 (공개 로그에는 개수만)
        log(f"  숫자 표기 바로잡음 {len(done)}곳:", " · ".join(done))


def story_markdown(doc):
    """시험 결과로 보는 글 (블로그 화면 순서: 제목 줄 → 배너 → 머리글 → 본문)."""
    dt = datetime.strptime(doc["date"], "%Y-%m-%d")
    head = f"{dt.month}.{dt.day:02d} {'미국' if doc['slot'] == 'am' else '한국'} 증시시황"
    b = doc.get("banner") or {}
    out = [f"# {head} : {doc['title']}", "", f"_검색 설명: {doc['summary']}_", "",
           "배너 제목 후보: " + (" | ".join(" / ".join(c) for c in b.get("titles") or []) or "(없음)"),
           "배너 요약: " + (" · ".join(b.get("keys") or []) or "(없음)"), "",
           "_강조: **굵게** = 결과 · ==보라== = 원인 · 해석 (블로그 화면에서 색으로)_", ""]
    if doc["indexLine"]:
        out += [f"- {doc['indexLine']}", ""]
    out += ["## 한눈에 보기", "", doc["overview"], "", "## 장을 움직인 변수", ""]
    for n, d in enumerate(doc["drivers"], 1):
        out += [f"**{n}. {d['heading']}**", "", d["body"], ""]
    out += ["## 업종과 주요 종목", "", f"> {doc.get('takeaway') or '(takeaway 없음)'}", ""]
    if doc["sectors"]:
        out += [ "| 업종 | 등락 (chg_pct) | 다음 장에서 볼 것 |", "|---|---|---|"]
        out += [f"| {x['name']} | {x['chg_pct']:+.2f} | {x['check']} |" for x in doc["sectors"]]
        out.append("")
    out += [f"## {doc['pointsTitle']}", ""] + [f"- {x}" for x in doc["points"]]
    size = len(unmark(doc["overview"])) + sum(len(unmark(d["body"])) for d in doc["drivers"]) + len(doc.get("takeaway") or "")
    out += ["", f"글 길이: {size}자", f"종목: {' · '.join(doc['tickers'])}",
            f"모델: {doc['model']} · 요청 수: {doc.get('calls')} · 글의 무게: {doc.get('shape')}"]
    return "\n".join(out)


def save(key, doc, log=print):
    """columns/{key}. 이미 있으면 옛 내용을 columns_history/{key}-r{rev}로 옮기고 rev를 올린다."""
    import store
    from firebase_admin import firestore
    db = store.init()
    ref = db.collection("columns").document(key)
    old = ref.get()
    rev = 1
    if old.exists:
        o = old.to_dict() or {}
        rev = int(o.get("rev") or 1) + 1
        db.collection("columns_history").document(f"{key}-r{o.get('rev') or 1}").set(o)
    ref.set({**doc, "rev": rev, "createdAt": firestore.SERVER_TIMESTAMP})
    log(f"저장: columns/{key} rev {rev} status {doc['status']}" + (f" ({doc['reason']})" if doc.get("reason") else ""))


def _note_try(key, old, entry, log=print):
    """글은 그대로 두고 tries · busy 칸만 고친다 (rev · createdAt 그대로, 블로그가 다시 쓸 일 없음)."""
    import store
    upd = _with_try({}, old, entry)
    store.init().collection("columns").document(key).update(upd)
    log(f"tries에 이 실행을 더함 (rev 그대로): {entry['run']} {entry['result']}")


def existing(key):
    """이미 있는 편 (dict). 없으면 None."""
    import store
    snap = store.init().collection("columns").document(key).get()
    return (snap.to_dict() or {}) if snap.exists else None


# ---------- 61절: 시도 기록 · 503 skip 편 다시 쓰기 ----------

def retry_until(day, slot):
    """'호출 실패' skip 편을 다시 쓸 수 있는 마지막 때 = 같은 시장 다음 편 1차 실행 (아침 다음 날 07:10 · 저녁 다음 날 16:40)."""
    base = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=config.KST) + timedelta(days=1)
    h, m = RUN_TIMES[(slot, 1)]
    return base.replace(hour=h, minute=m)


def _snap():
    """실행 시작 때 실패 수 (_try_entry가 이 실행 몫만 셀 때 뺀다)."""
    return {**llm.responses, "timeout": llm.timeouts_total}


def _try_entry(t0, label, r0, result, fb_only=False):
    """tries 칸 한 줄: 이 실행의 시작 시각 · 키별 요청 수 · 503 · 429 · 응답 없음 수 · 결과.
    83절: calls · fb는 몫에 드는 요청만 (답 받음 · 429 · 그 밖의 오류) — 혼잡 실패는 n503 · nTimeout · reqs에만.
    reqs = 요청마다 {"at", "model", "key", "code", "sec"} (Firestore는 배열 안 배열이 안 돼 맵으로).
    fb_only: 이 실행은 3.6 Flash만 썼다 (64절 18:00) → 요청 수를 calls(Hydrogen, 61절 몫 셈)가 아니라 fb에."""
    got = {c: n - r0.get(c, 0) for c, n in llm.responses.items() if n - r0.get(c, 0)}
    used = {k["name"]: k["used"] for k in RUN_KEYS}
    fb = {k["name"]: k["fb"] for k in RUN_KEYS}
    if fb_only:
        fb, used = {n: used[n] + fb[n] for n in used}, {n: 0 for n in used}
    e = {"at": t0.isoformat(timespec="seconds"), "run": label, "calls": used,
         "n503": sum(n for c, n in got.items() if c >= 500), "n429": got.get(429, 0), "result": result}
    if any(fb.values()):
        e["fb"] = fb
    if llm.timeouts_total - r0.get("timeout", 0):   # 64절: 응답 없음 · 연결 끊김 (있을 때만)
        e["nTimeout"] = llm.timeouts_total - r0.get("timeout", 0)
    if RUN_REQS:
        e["reqs"] = list(RUN_REQS)
    return e


def _fail_reason(entry):
    """Q56: '호출 실패' 뒤에 까닭. 5xx가 한 번이라도 있으면 혼잡, 429만이면 한도."""
    if entry["n503"]:
        return "호출 실패 (503 혼잡)"
    if entry["n429"]:
        return "호출 실패 (429 한도)"
    return "호출 실패 (기타)"


def _with_try(doc, prev, entry):
    """문서에 tries 한 줄을 더하고 busy(503 합)를 다시 셈. 옛 줄은 prev(이미 있는 문서)에서."""
    tries = list((prev or {}).get("tries") or []) + [entry]
    doc["tries"], doc["busy"] = tries, sum(int(t.get("n503") or 0) for t in tries)
    return doc


def retry_on():
    """다시 쓰기 스위치 (GitHub 변수 COMMENTARY_RETRY). 꺼져 있으면 dry 시험만 된다."""
    import os
    return (os.environ.get("COMMENTARY_RETRY") or "").strip().lower() in ("1", "on", "true", "yes")


def retry_stop(now):
    """지금 다시 쓰기를 해도 되는 때면 끝내야 하는 시각, 아니면 None."""
    import weekly
    hm = (now.hour, now.minute)
    for (a, b) in RETRY_WINDOWS:
        if a <= hm < b:
            if weekly.ON and now.weekday() == 5 and b == (7, 55):
                b = (7, 40)   # 토요일 07:45 주간 한국 돌아보기와 한 줄에 서지 않게 (58절)
            return now.replace(hour=b[0], minute=b[1], second=0, microsecond=0)
    return None


def hydrogen_day(now):
    """Hydrogen 하루 (KST 17:00 ~ 다음 날 17:00) 시작 · 끝."""
    start = now.replace(hour=17, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    return start, start + timedelta(days=1)


def retry_caps(now, log=print):
    """키마다 다시 쓰기 몫 = 20 − 이 하루에 이미 보낸 요청 − 이 하루에 남은 정시 실행 상한 − RETRY_RESERVE (61절).
    이미 보낸 요청 = tries의 calls · fb 합 — 83절부터 혼잡 실패는 들어 있지 않다.
    (몫 {키 이름: n}, 3.6 Flash 몫, 예비를 빼기 전 남은 수 {키 이름: n} (83절 17:15 바퀴), 읽은 문서 {key: doc})"""
    import weekly
    start, end = hydrogen_day(now)
    docs = {}

    def doc(day, slot):
        key = f"{day:%Y-%m-%d}-{slot}"
        if key not in docs:
            docs[key] = existing(key)
        return docs[key]
    d0 = start.date()
    for dd in (-1, 0, 1):
        for slot in ("am", "pm"):
            doc(d0 + timedelta(days=dd), slot)
    names = [k["name"] for k in story_keys()]
    used = {n: 0 for n in names}
    fb_used = {n: 0 for n in names}
    for d in docs.values():
        for t in (d or {}).get("tries") or []:
            try:
                at = datetime.fromisoformat(t["at"])
            except (KeyError, TypeError, ValueError):
                continue
            if start <= at < now:
                for n, c in (t.get("calls") or {}).items():
                    if n in used:
                        used[n] += int(c or 0)
                for n, c in (t.get("fb") or {}).items():
                    if n in fb_used:
                        fb_used[n] += int(c or 0)
    remaining, guessed = [], []
    for dd in (0, 1):
        day = d0 + timedelta(days=dd)
        for (slot, r), (h, m) in RUN_TIMES.items():
            t = datetime(day.year, day.month, day.day, h, m, tzinfo=config.KST)
            if not (start <= t < end):
                continue
            if t >= now:
                remaining.append((t, slot, r))
            elif (d := doc(day, slot)) is not None and "tries" not in d:
                guessed.append((t, slot, r))   # tries 칸이 생기기 전 실행: 그 차례 상한을 다 쓴 것으로 본다
    rest = sum(STORY_BUDGETS[(s, r)] for _, s, r in remaining)
    guess = sum(STORY_BUDGETS[(s, r)] for _, s, r in guessed)
    room = {n: max(0, HYDROGEN_DAY - used[n] - guess - rest) for n in names}
    caps = {n: max(0, min(RETRY_MAX, room[n] - RETRY_RESERVE)) for n in names}
    if weekly.ON and start.weekday() in (4, 5):
        caps = room = {n: 0 for n in names}   # 주간 시황을 켜면 금 17시 ~ 일 17시 하루는 주간 편이 몫을 거의 다 쓴다 (58절 Q47)
        log("다시 쓰기 몫: 주말 하루(주간 시황) → 0")
    log(f"다시 쓰기 몫 (Hydrogen 하루 {start:%m-%d %H:%M} ~): "
        + " · ".join(f"{n} {HYDROGEN_DAY} − 쓴 것 {used[n]}" for n in names)
        + (f" − 옛 실행 어림 {guess} ({', '.join(f'{t:%m-%d %H:%M}' for t, _, _ in guessed)})" if guessed else "")
        + f" − 남은 정시 실행 {rest} ({', '.join(f'{t:%H:%M} {STORY_BUDGETS[(s, r)]}' for t, s, r in remaining) or '없음'})"
        + f" − 예비 {RETRY_RESERVE} → " + " · ".join(f"{n} {c}" for n, c in caps.items()) + f" (최대 {RETRY_MAX})")
    fb_caps = {n: max(0, min(STORY_FALLBACK_BUDGET, STORY_FB_DAY - fb_used[n])) for n in names}
    log(f"3.6 Flash 몫 (하루 키마다 {STORY_FB_DAY}): " + " · ".join(f"{n} 쓴 것 {fb_used[n]} → {fb_caps[n]}" for n in names)
        + f" (실행마다 최대 {STORY_FALLBACK_BUDGET})")
    return caps, fb_caps, room, docs


def retry_targets(now, docs):
    """다시 쓸 편 [(day, slot, round)]: '호출 실패' skip · 평일 편 · 기한 전, 그리고
    그 편 마감(08:30 · 18:00) 뒤 (round 2), 또는 오늘 저녁 편의 1차 마감(16:55) 뒤 ~ 2차(17:40) 전 (round 1, 81절).
    오늘 그 시간대 편(오전이면 am · 오후면 pm)이 먼저, 나머지는 오래된 것부터."""
    found = []
    today = now.strftime("%Y-%m-%d")
    for dd in (2, 1, 0):
        day = (now - timedelta(days=dd)).strftime("%Y-%m-%d")
        for slot in ("am", "pm"):
            key = f"{day}-{slot}"
            d = docs[key] if key in docs else existing(key)
            if not d or d.get("status") != "skip" or not str(d.get("reason") or "").startswith("호출 실패") or d.get("kind"):
                continue
            until, end = retry_until(day, slot), window(day, slot)[1]
            if not now < until:
                continue
            if end < now:
                found.append((day, slot, 2))
            elif slot == "pm" and day == today and \
                    end.replace(hour=PM1_END[1], minute=PM1_END[2]) < now < end - timedelta(minutes=WRITE_OPEN_MIN["pm"]):
                found.append((day, slot, 1))   # 81절: 1차가 혼잡으로 빠짐 → 2차 전에 한 바퀴 (17:15)
    half = "am" if now.hour < 12 else "pm"
    found.sort(key=lambda t: not (t[0] == today and t[1] == half))   # sort는 안정 → 나머지는 오래된 것부터 그대로
    return found


def published_keys(log=print):
    """81절 Q81-3: 블로그가 이미 낸 편 key 모음 (gh-pages commentary/published.json + HAND_PUBLISHED).
    파일은 {"keys": ["2026-12-18-pm", ...]} 또는 {"keys": {"2026-12-18-pm": {...}}}. 못 읽으면 HAND_PUBLISHED만"""
    keys = set(HAND_PUBLISHED)
    try:
        r = requests.get(PUBLISHED_URL, timeout=20)
        if r.status_code == 200:
            keys |= {str(k) for k in (r.json().get("keys") or [])}
        elif r.status_code != 404:
            log(f"블로그 발행 목록 못 읽음 (HTTP {r.status_code}) → 손으로 낸 편 표만 봄")
    except (requests.RequestException, ValueError, AttributeError) as e:
        log(f"블로그 발행 목록 못 읽음 ({type(e).__name__}) → 손으로 낸 편 표만 봄")
    return keys


def retry_once(status, log=print, out=print, stop=None, dry=False, target=None, model=None):
    """61절: '호출 실패'로 빠진 편 하나를 남은 몫 안에서 한 번 다시 쓴다 (round 2, 저장 뒤 블로그 부르기).
    target: (day, slot) — dry 시험에서 정한 편을 다시 써 본다 (지금 상태와 상관없이)."""
    global RETRY_CAPS, RETRY_FB_CAPS, NO_WAIT
    now = datetime.now(config.KST)
    if stop is not None and now + timedelta(minutes=RETRY_NEED_MIN) > stop:
        log(f"다시 쓰기: {stop:%H:%M}까지 끝낼 시간이 없음 → 안 함")
        return None
    caps, fb_caps, room, docs = retry_caps(now, log)
    rnd = 2
    if target:
        day, slot = target
    else:
        targets = retry_targets(now, docs)
        if targets:
            done = published_keys(log)
            for d, sl, _ in targets:
                if f"{d}-{sl}" in done:
                    log(f"다시 쓰기: {d}-{sl} 은 블로그가 이미 냄 (81절) → 다시 쓰지 않음")
            targets = [t for t in targets if f"{t[0]}-{t[1]}" not in done]
        if not targets:
            log("다시 쓰기: 다시 쓸 편 없음")
            return None
        log("다시 쓰기 대상: " + " · ".join(f"{d}-{s}" for d, s, _ in targets) + " → 앞에서 한 편")
        day, slot, rnd = targets[0]
    if rnd == 1 and not target:   # 83절 Q83-2: 17:15 바퀴는 예비 몫에서 키마다 RETRY_R1_HYDROGEN번
        r1 = {n: max(c, min(RETRY_R1_HYDROGEN, room[n])) for n, c in caps.items()}
        if r1 != caps:
            log(f"다시 쓰기: 저녁 1차 자리(17:15) → Hydrogen 예비 몫에서 키마다 {RETRY_R1_HYDROGEN}번까지: {r1}")
        caps = r1
    caps = {n: (c if c >= RETRY_MIN else 0) for n, c in caps.items()}
    if not any(caps.values()) and not any(fb_caps.values()):
        if not dry:
            log(f"다시 쓰기: Hydrogen 몫이 {RETRY_MIN}번 넘게 남은 키도, 3.6 Flash 몫도 없음 → 다음 기회로")
            return None
        caps = {n: RETRY_MIN for n in caps}
        log(f"다시 쓰기 (dry): 몫이 모자라지만 시험이라 키마다 {RETRY_MIN}번으로 해 봄")
    log(f"다시 쓰기: {day}-{slot} {rnd}차 (Hydrogen 키마다 상한 {caps} · 3.6 Flash {fb_caps}, 한 바퀴만"
        + (" — Hydrogen 몫이 없어 3.6 Flash만" if not any(caps.values()) else "") + ")")
    RETRY_CAPS, RETRY_FB_CAPS, NO_WAIT = caps, fb_caps, True
    try:
        return run(day, slot, status, force=True, dry=dry, log=log, out=out, model=model, rnd=rnd, retry=True)
    finally:
        RETRY_CAPS, RETRY_FB_CAPS, NO_WAIT = None, None, False


def evening_on():
    """64절 Q57 스위치 (GitHub 변수 COMMENTARY_EVENING). 꺼져 있으면 dry 시험만 된다."""
    import os
    return (os.environ.get("COMMENTARY_EVENING") or "").strip().lower() in ("1", "on", "true", "yes")


def evening_target(doc):
    """18:00에 다시 쓸 저녁 편인가: 문서가 없거나(실행이 죽음) '호출 실패' · '마감 넘김' skip."""
    if doc is None:
        return True
    return doc.get("status") == "skip" and (str(doc.get("reason") or "").startswith("호출 실패")
                                           or doc.get("reason") == "마감 넘김")


def evening_once(status, log=print, out=print, dry=False, day=None):
    """64절 Q57: 평일 18:00, 그날 저녁 편이 없거나 '호출 실패' · '마감 넘김' skip이면 3.6 Flash로만 한 번 쓴다.
    ready(round 1)로 저장하고 블로그를 부른다. 20:30 2차는 지금처럼 rev를 올려 고쳐 쓴다.
    day를 주면(dry 시험) 지금 상태 · 시각과 상관없이 그 편을 써 본다."""
    global NO_WAIT
    now = datetime.now(config.KST)
    if day is None:
        day = now.strftime("%Y-%m-%d")
        if now.weekday() >= 5:
            log(f"18시 다시 쓰기: 주말 ({day}) → 안 함")
            return None
        if not (EVENING_OPEN[0] <= (now.hour, now.minute) < EVENING_OPEN[1]):
            log(f"18시 다시 쓰기: 할 때가 아님 ({now:%H:%M}) → 안 함")
            return None
        doc = existing(f"{day}-pm")
        if not evening_target(doc):
            log(f"18시 다시 쓰기: {day}-pm 이 이미 있음 (status {doc.get('status')}"
                + (f", {doc.get('reason')}" if doc.get("reason") else "") + ") → 요청 0, 끝")
            return None
        log(f"18시 다시 쓰기: {day}-pm " + ("문서 없음" if doc is None else f"skip ({doc.get('reason')})")
            + f" → {STORY_FALLBACK}로 한 번 (키마다 {EVENING_BUDGET}번까지, Hydrogen 안 씀)")
    NO_WAIT = True
    try:
        return run(day, "pm", status, dry=dry, log=log, out=out, model=STORY_FALLBACK, rnd=1, evening=True)
    finally:
        NO_WAIT = False


def run(day, slot, status, force=False, dry=False, log=print, out=print, model=None, rnd=None, week=False, retry=False,
        evening=False):
    """한 편 쓰기. dry면 저장하지 않고 글을 out으로 (시험 결과). force · dry면 마감 · 쓰는 시각을 보지 않는다.
    rnd: 1차 (아침 07:40 · 저녁 16:55 마감) · 2차 (아침 08:30 · 저녁 20:40 마감). 비우면 지금 시각으로 정한다.
    week: 월요일 아침 편을 주간 미리 보기로 쓴다 (57 · 58절). 주간 시황을 켜면(COMMENTARY_WEEKLY) 늘 그렇다
    retry: 61절 다시 쓰기 (force · round 2로 부름). tries 칸의 run을 '다시 쓰기'로 적는다
    evening: 64절 Q57 18:00 (round 1, 재료는 지금까지, 마감 EVENING_STOP, model · 키마다 EVENING_BUDGET). tries의 run은 '18시'"""
    global RUN_KEYS
    import weekly
    RUN_KEYS, t0, r0 = [], datetime.now(config.KST), _snap()
    del RUN_REQS[:]
    if weekly.owned(day, slot) and (weekly.ON or not (force or dry)):
        # 58절 Q50: 토 pm · 일 am · 일 pm은 주간 편 자리. 평일용 실행(16:40 · 20:30 · 일요일 아침)은 읽지도 쓰지도 않는다.
        # 70절 Q65: 주간 시황이 꺼져 있어도 예약 실행은 그렇다 (블로그 주간 묶음이 생기면 그것으로 평일 틀 글을 쓸 수 있어서).
        # 꺼져 있을 때 손 실행(force · dry)만 그 자리에 평일 틀로 쓸 수 있다
        log(f"시황 해설 {day}-{slot}: 주간 편 자리 ({weekly.kind_of(day, slot)[0]}) → 평일 실행은 쓰지 않고 끝")
        return None
    week = (week or weekly.ON) and weekly.kind_of(day, slot) is not None
    key = f"{day}-{slot}"
    start, end = window(day, slot)
    now = datetime.now(config.KST)
    rnd = rnd or (pm_round(now) if slot == "pm" else am_round(now))
    r1_end, r1_wait = ROUND1[slot]
    if rnd == 1:
        end = end.replace(hour=r1_end[1], minute=r1_end[2])   # 1차 마감은 2차 마감과 같은 날
    deadline = end
    if evening:   # 64절 Q57: 재료는 1차 시간대에 18:00까지 나온 방송을 더함, 마감은 2차(20:20부터 씀) 앞
        end = min(now, window(day, slot)[1])
        deadline = end.replace(hour=EVENING_STOP[0], minute=EVENING_STOP[1], second=0, microsecond=0)
    log(f"시황 해설 {key}{' 18시' if evening else f' {rnd}차' if rnd else ''}: 재료 {start:%m-%d %H:%M} ~ {end:%m-%d %H:%M} KST, "
        f"마감 {deadline:%H:%M}")
    free = force or dry or evening
    if dry or (free and not evening):
        deadline = None
    old = None
    if not free:
        opens = end - timedelta(minutes=WRITE_OPEN_MIN[slot])
        if now < opens:   # 11-20: 늦게 돈 예비 cron이 다른 편을 미리 쓰지 못하게. 문서도 남기지 않는다
            log(f"너무 이름 ({now:%m-%d %H:%M}, {opens:%H:%M}부터 씀) → 끝")
            return None
        old = existing(key)
        if old is not None:
            made = old.get("createdAt")
            if not (made and made < opens):
                log("이미 있음 → 끝 (다시 쓰려면 --force)")
                return None
            log(f"이미 있는 글이 이번 차례 전에 써짐 ({made.astimezone(config.KST):%m-%d %H:%M}, rev {old.get('rev')}) → 다시 씀")
    label = "다시 쓰기" if retry else "18시" if evening else "손" if force else f"{rnd}차"
    # 61절 Q56: 옛 tries 줄을 이어 쓰려고 이미 있는 문서를 읽는다 (force면 old는 비워 둔 채 — 덮어쓰기 규칙은 그대로)
    prev = old if old is not None else (None if dry else existing(key))
    doc = {"date": day, "slot": slot, "format": "story", "reason": "", "title": "", "summary": "", "overview": "",
           "indexLine": "", "market": "", "drivers": [], "sectors": [], "pointsTitle": points_title(day, slot),
           "points": [], "takeaway": "", "oneLine": "", "banner": {}, "tickers": [], "sources": [], "briefing": None,
           "center": None, "model": ""}
    try:
        if not free and now > end:
            raise Skip("마감 넘김")
        if slot == "am" and datetime.strptime(day, "%Y-%m-%d").weekday() == 6:
            # 11-30 블로그 요청: 토요일엔 미국장이 없어 블로그가 일요일 아침 묶음을 만들지 않고, 이 편을 읽지도 않는다
            # (11-29 아침 글이 ready로 저장됐지만 묶음이 없어 발행 검사에서 막힘). 요청을 쓰지 않고 skip만 남긴다
            raise Skip("일요일 · 묶음 없음")
        def load(until):   # 78 · 79절: 편 재료 고르기 (pm 장 전 방송 · 17:40 뒤 올림 빼기, am 전날 저녁 편 몫 빼기)
            return slot_material(day, slot, load_summaries(start, until), log)
        items = load(end if free else min(end, now))
        briefing = load_briefing(day, slot, log)
        if briefing is None and rnd == 1 and not free:   # 35절 Q33 · 44절: 묶음이 늦는 날 16:50 (아침 07:25)까지 2 ~ 3분마다 다시 본다
            until = end.replace(hour=r1_wait[0], minute=r1_wait[1])
            while briefing is None and datetime.now(config.KST) + timedelta(seconds=BRIEFING_POLL_SEC) <= until:
                log(f"묶음 기다림 ({until:%H:%M}까지, {BRIEFING_POLL_SEC}초 뒤 다시)")
                time.sleep(BRIEFING_POLL_SEC)
                briefing = load_briefing(day, slot, log)
            if briefing is not None:
                items = load(min(end, datetime.now(config.KST)))
        if slot == "pm" and rnd == 2 and not free and briefing is not None:
            # 68절: 블로그 news 칸 18:20 판은 18:22쯤 gh-pages에 오르고 raw 캐시가 최대 5분 → 옛 판이면 18:33까지 1분마다 다시
            # 78절: 17:30 판 · 17:53까지
            fresh = end.replace(hour=NEWS_FRESH[0], minute=NEWS_FRESH[1])
            until = end.replace(hour=NEWS_WAIT[0], minute=NEWS_WAIT[1])
            while ((news_at(briefing) or fresh) < fresh
                   and datetime.now(config.KST) + timedelta(seconds=NEWS_POLL_SEC) <= until):
                log(f"묶음 news 칸이 {NEWS_FRESH[0]}:{NEWS_FRESH[1]:02d} 판 전 ({news_at(briefing):%H:%M}) → "
                    f"{NEWS_POLL_SEC}초 뒤 다시 ({until:%H:%M}까지)")
                time.sleep(NEWS_POLL_SEC)
                briefing = load_briefing(day, slot, log) or briefing
            items = load(min(end, datetime.now(config.KST)))
        if briefing is not None and not week:
            briefing = weekday_briefing(briefing, log)
        made = (old or {}).get("createdAt")
        if old and old.get("status") == "ready" and old.get("round") == 1 and made and made >= end.replace(hour=12 if slot == "pm" else 0):
            new = [it for it in items if it.get("createdAt") and it["createdAt"] > made]
            got = briefing is not None and not old.get("briefing")
            na = news_at(briefing)
            if na and na > made and not got:   # 67절 Q63: 블로그가 1차 뒤 news 칸(한국 기사 사건)을 다시 씀 → 새 재료
                log(f"묶음 news 칸이 1차 뒤 바뀜 (news_at {na:%H:%M}) → 새 재료로 봄")
                got = True
            if not new and not got:   # 2차: 1차 뒤 새 영상도 새 묶음도 없으면 요청을 쓰지 않고 1차 글을 그대로 둔다
                # 51절 (사용자 11-26): 그 1차 글이 그날 완성본 → 내용은 그대로 round 2로 고쳐 저장(rev +1, AI 0)하고 블로그를 부른다
                log("1차 뒤 새 영상 · 새 묶음 없음 → 1차 글 그대로, round 2로 저장")
                same = {k: v for k, v in old.items() if k not in ("rev", "createdAt")}
                same["round"] = 2
                _with_try(same, old, _try_entry(t0, label, r0, "ready"))
                save(key, same, log)
                _dispatch(day, slot, log)
                return same
            log(f"1차 뒤 새 영상 {len(new)}개" + (" · 1차에 없던 묶음 생김" if got else ""))
        log(f"재료 영상 {len(items)}개, 묶음 {'있음' if briefing else '없음'}")
        doc["briefing"] = f"{day}-{slot}" if briefing else None
        write = weekly.compose if week else story_compose   # 월요일 아침 = 미국 이번 주 미리 보기 (57절)
        doc.update(write(day, slot, items, briefing, model, log, deadline=deadline,
                         budget=EVENING_BUDGET if evening else STORY_BUDGETS.get((slot, rnd), STORY_BUDGET)))
        if deadline is not None and datetime.now(config.KST) > deadline:
            raise Skip("마감 넘김")
        doc["status"] = status
        if rnd:
            doc["round"] = rnd
    except Skip as e:
        log(f"건너뜀: {e.args[0]}")
        if old and old.get("status") == "ready" and not dry:   # 2차가 안 되면 1차 글을 skip으로 덮지 않는다
            log("이미 있는 ready 글을 그대로 둠")
            # 61절: 글은 그대로(rev 안 올림), 이 실행의 요청 수만 tries에 남긴다 (다시 쓰기 한도 셈)
            _note_try(key, old, _try_entry(t0, label, r0, "그대로 둠"), log)
            return None
        doc.update(status="skip", reason=e.args[0], title="", summary="", overview="", market="", drivers=[],
                   sectors=[], points=[], takeaway="", oneLine="", banner={}, tickers=[], sources=[])
    entry = _try_entry(t0, label, r0, doc["status"], fb_only=evening)
    # 64절 Q58: 503 · 429 · 응답 없음 때문에 마감을 넘긴 편도 '호출 실패'로 (61절 다시 쓰기 · 18:00 대상이 되게)
    failed_late = doc["reason"] == "마감 넘김" and (entry["n503"] or entry["n429"] or entry.get("nTimeout"))
    if doc["status"] == "skip" and (doc["reason"] == "호출 실패" or failed_late):
        if failed_late:
            log("마감 넘김이지만 이 실행에서 호출이 실패했음 → 호출 실패로 적음")
        doc["reason"] = _fail_reason(entry)
        if not doc.get("kind"):
            doc["retryUntil"] = retry_until(day, slot).isoformat(timespec="seconds")
    _with_try(doc, prev, entry)
    log(f"이번 실행: 요청 {entry['calls']} (혼잡 실패는 안 셈) · 503 {entry['n503']} · 429 {entry['n429']} · 이 편 503 합 {doc['busy']}")
    if entry.get("reqs"):   # 83절 Q83-3
        log("요청 기록: " + " · ".join(f"{q['at']} {q['model']} {q['key']} {q['code']} {q['sec']}초" for q in entry["reqs"]))
    if dry:
        md = None
        if doc["status"] != "skip":
            md = weekly.markdown(doc) if doc.get("kind") else story_markdown(doc)
            out(f"\n===== 시황 글 =====\n{md}\n===== 끝 =====\n")
        out(json.dumps(doc, ensure_ascii=False, indent=2, default=str))
        dry_files(key, doc, md, log)
        return doc
    save(key, doc, log)
    if doc["status"] == "ready":   # 49절 Q43: 저장 직후 블로그 발행 부르기. skip · draft-test는 부르지 않음
        _dispatch(day, slot, log)
    return doc


def _dispatch(day, slot, log):
    """블로그 시황 발행 부르기 (49절 Q43). 실패해도 실행은 그대로 · 알림 없음"""
    import notify
    ok, why = notify.commentary_dispatch(day, slot)
    log(f"블로그 시황 발행 부름: {'됨' if ok else '안 됨'} ({why})")


def main():
    ap = argparse.ArgumentParser(description="알파스코프 시황 해설 한 편 쓰기")
    ap.add_argument("--slot", choices=["am", "pm", "auto"], default="auto", help="auto: 낮 12시 전이면 am")
    ap.add_argument("--date", help="편 날짜 YYYY-MM-DD (기본 오늘 KST)")
    ap.add_argument("--status", choices=["draft-test", "ready"],
                    help="다 쓴 글의 status. 기본은 환경 변수 COMMENTARY_STATUS, 없으면 draft-test")
    ap.add_argument("--force", action="store_true", help="마감 · 이미 있음 무시 (지난 편 다시 쓰기, rev 올림)")
    ap.add_argument("--dry", action="store_true", help="columns에 저장하지 않고 결과만 낸다 (Actions에서는 시험 결과에)")
    ap.add_argument("--story", action="store_true", help="--dry와 같음 (11-17 시험 모드 이름, 워크플로 입력 호환)")
    ap.add_argument("--model", help=f"쓸 모델 (기본 {STORY_MODEL}, NVIDIA는 nvidia:z-ai/glm-5.3)")
    ap.add_argument("--round", type=int, choices=[1, 2], help="1차 (아침 07:40 · 저녁 16:55 마감) · 2차 (아침 08:30 · 저녁 20:40 마감). 기본: 아침 07:50 · 저녁 18시 전이면 1차")
    ap.add_argument("--recheck", action="store_true", help="지난 시험 글을 모델 없이 묶음 칸 대조만 다시 (12-01)")
    ap.add_argument("--evening", action="store_true",
                    help="64절 Q57: 평일 18:00, 그날 저녁 편이 없거나 호출 실패 · 마감 넘김이면 3.6 Flash로 한 번 "
                         "(COMMENTARY_EVENING 켜야 저장). --date · --dry를 주면 그 편으로 시험")
    ap.add_argument("--retry", action="store_true",
                    help="61절: '호출 실패'로 빠진 편을 남은 몫 안에서 다시 쓰기 (COMMENTARY_RETRY 켜야 저장). "
                         "--date · --slot · --dry를 주면 그 편으로 시험")
    a = ap.parse_args()
    now = datetime.now(config.KST)
    slot = a.slot if a.slot != "auto" else ("am" if now.hour < 12 else "pm")
    day = a.date or now.strftime("%Y-%m-%d")
    import os
    status = a.status or (os.environ.get("COMMENTARY_STATUS") or "draft-test")
    if status not in ("draft-test", "ready"):
        sys.exit(f"COMMENTARY_STATUS 값이 이상함: {status}")
    dry = a.dry or a.story
    if os.environ.get("BRIEFING_DIR") and not dry:
        sys.exit("표본 묶음(BRIEFING_DIR)은 dry 시험에서만 쓴다")
    if a.recheck:
        rep = private.Report("commentary", f"시황 해설 {day}-{slot} 다시 대조")
        try:
            recheck(day, slot, log=rep.log)
        finally:
            rep.save()
        return
    # 저장소가 공개라 글 · 걸린 문장은 실행 로그에 찍지 않는다. 시험 결과(trials, 웹 설정 > 시험 결과)에 담는다 (11-18).
    # 집 PC에서는 전처럼 화면에도 찍힌다
    kind = "시험 (dry)" if dry else "쓰는 과정"
    if a.evening:   # 64절 Q57: 18:00 실행, 또는 dry 시험 (--date)
        if not dry and not evening_on():
            print("18시 다시 쓰기 꺼져 있음 (COMMENTARY_EVENING) → 끝")
            return
        if a.date and not dry:
            sys.exit("--evening --date는 --dry 시험에서만")
        rep = private.Report("commentary", f"시황 해설 18시 다시 쓰기{f' {day}-pm' if a.date else ''} {kind}")
        try:
            evening_once(status, log=rep.log, out=rep.line, dry=dry, day=day if a.date else None)
        finally:
            rep.save()
        return
    if a.retry:   # 61절: 09:20 · 12:20 실행, 또는 dry 시험 (--date · --slot)
        target = None
        if a.date:
            if a.slot == "auto":
                sys.exit("--retry --date에는 --slot am · pm을 같이 준다")
            target = (day, slot)
        if not dry and not retry_on():
            print("다시 쓰기 꺼져 있음 (COMMENTARY_RETRY) → 끝")
            return
        stop = None if dry else retry_stop(now)
        if not dry and stop is None:
            print(f"다시 쓰기 할 때가 아님 ({now:%H:%M}) → 끝")
            return
        rep = private.Report("commentary", f"시황 해설 다시 쓰기{f' {day}-{slot}' if target else ''} {kind}")
        try:
            retry_once(status, log=rep.log, out=rep.line, stop=stop, dry=dry, target=target, model=a.model)
        finally:
            rep.save()
        return
    rep = private.Report("commentary", f"시황 해설 {day}-{slot} {kind}")
    try:
        doc = run(day, slot, status, force=a.force, dry=dry, log=rep.log, out=rep.line, model=a.model, rnd=a.round)
        # 61절: 정시 실행은 자기 편을 쓴 뒤에 빠진 편을 다시 쓴다. 자기 편도 혼잡으로 빠졌으면 하지 않는다
        if retry_on() and not (a.force or dry or a.date or a.model or a.round) and doc is not None \
                and not (doc.get("status") == "skip" and str(doc.get("reason") or "").startswith("호출 실패")):
            later = datetime.now(config.KST)
            stop = retry_stop(later)
            if stop is not None:
                rep.log("— 이어서 빠진 편 다시 쓰기 (61절) —")
                retry_once(status, log=rep.log, out=rep.line, stop=stop)
    finally:
        rep.save()


if __name__ == "__main__":
    main()
