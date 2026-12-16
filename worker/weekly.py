"""알파스코프 주간 시황 (12-03, News-doc 요청-알파스코프-시황-해설.md 57 · 58절).

주말에 한 주를 묶는 글 3편 + 월요일 아침 미국 편의 성격 바꿈. 저장 자리는 평일과 같다 (am = 미국 · pm = 한국),
`kind` 칸으로 가린다.

    토 pm  한국 지난 한 주 돌아보기  week-review   토 07:45 1차 · 08:35 2차 (마감 08:05 · 08:50)
    일 am  미국 지난 한 주 돌아보기  week-review   토 17:10 1차 · 일 06:00 2차 (마감 일 06:55)
    일 pm  한국 다음 한 주 미리 보기  week-preview  토 17:10 1차 · 일 06:00 2차 (마감 일 06:55)
    월 am  미국 이번 주 미리 보기    week-preview  평일 아침 실행 그대로 (commentary.run이 이 compose를 부름)

재료 = 블로그 주간 묶음 + 그 주에 나간 시황 글(ready) + 그 시간대 방송(있으면, 2만 자까지). 새 수집은 없다.
켜기 전(COMMENTARY_WEEKLY 비움)에는 --dry · --force 손 실행만 쓴다. 예약 실행은 그냥 끝난다.

    python worker/weekly.py --date 2026-11-29 --slot am --dry   # 일요일 미국 돌아보기 시험 (저장 안 함)
    python worker/weekly.py --date 2026-11-30 --slot am --dry   # 월요일 미국 미리 보기 시험 (commentary.run)
    python worker/weekly.py                                     # 예약 실행: 지금 시각으로 할 편을 정함
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

import config
import private

ON = os.environ.get("COMMENTARY_WEEKLY", "").strip().lower() in ("on", "true", "1", "yes")

# (요일 월 0 ~ 일 6, slot) → (kind, 시장)
KINDS = {(5, "pm"): ("week-review", "KR"), (6, "am"): ("week-review", "US"),
         (6, "pm"): ("week-preview", "KR"), (0, "am"): ("week-preview", "US")}
OWNED = {(5, "pm"), (6, "am"), (6, "pm")}   # 평일용 실행이 건드리지 않는 자리 (58절 Q50). 월 am은 평일 실행이 쓴다
PUBLISH_AT = {(5, "pm"): "09:00", (6, "am"): "07:00", (6, "pm"): "07:00"}   # 58절 Q46: 블로그 발행 목표 (KST)
# 58절 Q47: 편 · 차마다 키마다 요청 상한
BUDGETS = {((5, "pm"), 1): 4, ((5, "pm"), 2): 3, ((6, "am"), 1): 5, ((6, "am"), 2): 4,
           ((6, "pm"), 1): 5, ((6, "pm"), 2): 4}
BROADCAST_CHARS = 20_000   # 58절 Q48: 주간 편 방송 요약은 2만 자까지 (한 주 이야기는 시황 글에 있다)
# 방송 시간대 시작 (며칠 전, 시, 분). None = 방송을 넣지 않음 (토 한국 돌아보기: 주말 한국 방송 없음 · 미국 방송은 {토}-am 글에)
BROADCAST_FROM = {(5, "pm"): None, (6, "am"): (-2, 17, 40), (6, "pm"): (-1, 8, 30)}   # 67 · 78절: 평일 아침 편 재료 시작 17:40과 같게
SAT_DEADLINE = {1: (8, 5), 2: (8, 50)}
SUN_DEADLINE = (6, 55)
BRIEFING_WAIT = (8, 0)   # 토 1차: 묶음이 늦으면 이 시각까지 다시 본다
WEEKDAY = "월화수목금토일"


def _d(day):
    return datetime.strptime(day, "%Y-%m-%d")


def kind_of(day, slot):
    """(kind, 시장) 또는 None (평일 편)."""
    return KINDS.get((_d(day).weekday(), slot))


def owned(day, slot):
    return (_d(day).weekday(), slot) in OWNED


def publish_at(day, slot):
    t = PUBLISH_AT.get((_d(day).weekday(), slot))
    return f"{day}T{t}:00+09:00" if t else None


def _label(key):
    """'2026-11-24-pm' → '11월 24일(화) 저녁 한국 편'."""
    d = _d(key[:10])
    return f"{d.month}월 {d.day}일({WEEKDAY[d.weekday()]}) {'아침 미국' if key.endswith('am') else '저녁 한국'} 편"


# ---------- 재료: 그 주 시황 글 ----------

def column_keys(day, slot):
    """(주재료 글 키, 참고 글 키). 58절 Q49 표."""
    d, wd = _d(day), _d(day).weekday()

    def k(n, s):
        return f"{d - timedelta(days=n):%Y-%m-%d}-{s}"
    if (wd, slot) == (5, "pm"):    # 토 한국 돌아보기: 월 ~ 금 저녁 편 + 그날 아침 미국 편(tail)
        return [k(n, "pm") for n in (5, 4, 3, 2, 1)], [k(0, "am")]
    if (wd, slot) == (6, "am"):    # 일 미국 돌아보기: 화 ~ 토 아침 편 (월 ~ 금 미국장)
        return [k(n, "am") for n in (5, 4, 3, 2, 1)], []
    if (wd, slot) == (6, "pm"):    # 일 한국 미리 보기: 목 · 금 저녁 편(views, 70절 Q66) · 토 한국 돌아보기 · 일 미국 돌아보기
        return [k(3, "pm"), k(2, "pm"), k(1, "pm")], [k(0, "am")]
    if (wd, slot) == (0, "am"):    # 월 미국 미리 보기: 금 · 토 아침 편(목 · 금 미국장) · 일 미국 돌아보기
        return [k(3, "am"), k(2, "am"), k(1, "am")], []
    return [], []


def load_columns(keys, log=print):
    """[(키, 문서)] — status ready만. 없거나 skip이면 빼고 로그."""
    import store
    db = store.init()
    out = []
    for k in keys:
        snap = db.collection("columns").document(k).get()
        d = (snap.to_dict() or {}) if snap.exists else None
        if not d or d.get("status") != "ready":
            log(f"  시황 글 {k}: {'없음' if not d else d.get('status')} → 뺌")
            continue
        out.append((k, d))
    return out


def column_text(key, d):
    import commentary as c
    head = _label(key) + (" · 주간 " + ("돌아보기" if d["kind"] == "week-review" else "미리 보기") if d.get("kind") else "")
    lines = [f"[시황 글 {head}] 제목: {d.get('title', '')}", f"한눈에 보기: {c.unmark(d.get('overview', ''))}"]
    lines += [f"- {x.get('heading', '')}: {c.unmark(x.get('body', ''))}" for x in d.get("drivers") or []]
    if d.get("takeaway"):
        lines.append(f"업종 · 종목 흐름: {d['takeaway']}")
    t = d.get("tail") or {}
    if t.get("body"):
        lines.append(f"- {t.get('heading', '')}: {c.unmark(t['body'])}")
    return "\n".join(lines)


# ---------- 숫자 대조: 주간 값 · 요일별 값 · 금요일 밤 미국장 ----------

class _View:
    """field_number_problem에 넘기는 묶음 한 칸 (close만)."""
    def __init__(self, close):
        self.briefing, self.field_n = {"close": close}, 0


def _views(b, market):
    w = b.get("week") or {}
    weekly = _View({"indices": w.get("indices") or [], "sectors": w.get("sectors") or []})
    days = [_View({"indices": x.get("indices") or []}) for x in w.get("days") or []]
    us = b.get("us_last") or {}
    us_v = _View({"indices": us.get("indices") or [], "sectors": us.get("sectors") or []}) if market == "KR" and us else None
    return weekly, days, us_v


def field_check(ctx):
    """주간 편 묶음 칸 대조: 주간 등락과 다르면, 지수는 그 주 어느 하루 값과 맞아도 통과 ('수요일 코스피 2% 하락').
    미리 보기는 일정 숫자 검사(73절)도 같은 자리에서 본다."""
    import commentary as c
    weekly, days, _ = ctx.week_views
    index_names = {str(x.get("name") or "") for x in weekly.briefing["close"]["indices"]}
    words, cols = getattr(ctx, "sched_words", None), getattr(ctx, "cols_text", "")
    pair_src = ctx.material + "\n" + _bundle_pairs(json.loads(getattr(ctx, "briefing_json", "") or "{}"))   # Q72 대조 재료: 방송 · 시황 글 + 묶음 이름별 등락

    col_sents = getattr(ctx, "col_sents", [])

    def check(s, _ctx):
        before = weekly.field_n
        p = c.field_number_problem(s, weekly)
        ctx.field_n = getattr(ctx, "field_n", 0) + weekly.field_n - before
        if p and any(n and n in p for n in index_names) and any(c.field_number_problem(s, v) is None for v in days):
            p = None
        p = p or (schedule_number_problem(s, words, cols) if words else None)
        p = p or pair_number_problem(s, pair_src) or crowded_problem(s) or paren_problem(s)
        p = p or (None if _ctx == "nocopy" else copy_problem(s, col_sents))
        return p or (foreign_total_problem(s) if getattr(ctx, "foreign_pending", False) else None)
    return check


# 77절 Q72: 이름 + 등락 % 는 재료에 그 이름과 그 숫자가 가까이 함께 있어야 한다
# ('주말 엔비디아가 9% 하락' — 9는 재료 어딘가에 있어 숫자 대조를 지났지만 엔비디아 곁에는 없었음)
_PAIR = re.compile(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*%\s*(?:가까이|넘게|안팎|이상|대)?\s*(?:하락|급락|상승|급등|내|올|떨어|뛰|밀|빠지|오르)")
_PAIR_WORD = re.compile(r"[가-힣A-Za-z&]{2,15}")
_PAIR_TAIL = re.compile(r"(?:가|이|는|은|도|의|와|과)$")
_PAIR_SKIP = {"주간", "이번", "지난", "주말", "금요일", "하루", "전날", "전주", "모두", "각각", "업종", "지수", "종목", "주가", "연속",
              "거래일", "급락", "하락", "상승", "급등", "한때", "장중"}
_PCT = re.compile(r"(?<![\d.,])(\d+(?:\.\d+)?)\s*%")


def _bundle_pairs(b):
    """묶음에서 이름 · 등락률이 함께 있는 칸 → 한 줄씩 '엔비디아 -5.54% 1.84% …' (일별 값 포함)"""
    out = []

    def walk(o):
        if isinstance(o, dict):
            if o.get("name") and any(isinstance(o.get(k), (int, float)) for k in ("chg_pct", "chg_week")):
                vals = [o.get(k) for k in ("chg_pct", "chg_week")] + [d.get("chg_pct") for d in o.get("daily") or [] if isinstance(d, dict)]
                out.append(f"{o['name']} " + " ".join(f"{abs(v)}%" for v in vals if isinstance(v, (int, float))))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(b)
    return "\n".join(out)


def pair_number_problem(s, material):
    for m in _PAIR.finditer(s):
        v = float(m.group(1))
        names = []
        for w in _PAIR_WORD.findall(s[max(0, m.start() - 25):m.start()]):
            w2 = _PAIR_TAIL.sub("", w) if len(w) > 2 else w
            for x in (w, w2):
                if x not in _PAIR_SKIP and x in material and x not in names:
                    names.append(x)
        if not names:   # 재료에 없는 이름이면 다른 검사(말한 사람 · 숫자)가 본다
            continue
        ok = False
        for name in names:
            for line in (l for l in material.split("\n") if name in l):
                i = line.index(name)
                near = line[max(0, i - 40):i + len(name) + 80]
                if any(abs(float(x) - v) <= max(0.051, v * 0.01) for x in _PCT.findall(near)):
                    ok = True
        if not ok:
            return f"재료에 없는 숫자 — {names[-1]} 곁의 {m.group(1)}%는 재료에서 그 이름과 함께 나오지 않는다 (다른 기간 · 다른 종목 값일 수 있음)"
    return None


# 77절 Q78: 괄호 안 소속 끝에 조사가 붙음 ('마이클 맥키(블룸버그 텔레비전 기자는)')
_PAREN_JOSA = re.compile(r"\(([^()]{2,40}?)(?:은|는|을|를)\)|\(([^()]{0,40}?(?:기자|CEO|대표|팀장|부장|이사|애널리스트|연구원|센터장|진행자|전략가|본부장|위원))(?:이|가)\)")


def paren_problem(s):
    m = _PAREN_JOSA.search(s)
    if m:
        return f"괄호 안 소속 끝에 조사 '{m.group()}' — 조사는 괄호 밖에 둔다 ('이름(소속)은')"
    return None


# 77절 Q76: 한 문장에 숫자가 너무 많으면 나눈다 (날짜 · 요일 · 시각 숫자는 세지 않는다)
_COUNT_NUM = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)*(?!\s*(?:월|일|년|시|분기|:\d|\d))")
MAX_SENTENCE_NUMS = 4


def crowded_problem(s):
    import commentary as c
    n = len(_COUNT_NUM.findall(re.sub(r"S&P\s*500|러셀\s*2000|나스닥\s*100|코스닥\s*150|코스피\s*200", "", s)))
    if n > MAX_SENTENCE_NUMS:
        return f"{c.SOFT}한 문장에 숫자 {n}개 — 3개 안팎으로 줄이거나 문장을 나눈다"
    return None


# 76절: 외국인 값이 빠진 날(foreign_pending)이 있으면 다 찬 한 주로 읽히는 말을 막는다
_FOREIGN_WEEK = re.compile(r"(?:이번\s*주|한\s*주|주간|일주일)[^.。]{0,12}외국인|외국인[^.。]{0,8}(?:주간|한\s*주|이번\s*주)")
_FOREIGN_TOTAL = re.compile(r"합계|합산|총\s|누적|전체|내내|모두")
_FOREIGN_UNTIL = re.compile(r"[월화수목금]요일\s*까지|\d+일\s*까지")


def foreign_total_problem(s):
    """외국인 한 주 흐름을 '이번 주 합계'처럼 다 찬 주로 쓰면 문제. '목요일까지 …'처럼 끝날을 밝히면 통과."""
    if not _FOREIGN_WEEK.search(s) or _FOREIGN_UNTIL.search(s):
        return None
    if _FOREIGN_TOTAL.search(s) or re.search(r"주간\s*(?:순매수|순매도)", s):
        return "외국인 값이 빠진 날이 있어 한 주 전체로 쓸 수 없음 — 값이 있는 마지막 날까지로 ('목요일까지 …')"
    return None


# ---------- 70절 Q68 · 74절: chart.after 문장 세기 (블로그와 같은 법) ----------
# 문장 끝 = '다.' 또는 강조 표시가 마침표 앞에서 닫힌 '다**.' · '다==.', 뒤가 공백이거나 글 끝.
# 평일 검사용 sentences()(. ! ? 뒤 공백)와 다르다 → chart.after 숫자는 반드시 이것으로 센다
CHART_END = re.compile(r"다(?:\*\*|==)?\.(?=\s|$)")


def chart_sentences(text):
    """본문 → 블로그가 세는 문장들. chart.after = 이 목록에서 몇째 문장 뒤 (0 = 본문 앞)."""
    out, at = [], 0
    for m in CHART_END.finditer(text or ""):
        out.append(text[at:m.end()].strip())
        at = m.end()
    rest = (text or "")[at:].strip()
    return out + ([rest] if rest else [])


# ---------- 73절: 미리 보기 일정 숫자 (지난번 값 · 예상치는 묶음에 없다) ----------

_SCHED_STOP = {"미국", "한국", "중국", "일본", "유럽", "발표", "주간", "장중", "다음", "마감", "뒤", "날", "동향"}
_SCHED_ALIAS = {"CPI": ["소비자물가", "물가"], "PPI": ["생산자물가"], "FOMC": ["연준", "기준금리", "금리 결정"],
                "고용보고서": ["고용 보고서", "비농업", "실업률", "고용 지표"], "실업수당": ["실업수당"],
                "수출입": ["수출", "수입", "무역수지"], "만기": ["만기"]}
# 날짜 · 시각 · 지수 이름 속 숫자는 일정 숫자가 아니다 → 지우고 본다
_SCHED_SAFE = re.compile(r"\d{4}년|\d{1,2}\s*~\s*\d{1,2}일|\d{1,2}월(\s*\d{1,2}일)?|\d{1,2}일|\d{1,2}:\d{2}"
                         r"|\d{1,2}시(\s*\d{1,2}분|\s*반)?|S&P\s*500|러셀\s*2000|코스피\s*200|나스닥\s*100")
_SCHED_EXPECT = re.compile(r"(예상치|컨센서스|전망치|시장\s*예상|예상\s*범위|지난달|전월|직전|전년\s*동월|이전\s*발표)[^.?!]{0,15}?\d")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def schedule_words(b):
    """next_week.items 일정 이름 → 문장에서 찾을 낱말들."""
    out = set()
    for x in (b.get("next_week") or {}).get("items") or []:
        for t in re.split(r"[\s()·~,/]+", str(x.get("what") or "")):
            if len(t) >= 2 and not re.search(r"\d", t) and t not in _SCHED_STOP:
                out.add(t)
                for k, v in _SCHED_ALIAS.items():
                    if k in t:
                        out.update(v)
    return sorted(out, key=len, reverse=True)


def schedule_number_problem(s, words, cols=""):
    """일정 이름 바로 곁(앞 4자 · 뒤 15자)에 숫자가 붙거나 '예상치 · 지난달 …' 뒤에 숫자가 오면 걸림.
    그 숫자가 그 주 평일 시황 글에 이미 있으면 통과 (73절: 평일 글 숫자를 옮기는 것은 된다)."""
    t = _SCHED_SAFE.sub(lambda m: " " * len(m.group()), s)
    spans = [(m.start(), m.end() + 8) for m in _SCHED_EXPECT.finditer(t)]
    for w in words:
        for m in re.finditer(re.escape(w), t):
            spans.append((max(0, m.start() - 4), m.end() + 15))
    for a, z in spans:
        nums = [m.group() for m in _NUM.finditer(t) if a <= m.start() < z]   # 숫자는 잘리지 않게 통째로
        nums = [n for n in nums if not re.search(rf"(?<![\d.,]){re.escape(n)}(?![\d.,]\d|\d)", cols)]
        if nums:
            return (f"일정 숫자 {', '.join(nums)}: 지난번 값 · 예상치는 묶음에 없어 쓰지 않는다 "
                    "(일정은 요일 · 한국 시각 · 이름으로만, 73절)")
    return None


# ---------- 프롬프트 ----------

WEEK_PROMPT = """당신은 주식 투자 블로그 '알파스코프'의 시황 기자입니다. 재료는 아래 주간 데이터 · 이번 주에 나간 시황 글 · 방송 요약뿐입니다.
문체: 모든 문장을 '-습니다'체로 끝냅니다 ('마감했습니다', '이끌었습니다', '변수입니다'). '-다'체('마감했다')는 쓰지 않습니다.

이번 글: {what}
다루는 주: {span}
답하는 질문 하나: {question}

독자는 이 글 하나로 {reader}를 알고 싶어 합니다. 숫자 확인은 블로그가 주간 지수 칸 · 요일별 흐름 · 업종 표 · 일정 표로 따로 그립니다.
이 글은 날짜순으로 하루씩 늘어놓는 일지가 아니라, 문장과 문장이 원인 → 결과 → 남은 것으로 이어지는 전문가 시황입니다.

길이: overview · drivers 본문{len_more}을 모두 합쳐 {length} (공백 포함, 강조 표시 빼고). 넘치면 문장을 줄인다.

JSON 객체 하나로만 답합니다:
{schema}

drivers: 아래 '변수 후보'에서 고르고 가장 가까운 후보 번호를 cand에 적는다. 한 변수에 여러 후보(여러 요일)가 묶여도 된다. 변수끼리 내용이 겹치지 않게 한다. {n_drivers}
{drivers_rule}
강조 표시 (overview · drivers[].body{tail_mark}에만. 다른 칸에는 넣지 않는다):
- **말** = 결과 · 핵심 사실 (지수 · 종목의 결정적 움직임, 실적 숫자, 발표된 결정 · 일정). 문단마다 1곳.
- ==말== = 원인 · 변수 · 해석 · 갈림길. 문단마다 1~2곳.
- 감싸는 것은 5~25자 안팎의 짧은 말 덩어리. 문장 전체 · 사람 이름만 · 숫자 하나만은 감싸지 않는다. 표시 안에 다른 표시를 넣지 않고, 마침표는 표시 밖에 둔다.
banner (글 맨 위 그림에 얹는 짧은 글자. title을 짧게 줄인 말이고 새 주장을 넣지 않는다):
- titles: 제목 후보 2~3개, 좋은 것부터. 후보마다 [첫 줄, 2번째 줄], 띄어쓰기를 빼고 줄마다 한글 10자 이내.
- keys: 시장 요약 2~3개, 띄어쓰기를 빼고 다 합쳐 한글 20자 이내, '무엇 + 방향 낱말' 꼴.
- 숫자 · % · 금액('사흘 연속' · '세 번째' 같은 세는 말도) · 줄표(—)를 넣지 않는다.

{rules}
- 같은 회사 · 사람 이름은 글 전체에서 한 꼴로 쓴다. 재료마다 표기가 다르면 이번 주에 나간 시황 글의 꼴을 따른다 (회사는 '오픈AI'처럼).
- 소속이 재료에서 깨져 보이면(뜻이 안 되는 회사 이름) 회사 이름만 쓴다 ('UBS').
- 한 문장에 숫자는 3개 안팎까지. 더 많으면 문장을 나누거나 덜 중요한 숫자를 뺀다.
- 일정 시각은 일정 표에 적힌 한국 날짜 · 요일 · 시각 그대로 쓴다 ('다음 날' 같은 말을 붙이지 않는다).

숫자: {numbers_rule}

변수 후보:
{cands}

{extra}{fields}주간 데이터 (블로그 묶음):
{bundle}

이번 주에 나간 시황 글 (사실 · 숫자 · 말한 사람은 이 글들과 주간 데이터 · 방송 요약에 있는 것만 쓴다):
{columns}

방송 요약 ({n}개{span_b}):
{material}
"""

REVIEW_SCHEMA = """{{
  "title": "한 주의 주제만 (30자 안팎). 날짜 · '주간 시황' 같은 앞머리와 줄표(—)는 쓰지 않는다 (블로그가 붙임)",
  "summary": "검색 설명용 한 문장, 45자 안",
  "overview": "한눈에 보기. 3문장 한 문단: ① 한 주가 어떻게 흘렀나 ② 왜 (원인 한두 가지를 인과로) ③ 다음 주에 남은 것. 지수 종가 · 주간 등락 숫자는 쓰지 않는다 (화면에 주간 지수 칸이 따로 있다). 강조 표시를 넣는다",
  "drivers": [
    {{"cand": 변수 후보 번호 (숫자),
      "heading": "물음에 답하는 꼴 ('… 까닭', 15자 안)",
      "body": "한 문단 6~7문장. 하루씩 보면 안 보이고 한 주를 합쳐야 보이는 것 하나 (지수끼리 차이 · 종목 한 주 등락 · 수급과 지수의 엇갈림). 어느 요일 일인지 밝힌다 ('수요일 …'). 무슨 일 → 왜 → 엇갈리는 시각 · 남은 것으로 잇는다. 종목 한 주 등락은 week.movers, 외국인 하루씩은 week.foreign_days 숫자로. 평일 시황 글 문장을 옮기지 않고 새로 쓴다. 강조 표시를 넣는다",
      "chart": {chart_kinds}}}
  ],
  "day_notes": {{"YYYY-MM-DD": "장이 열린 날마다 그날 지수를 움직인 까닭 한 문장 (50자 안팎, '-습니다'체, 강조 표시 없이). 날짜는 week.days 의 date 그대로"}},
  "takeaway": "한 주 업종 · 종목 흐름의 뜻 한 문장 ('-습니다'체). 숫자 없이, 혼자 읽히게 ('이는 · 이처럼 · 결국'으로 시작하지 않는다). 강조 표시는 넣지 않는다",
  "sectors": [{{"name": "업종 이름 (주간 데이터 week.sectors에 적힌 그대로)", "check": "다음 주에 볼 것 한 구절 (20자 안)"}}],
  "thoughts": [{{"when": "의견이 실린 장 날짜 — 아래 'when 값' 가운데 하나를 글자 그대로",
                 "said": "그 시황 글에 실린 전문가 의견 1~2문장 (누가 · 무엇을, 말한 사람 표기는 그 글 그대로). 글에 없던 의견을 만들지 않는다",
                 "target": "의견이 가리킨 지수 · 업종 · 종목 이름 하나 (주간 데이터 week.indices · week.sectors · week.movers 의 name 그대로, 없으면 빈 글)",
                 "dir": "의견이 본 방향 up | down | none",
                 "verdict": "맞음 | 빗나감 | 지켜볼 일 (한 주 숫자로 판정이 안 되거나 기한이 남은 의견은 지켜볼 일)",
                 "line": "한 줄 결론 (30자 안, '-습니다'체)",
                 "result": "풀이 2~3문장, 주간 데이터 숫자로 ('-습니다'체)"}}],
  "records_notes": {{"기록 url": "아래 '기록' 줄마다 한 주 동안 어떻게 움직였는지 1~2문장 ('-습니다'체, 그 줄의 note를 풀어서)"}},{tail}
  "banner": {{"titles": [["첫 줄", "2번째 줄"], ["첫 줄", "2번째 줄"]], "keys": ["무엇 + 방향 낱말", "…"]}},
  "tickers": ["본문에 이름이 나온 종목의 티커 (재료에 적힌 그대로)"],
  "sources": [근거로 쓴 방송 영상 번호 (숫자, 없으면 빈 배열)]
}}"""

TAIL_SCHEMA = """
  "tail": {{"heading": "금요일 밤 미국장 대목 소제목 (15자 안, 명사구. 예: '금요일 밤 뉴욕증시')",
            "body": "2~3문장: 금요일 밤 미국장이 어떻게 끝났나와 그 까닭. 숫자는 주간 데이터 us_last와 '그날 아침 미국 편' 글에 있는 것만. 한국장 이야기는 쓰지 않는다. 강조 표시는 drivers 본문과 같이"}},"""

PREVIEW_SCHEMA = """{{
  "title": "{title_rule}",
  "summary": "검색 설명용 한 문장, 45자 안",
  "overview": "한눈에 보기. 3문장 한 문단: ① 지난주 장이 어디서 끝났나 ② {big} ③ 무엇이 갈리나. 지수 종가 · 등락 숫자는 쓰지 않는다. 강조 표시를 넣는다",
  "drivers": [
    {{"cand": 변수 후보 번호 (숫자),
      "heading": "{when_word} 볼 것 (15자 안)",
      "body": "한 문단 3문장 (많아도 4): ① 무슨 일정이 언제 (요일 · 한국 시각, 일정 표에 적힌 대로) ② 왜 중요한가, 지난주 흐름과 이어서 ③ 엇갈리는 시각 또는 확인할 것. 강조 표시를 넣는다"}}
  ],
  "watch": [{{"sector": "업종 이름 (week.sectors 의 name 글자 그대로)", "event": "일정 표 가운데 하나 ('요일 시각 이름', 예: '화 09:00 수출입 동향')",
              "why": "그 일정에 그 업종의 무엇이 나오는지 1~2문장 (대표 종목 이름 가능). 오른다 · 내린다 · 주목 · 유망은 쓰지 않는다. 일정 숫자(지난번 값 · 예상치)는 쓰지 않는다"}}],
  "views": [{{"when": "의견이 실린 장 날짜 — 아래 'when 값' 가운데 하나를 글자 그대로", "said": "그 시황 글에 실린, 앞으로를 본 전문가 의견 1~2문장 (말한 사람 표기는 그 글 그대로)",
              "check": "이번 주에 그 의견을 확인할 숫자 · 일정 한 문장 ('-습니다'체)"}}],
  "carry": {{"when 값": "아래 '지난 돌아보기에서 넘어온 질문' 마다 이번 주 확인할 것 한 문장 ('-습니다'체)"}},
  "records_notes": {{"기록 url": "아래 '기록' 줄마다 어디서 출발하는지 1~2문장 ('-습니다'체)"}},{earnings}
  "banner": {{"titles": [["첫 줄", "2번째 줄"], ["첫 줄", "2번째 줄"]], "keys": ["무엇 + 방향 낱말", "…"]}},
  "tickers": ["본문에 이름이 나온 종목의 티커 (재료에 적힌 그대로)"],
  "sources": [근거로 쓴 방송 영상 번호 (숫자, 없으면 빈 배열)]
}}"""


EARNINGS_SCHEMA = """
  "earnings_note": "미국 편: 주간 데이터 earnings.items 가 비었을 때만 한 문장 ('이번 주에는 … 없습니다. … earnings.after'), 있으면 빈 글","""


def _span(b):
    w = b.get("week") or {}
    nw = b.get("next_week") or {}
    f = lambda x: f"{_d(x).month}월 {_d(x).day}일({WEEKDAY[_d(x).weekday()]})" if x else "?"
    last = f"지난 한 주 {f(w.get('from'))} ~ {f(w.get('to'))}" if w.get("from") else ""
    nxt = f"다음 한 주 {f(nw.get('from'))} ~ {f(nw.get('to'))}" if nw.get("from") else ""
    return " · ".join(x for x in (last, nxt) if x) or "(묶음에 기간 없음)"


US_AFTER = re.compile(r"장\s*마감\s*(?:뒤|후)|after\s*(?:the\s*)?close", re.I)
US_BEFORE = re.compile(r"장\s*(?:시작|개장)\s*(?:전|앞)|before\s*(?:the\s*)?open", re.I)
NEXT_DAY = re.compile(r"\s*\(?\s*다음\s*날\s*\)?")


def _schedule_lines(b, market):
    """next_week 일정 → 프롬프트 줄. 그 편 시장 일정을 먼저 (한국 미리 보기는 한국 일정이 앞)."""
    items = list((b.get("next_week") or {}).get("items") or [])
    items.sort(key=lambda x: (str(x.get("market") or "").upper() != market, str(x.get("day") or ""), str(x.get("time") or "")))
    out = []
    for x in items:
        day = str(x.get("day") or "")
        t = str(x.get("time") or "").strip()
        try:
            dd = _d(day)
            if NEXT_DAY.search(t):   # 77절 Q75: '04:00 (다음 날)' → 한국 날짜로 하루 넘겨 '12월 10일(목) 04:00'
                dd, t = dd + timedelta(days=1), NEXT_DAY.sub("", t).strip()
            elif str(x.get("market") or "").upper() == "US" and US_AFTER.search(t):   # 77절 Q77: 미국 날짜 장 마감 뒤 = 한국 다음 날 아침
                dd, t = dd + timedelta(days=1), "아침"
            elif str(x.get("market") or "").upper() == "US" and US_BEFORE.search(t):   # 미국 장 시작 전 = 한국 같은 날 밤
                t = "밤"
            when = f"{dd.month}월 {dd.day}일({WEEKDAY[dd.weekday()]})"
        except ValueError:
            when = f"{day} {x.get('weekday') or ''}".strip()
        out.append({"market": str(x.get("market") or "").upper(), "what": str(x.get("what") or "").strip(),
                    "text": f"{when}{' ' + t + ' (한국 시각)' if t else ''} {x.get('what') or ''} [{x.get('market') or '?'}]".strip()})
    return out


def _numbers_rule(b, kind, market):
    w = b.get("week") or {}
    r = ("지수 · 업종 주간 등락은 주간 데이터 week.indices · week.sectors 값을 쓴다 (주간 등락 = 지난주 마지막 종가 → 이번 주 마지막 종가). "
         "어느 하루의 지수 등락은 week.days 값을 쓰고 그날 요일을 밝힌다. 이번 주 시황 글에 나온 숫자는 그 글이 다룬 날의 숫자로만 쓰고 주간 숫자와 섞지 않는다. "
         "등락은 부호 없이 방향 말로 ('0.94% 상승').")
    if market == "KR" and w.get("figures"):
        r += (" 외국인 순매수 주간 합 · 원/달러 주간 변화는 week.figures 값을 쓴다. 외국인 순매수는 days에 적힌 날까지의 합이라 "
              "그 마지막 날을 밝혀 쓴다 ('목요일까지 외국인은 …').")
    if market == "KR" and w.get("foreign_pending"):   # 76절
        r += (f" 외국인 값이 아직 없는 날({', '.join(map(str, w['foreign_pending']))})이 있다. 외국인 흐름은 그날을 뺀 "
              "값이 있는 마지막 날까지로만 쓴다 ('목요일까지 나흘 연속 순매수'). '이번 주 외국인 합계'처럼 다 찬 한 주로 읽히는 말은 쓰지 않는다.")
    derived = [str(x.get("name")) for x in w.get("indices") or [] if x.get("prev_basis") == "derived"]
    if derived:   # 59절: 지난주 묶음이 없어 되짚은 기준 → 주간 등락 숫자를 쓰지 않는다
        r += f" {' · '.join(derived)}의 주간 등락은 기준 종가가 되짚은 값이라 숫자로 쓰지 않는다 (오름 · 내림 방향만)."
    if w.get("missing_days"):
        r += f" 데이터가 빠진 날({', '.join(map(str, w['missing_days']))})이 있다. 주간 숫자는 그날을 빼고 셈한 값이고, 그날 일은 숫자로 쓰지 않는다."
    if kind == "week-review" and market == "KR" and b.get("us_last"):
        r += " 금요일 밤 미국장 숫자는 us_last 값만 tail에 쓴다."
    if kind == "week-preview":
        r += " 지수가 얼마까지 간다 · 오른다 · 내린다는 판단은 쓰지 않는다. 일정과 갈림길만 쓴다."
    return r


def _what(kind, market):
    return {("week-review", "KR"): ("한국 지난 한 주 돌아보기 (토요일 아침에 읽힘)", "이번 주 한국장은 어디서 어디로 갔고, 무엇이 한 주를 움직였나",
                                    "한 주 동안 장이 왜 그렇게 움직였는지"),
            ("week-review", "US"): ("미국 지난 한 주 돌아보기 (일요일 아침에 읽힘)", "이번 주 미국장은 어디서 어디로 갔고, 무엇이 한 주를 움직였나",
                                    "한 주 동안 장이 왜 그렇게 움직였는지"),
            ("week-preview", "KR"): ("한국 다음 한 주 미리 보기 (일요일 아침에 읽힘)", "다음 주 한국장에서 무엇을 봐야 하나",
                                     "다음 주에 무엇이 장을 가를지"),
            ("week-preview", "US"): ("미국 이번 주 미리 보기 (월요일 아침에 읽힘, 이번 주 첫 미국장은 오늘 밤)", "이번 주 미국장에서 무엇을 봐야 하나",
                                     "이번 주에 무엇이 장을 가를지")}[(kind, market)]


def _candidates(kind, market, main_cols, b):
    """[{topic, text}] — 돌아보기는 그 주 시황 글의 변수, 미리 보기는 일정."""
    import commentary as c
    out = []
    if kind == "week-review":
        out += _week_cands(b, market)   # 69절: 한 주를 합쳐야 보이는 것
        for k, d in main_cols:
            for x in d.get("drivers") or []:
                body = c.unmark(x.get("body", ""))
                first = (c.sentences(body) or [""])[0][:90]
                out.append({"topic": x.get("heading", ""), "text": f"[{_label(k)}] {x.get('heading', '')} — {first}"})
    else:
        sched = _schedule_lines(b, market)
        # 한국 미리 보기의 미국 일정은 한국장에 영향 줄 것만 (57절) → 후보에는 넣되 뒤로, 많아도 4개
        mine = [x for x in sched if x["market"] == market]
        other = [x for x in sched if x["market"] != market][:4 if market == "KR" else 2]
        out = [{"topic": x["what"], "text": x["text"]} for x in mine + other]
    out = out[:14]
    for n, x in enumerate(out, 1):
        x["text"] = f"{n}. {x['text']}"
    return out


# ---------- 69절 ② ③ 칸: thoughts · records_notes · watch · views · carry · earnings_note ----------

def when_of(key):
    """시황 글 키 → 그 글이 다룬 장 날짜 '11.23 월' (한국 저녁 편 = 그날, 미국 아침 편 = 전날 미국장)."""
    d = _d(key[:10]) - timedelta(days=1 if key.endswith("am") else 0)
    return f"{d.month}.{d.day} {WEEKDAY[d.weekday()]}"


def _weekday_whens(cols):
    """평일 시황 글(주간 글 빼고)만 → {when: 키}."""
    return {when_of(k): k for k, d in cols if not d.get("kind")}


def _prev_preview(day, slot):
    """돌아보기가 먼저 판정할 지난 미리 보기 키 (한국 토 pm ← 지난 일 pm, 미국 일 am ← 지난 월 am)."""
    d = _d(day)
    return f"{d - timedelta(days=6):%Y-%m-%d}-{slot}"


def _forecast_lines(b, open_only):
    """records.forecasts → [(url, 설명 줄)] — 국면 note 가 있는 줄만 (12-09 전 묶음은 null → 뺌, 69절)."""
    out = []
    for x in (b.get("records") or {}).get("forecasts") or []:
        if open_only and not x.get("open"):
            continue
        parts = []
        for k in ("start", "end", "closed"):
            v = x.get(k) or {}
            if v.get("note") or v.get("state") or v.get("result"):
                parts.append(f"{k}: {v.get('day') or ''} {v.get('state') or v.get('result') or ''} — {v.get('note') or ''}".strip())
        if x.get("url") and parts:
            out.append((x["url"], f"- {x['url']} | {x.get('label') or ''} | " + " / ".join(parts)))
    return out


def fields_material(kind, market, day, slot, main_cols, b, log=print):
    """② ③ 칸 재료 프롬프트 글 + 검사에 쓸 허용 값. → (글, 허용 dict)"""
    allow = {"forecasts": {}, "whens": {}, "carry": {}, "prev_views": []}
    out = []
    if kind == "week-review":
        allow["whens"] = _weekday_whens(main_cols)
        prev = load_columns([_prev_preview(day, slot)], log)
        views = [v for _, d in prev for v in d.get("views") or [] if isinstance(v, dict)]
        allow["prev_views"] = views
        out.append("when 값 (thoughts.when 은 이 가운데 하나, 그 날짜 시황 글에 실린 의견만): "
                   + (" · ".join(f"{w} = {_label(k)}" for w, k in allow["whens"].items()) or "(없음 → thoughts 는 빈 배열)"))
        if views:
            out.append("지난 미리 보기의 views (thoughts 에서 이것부터 판정한다, when 그대로):\n"
                       + "\n".join(f"- {v.get('when')} | {v.get('said')} | 확인할 것: {v.get('check')}" for v in views))
        fl = _forecast_lines(b, open_only=False)
    else:
        week_cols = [(k, d) for k, d in main_cols if not d.get("kind")]
        allow["whens"] = _weekday_whens(week_cols)
        out.append("when 값 (views.when 은 이 가운데 하나, 그 날짜 시황 글에 실린 앞으로를 본 의견만): "
                   + (" · ".join(f"{w} = {_label(k)}" for w, k in allow["whens"].items()) or "(없음 → views 는 빈 배열)"))
        review = [d for k, d in main_cols if d.get("kind") == "week-review" and k[:10] == f"{_d(day) - timedelta(days=1):%Y-%m-%d}"]
        carry = {t.get("when"): t for d in review for t in d.get("thoughts") or [] if isinstance(t, dict) and t.get("verdict") == "지켜볼 일"}
        allow["carry"] = carry
        out.append("지난 돌아보기에서 넘어온 질문 (carry 의 키 = when 그대로): "
                   + ("\n" + "\n".join(f"- {w} | {t.get('said')} | {t.get('line')}" for w, t in carry.items()) if carry else "(없음 → carry 는 빈 객체)"))
        out.append("watch 업종 이름 (week.sectors): " + (" · ".join(str(x.get("name")) for x in (b.get("week") or {}).get("sectors") or []) or "(없음 → watch 는 빈 배열)"))
        fl = _forecast_lines(b, open_only=True)
    allow["forecasts"] = dict(fl)
    out.append("기록 (records_notes 의 키 = url 그대로, 이 줄들만): " + ("\n" + "\n".join(t for _, t in fl) if fl else "(없음 → records_notes 는 빈 객체)"))
    return "\n\n".join(out) + "\n\n", allow


_WATCH_BAN = re.compile(r"오를|오른다|올라|내릴|내린다|상승|하락|주목|유망|기대주|수혜")


def _field_text(x, ctx, what, log, nocopy=True, max_sent=3):
    """한두 문장 칸 검사 (day_notes 와 같은 길): 걸리면 None, 아니면 표기를 다듬은 글."""
    import commentary as c
    x = c.plain(c._clean(x))
    sents = [c.unmark(y).strip() for y in c.sentences(x)][:max_sent]
    if not sents:
        return None
    for y in sents:
        y2 = c.famous_walk(y)
        p = c.sentence_problems(y2, ctx, False, c.STORY_FORBIDDEN)
        f = ctx.field_check(y2, "nocopy" if nocopy else ctx)
        if f:
            p.append(f)
        if not c.POLITE_END.search(y2):
            p.append("'-습니다'체가 아님")
        p += c.speaker_problems(y2, ctx)[0]
        p = [z for z in p if not z.startswith(c.SOFT)]
        if p:
            log(f"    {what} 뺌 ({' · '.join(p)}):", y)
            return None
    nums = []
    t = c.famous_titled(c.num_fix(c.unsign(" ".join(c.famous_walk(y) for y in sents)), nums))
    c.num_log(nums, log)
    return t


def _target_move(b, target):
    """thoughts.target → (한 주 등락, 작은 움직임 기준). 못 찾으면 None (70절 Q69)."""
    w = b.get("week") or {}
    t = str(target or "").strip()
    if not t:
        return None
    for key, small in (("indices", 0.3), ("sectors", 0.3), ("movers", 1.0)):
        for x in w.get(key) or []:
            if t in (str(x.get("name") or ""), str(x.get("ticker") or "")) and isinstance(x.get("chg_pct"), (int, float)):
                return x["chg_pct"], small
    return None


def thoughts_out(raw, ctx, b, allow, log=print):
    """69절 thoughts. 판정은 한 주 등락과 맞대어 거른다 (70절 Q69): 맞음 · 빗나감이 숫자와 어긋나면 그 줄을 뺀다."""
    out = []
    for t in ((raw or {}).get("thoughts") or [])[:4]:
        if not isinstance(t, dict):
            continue
        when, verdict = str(t.get("when") or "").strip(), str(t.get("verdict") or "").strip()
        if when not in allow["whens"]:
            log(f"  thoughts 뺌: when '{when}' 이 그 주 시황 글 날짜가 아님")
            continue
        if verdict not in ("맞음", "빗나감", "지켜볼 일"):
            log(f"  thoughts {when} 뺌: verdict '{verdict}'")
            continue
        if verdict != "지켜볼 일":   # 기한이 남은 의견 등 '지켜볼 일'은 AI 판정을 따른다
            mv, d = _target_move(b, t.get("target")), str(t.get("dir") or "")
            if mv is None or d not in ("up", "down") or abs(mv[0]) < mv[1]:
                log(f"  thoughts {when} 뺌: '{verdict}' 인데 숫자로 판정 안 됨 (target {t.get('target')!r} · dir {d} · {mv})")
                continue
            code = "맞음" if (mv[0] > 0) == (d == "up") else "빗나감"
            if code != verdict:
                log(f"  thoughts {when} 뺌: AI '{verdict}' ≠ 숫자 '{code}' ({t.get('target')} {mv[0]:+.2f}%)")
                continue
        said = _field_text(t.get("said"), ctx, f"thoughts {when} said", log, nocopy=True, max_sent=2)
        line = _field_text(t.get("line"), ctx, f"thoughts {when} line", log, nocopy=True, max_sent=1)
        result = _field_text(t.get("result"), ctx, f"thoughts {when} result", log, nocopy=False, max_sent=3)
        if not (said and line and result):
            continue
        out.append({"when": when, "said": said, "verdict": verdict, "line": line, "result": result})
    log(f"  thoughts {len(out)}개" + ("" if out else " (빈 배열 → 블로그가 구획을 숨김)"))
    return out


def records_notes_out(raw, ctx, allow, log=print):
    notes = (raw or {}).get("records_notes")
    out = {}
    if not isinstance(notes, dict):
        return out
    for url, x in notes.items():
        if url not in allow["forecasts"]:
            log(f"  records_notes 뺌: 묶음에 없는 url {url}")
            continue
        t = _field_text(x, ctx, "records_notes", log, nocopy=True, max_sent=2)
        if t:
            out[url] = t
    log(f"  records_notes {len(out)}/{len(allow['forecasts'])}개")
    return out


def watch_out(raw, ctx, b, log=print):
    sectors = {str(x.get("name") or "") for x in (b.get("week") or {}).get("sectors") or []}
    whats = [str(x.get("what") or "") for x in (b.get("next_week") or {}).get("items") or []]
    out = []
    for x in ((raw or {}).get("watch") or [])[:3]:
        if not isinstance(x, dict):
            continue
        sec, ev = str(x.get("sector") or "").strip(), " ".join(str(x.get("event") or "").split())
        if sec not in sectors:
            log(f"  watch 뺌: 업종 '{sec}' 이 week.sectors 에 없음")
            continue
        if not any(w and w in ev for w in whats):
            log(f"  watch 뺌: 일정 '{ev}' 이 next_week.items 에 없음")
            continue
        if _WATCH_BAN.search(str(x.get("why") or "")):
            log(f"  watch {sec} 뺌: 방향 · 권유 말 '{_WATCH_BAN.search(str(x.get('why'))).group()}'")
            continue
        why = _field_text(x.get("why"), ctx, f"watch {sec}", log, nocopy=False, max_sent=2)
        if why:
            out.append({"sector": sec, "event": ev, "why": why})
    log(f"  watch {len(out)}개")
    return out


def views_out(raw, ctx, allow, log=print):
    out = []
    for v in ((raw or {}).get("views") or [])[:3]:
        if not isinstance(v, dict):
            continue
        when = str(v.get("when") or "").strip()
        if when not in allow["whens"]:
            log(f"  views 뺌: when '{when}' 이 목 · 금 시황 글 날짜가 아님")
            continue
        said = _field_text(v.get("said"), ctx, f"views {when} said", log, nocopy=True, max_sent=2)
        check = _field_text(v.get("check"), ctx, f"views {when} check", log, nocopy=False, max_sent=1)
        if said and check:
            out.append({"when": when, "said": said, "check": check})
    log(f"  views {len(out)}개")
    return out


def carry_out(raw, ctx, allow, log=print):
    c_ = (raw or {}).get("carry")
    out = {}
    if not isinstance(c_, dict):
        return out
    for when, x in c_.items():
        if when not in allow["carry"]:
            log(f"  carry 뺌: '{when}' 은 지난 돌아보기의 '지켜볼 일' 이 아님")
            continue
        t = _field_text(x, ctx, f"carry {when}", log, nocopy=False, max_sent=1)
        if t:
            out[when] = t
    log(f"  carry {len(out)}/{len(allow['carry'])}개")
    return out


def earnings_note_out(raw, ctx, b, log=print):
    """미국 미리 보기: earnings.items 가 비었을 때만 한 문장 (있으면 블로그가 표로 그림)."""
    if (b.get("earnings") or {}).get("items"):
        return ""
    return _field_text((raw or {}).get("earnings_note"), ctx, "earnings_note", log, nocopy=False, max_sent=1) or ""


# 70절: 평일 시황 글 문장을 옮기지 않는다 · 미리 보기 drivers 에 일정이 빠짐없이
def copy_problem(s, col_sents):
    from difflib import SequenceMatcher
    if len(s) < 25:
        return None
    for x in col_sents:
        m = SequenceMatcher(None, s, x)
        if m.real_quick_ratio() >= 0.8 and m.quick_ratio() >= 0.8 and m.ratio() >= 0.8:
            return "평일 시황 글 문장을 거의 그대로 옮김 — 한 주를 합쳐 새로 쓴다 (69절)"
    return None


def schedule_cover(ctx, b):
    """미리 보기 drivers 에 next_week 일정이 빠졌으면 마지막 문단 끝 문장에 [고쳐 보기만] 으로 단다 (story_problems 자리)."""
    import commentary as c
    items = [x for x in _schedule_lines(b, ctx.market)]

    def check(out):
        text = " ".join(c.unmark(d["body"]) for d in out["drivers"]) + " " + c.unmark(out.get("overview", ""))
        miss = []
        for x in items:
            words = [t for t in re.split(r"[\s()·~,/]+", x["what"]) if len(t) >= 2 and not re.search(r"\d", t) and t not in _SCHED_STOP]
            alias = [a for t in words for k, v in _SCHED_ALIAS.items() if k in t for a in v]
            if words and not any(w in text for w in words + alias):
                miss.append(x["text"].split(" [")[0])
        if not miss or not out["drivers"]:
            return []
        last = c.sentences(out["drivers"][-1]["body"])
        if not last:
            return []
        return [(last[-1], False, [f"{c.SOFT}일정이 빠짐: {' · '.join(miss)} — 이번 주 볼 것 문단에 요일 · 한국 시각 · 이름으로 한 문장씩 넣는다 (69절: 일정을 빠짐없이)"])]
    return check


# ---------- 쓰기 ----------

def compose(day, slot, items, briefing, model=None, log=print, deadline=None, budget=None):
    """재료 → columns 문서 칸 (status 제외). 쓰지 않을 편이면 commentary.Skip. 월요일 아침 편도 이것을 부른다."""
    import commentary as c
    import summarize
    kind, market = kind_of(day, slot)
    wkey = (_d(day).weekday(), slot)
    budget = budget or BUDGETS.get((wkey, 1)) or c.STORY_BUDGET
    if not briefing:
        raise c.Skip("주간 묶음 없음")
    if briefing.get("session") == "closed":
        raise c.Skip("휴장")
    if not briefing.get("week") and not briefing.get("next_week"):
        if wkey == (0, "am"):   # 블로그가 월요일 묶음에 주간 칸을 넣기 전: 지금 월요일 아침 편 그대로
            log("월요일 묶음에 주간 칸(week · next_week)이 없음 → 평일 틀로 씀")
            return c.story_compose(day, slot, items, briefing, model, log, deadline=deadline, budget=budget)
        raise c.Skip("주간 묶음 칸 없음")
    if briefing.get("kind") and briefing["kind"] != kind:
        log(f"묶음 kind {briefing['kind']} ≠ 이 편 {kind} (그대로 씀)")
    main_keys, extra_keys = column_keys(day, slot)
    main_cols, extra_cols = load_columns(main_keys, log), load_columns(extra_keys, log)
    log(f"주간 편 {day}-{slot} {kind} {market}: 시황 글 {len(main_cols)}편 + 참고 {len(extra_cols)}편 · 방송 {len(items)}개")
    if kind == "week-review" and not main_cols:
        raise c.Skip("그 주 시황 글 없음")
    w = briefing.get("week") or {}
    view = dict(briefing)
    view["close"] = {"indices": w.get("indices") or [], "sectors": w.get("sectors") or []}
    keep = c.MAX_MATERIAL_CHARS
    c.MAX_MATERIAL_CHARS = BROADCAST_CHARS
    try:
        ctx = c.Ctx(day, slot, items, view, log)
    finally:
        c.MAX_MATERIAL_CHARS = keep
    ctx.market = market
    bundle = summarize.fix_names(json.dumps({k: v for k, v in briefing.items() if k != "links"}, ensure_ascii=False))
    cols = summarize.fix_names("\n\n".join(column_text(k, d) for k, d in main_cols + extra_cols) or "(없음)")
    # 검사용 재료 = 방송 + 시황 글 (말한 사람 · 숫자 · 날짜 대조), 묶음은 원래 모양
    broadcast = summarize.fix_names(ctx.material)   # 77절 Q73 · Q74: 이름 표기 하나로 ('오픈에이아이' → '오픈AI')
    ctx.material = "\n\n".join(x for x in (broadcast, cols) if x)
    ctx.briefing_json = bundle
    ctx.numbers = summarize.source_numbers(ctx.material + "\n" + bundle)
    ctx.numbers += [("n", float(v)) for v in (500, 2000, 100, 200, 50, 30)]
    ctx.numbers += [(k, abs(v)) for v in c._json_numbers(briefing) for k in ("n", "%")]
    # 60절 시험: week.figures 외국인 순매수 -16404 (unit 억원) → 글의 '1조 6,404억'은 1.6404e12로 읽힌다
    for x in w.get("figures") or []:
        unit = str(x.get("unit") or "")
        scale = 1e8 if unit.startswith("억") else 1e12 if unit.startswith("조") else None
        for v in (x.get("v"), x.get("chg_week")):
            if scale and isinstance(v, (int, float)):
                ctx.numbers.append(("n", abs(v) * scale))
    for k, d in main_cols + extra_cols:   # 시황 글은 이미 채널 2곳 대조를 거친 글 → 비위 주장 대조에서 한 곳으로 센다
        ctx.channel_text[f"시황 글 {k}"] = column_text(k, d)
    nw = briefing.get("next_week") or {}
    for a, z in ((w.get("from"), w.get("to")), (nw.get("from"), nw.get("to"))):
        try:
            a, z = _d(a), _d(z)
        except (TypeError, ValueError):
            continue
        ctx.days |= {(a + timedelta(days=i)).day for i in range(-3, (z - a).days + 4)}
    ctx.days |= {_d(k[:10]).day for k, _ in main_cols + extra_cols}
    ctx.strips = {}
    ctx.week_views = _views(briefing, market)
    if kind == "week-preview":   # 73절: 일정 이름 곁 숫자 검사 (평일 글에 이미 있는 숫자는 통과)
        ctx.sched_words, ctx.cols_text = schedule_words(briefing), cols
    ctx.foreign_pending = bool((briefing.get("week") or {}).get("foreign_pending")) and market == "KR"
    ctx.col_sents = [c.unmark(x) for k, d in main_cols if not d.get("kind")
                     for x in c.sentences(" ".join([d.get("overview", "")] + [y.get("body", "") for y in d.get("drivers") or []]))]
    ctx.field_check = field_check(ctx)
    ctx.driver_cands = _candidates(kind, market, main_cols, briefing)
    review = kind == "week-review"
    secs = [float(x["chg_pct"]) for x in (w.get("sectors") or []) if c._pct(x.get("chg_pct"))]
    ctx.shape = {"mode": "week", "rule": "", "min": 2 if len(ctx.driver_cands) >= 2 else 1, "max": 2 if review else 3, "overview": "3문장",
                 # 69절: 돌아보기 변수 6~7문장 · 1,100~1,400자, 미리 보기 3~4문장 · 800~1,000자 (평일 28절 길이 검사를 그대로 쓰면 줄이라고 고쳐 쓰기만 늘어남, 12-12)
                 "driver_most": 7 if review else 4, "driver_want": "6~7문장" if review else "3문장", "len_max": 1400 if review else 1000,
                 "table": review and bool(secs)}
    ctx.candidates = []   # 관전 포인트 · 장 시작 줄은 쓰지 않는다 (points는 빈 배열, 일정 표는 블로그가 그림)
    ctx.schedule = [] if wkey != (0, "am") else ctx.schedule   # 월요일은 평일 묶음 calendar 날짜 말 대조 그대로
    what, question, reader = _what(kind, market)
    tail = review and market == "KR"
    if review:
        schema = REVIEW_SCHEMA.format(tail=TAIL_SCHEMA.format() if tail else "", chart_kinds=_chart_rule(briefing, market))
        drivers_rule = ("돌아보기: 날짜순으로 하루씩 늘어놓지 않는다. 한 주를 움직인 변수 2~3개로 다시 묶는다. "
                        "sectors는 3~5개, week.sectors에 있는 업종만 (등락 숫자는 블로그가 붙이니 쓰지 않는다). "
                        "다음 주 이야기는 overview 3번째 문장에만 짧게 (미리 보기 편이 따로 있다).")
        if market == "KR":
            drivers_rule += " 외국인 주간 순매수 · 원/달러 주간 변화를 overview나 drivers 한 문장에 넣는다."
        extra = ""
    else:
        big = "이번 주 가장 큰 일정" if wkey == (0, "am") else "다음 주 가장 큰 일정"
        schema = PREVIEW_SCHEMA.format(earnings=(EARNINGS_SCHEMA if market == "US" else ""), title_rule=f"{'이번' if wkey == (0, 'am') else '다음'} 주의 가장 큰 일정 · 갈림길 (30자 안팎). 날짜 · 앞머리 · 줄표(—)는 쓰지 않는다",
                                       big=big, when_word="이번 주")
        drivers_rule = ("미리 보기: drivers는 '이번 주 볼 것'이다. 일정의 요일 · 한국 시각은 아래 일정 표에 적힌 대로만 쓴다. "
                        "일정은 요일 · 한국 시각 · 이름으로만 쓴다. 지난번 발표 값 · 예상치 · 컨센서스 숫자는 묶음에 없으므로 쓰지 않는다 "
                        "(방송 요약 · 아는 지식에서 가져와 채우지도 않는다. 이번 주에 나간 시황 글에 이미 실린 숫자를 그 의견과 함께 옮기는 것은 된다).")
        if market == "KR":
            drivers_rule += " 한국 일정이 있으면 그것을 앞에 둔다. 미국 일정은 한국장에 영향을 줄 것만 짧게 (미국 미리 보기와 같은 글이 되지 않게)."
        sched = _schedule_lines(briefing, market)
        extra = "일정 표 (블로그 묶음 next_week, 한국 시각):\n" + ("\n".join(f"- {x['text']}" for x in sched) or "(없음)") + "\n\n"
    common = dict(numbers_rule="")
    fields, allow = fields_material(kind, market, day, slot, main_cols, briefing, log)   # 69절 ② ③ 칸 재료
    if not review:
        ctx.doc_check = schedule_cover(ctx, briefing)   # 70절: 이번 주 볼 것에 일정 빠짐없이
    prompt = WEEK_PROMPT.format(
        what=what, span=_span(briefing), question=question, reader=reader,
        len_more=" · tail 본문 · takeaway" if tail else (" · takeaway" if review else ""), schema=schema,
        length="1,100~1,400자" if review else "800~1,000자",
        n_drivers="drivers는 2개." if review else "drivers는 2개 (많아도 3개).",
        drivers_rule=drivers_rule, tail_mark=" · tail.body" if tail else "",
        rules=c.STORY_RULES.format(**common), numbers_rule=_numbers_rule(briefing, kind, market),
        cands="\n".join(x["text"] for x in ctx.driver_cands) or "(없음 → 재료에서 직접 고른다, cand는 0)",
        extra=extra, fields=fields, bundle=bundle, columns=cols, n=len(items),
        span_b="" if not items else ", 이 편 시간대에 받은 것", material=broadcast or "(없음)")
    log(f"입력 {len(prompt):,}자 (주간 묶음 {len(bundle):,} · 시황 글 {len(cols):,} · 방송 {len(broadcast):,})")   # 58절 Q48
    out, raw, keys, m = c.story_write(ctx, prompt, model, log, deadline, budget)
    doc = c.story_doc(ctx, out, keys, m, log)
    doc.update(kind=kind, publishAt=publish_at(day, slot), indexLine="", pointsTitle="", points=[],
               tail=tail_out(raw, ctx, log) if tail else None)
    if review:   # 69절 새 칸 (77절 ①): drivers[].chart · day_notes
        charts_out(doc, out, raw, briefing, market, log)
        doc["day_notes"] = day_notes_out(raw, ctx, briefing, log)
        doc["thoughts"] = thoughts_out(raw, ctx, briefing, allow, log)   # ②
        doc["records_notes"] = records_notes_out(raw, ctx, allow, log)
    if not review:
        doc.update(takeaway="", sectors=[])
        doc["watch"] = watch_out(raw, ctx, briefing, log)   # ③
        doc["views"] = views_out(raw, ctx, allow, log)
        doc["carry"] = carry_out(raw, ctx, allow, log)
        doc["records_notes"] = records_notes_out(raw, ctx, allow, log)
        if market == "US":
            doc["earnings_note"] = earnings_note_out(raw, ctx, briefing, log)
    return doc


def _pct_word(v):
    return f"{abs(v):.2f}% {'상승' if v >= 0 else '하락'}"


def _week_cands(b, market):
    """69절 돌아보기 drivers: 하루씩 보면 안 보이고 한 주를 합쳐야 보이는 것 → 변수 후보 (앞자리)."""
    w = b.get("week") or {}
    out = []
    idx = [x for x in w.get("indices") or [] if isinstance(x.get("chg_pct"), (int, float))]
    if len(idx) >= 2:
        out.append({"topic": "지수끼리 차이", "text": "[한 주] 지수끼리 차이 — "
                    + " · ".join(f"{x['name']} {_pct_word(x['chg_pct'])}" for x in idx)})
    mv = [x for x in w.get("movers") or [] if isinstance(x.get("chg_pct"), (int, float))]
    if mv:
        pick = mv[:2] + [x for x in mv[-2:] if x not in mv[:2]]
        out.append({"topic": "종목 한 주 등락", "text": "[한 주] 종목 한 주 등락 (week.movers) — "
                    + " · ".join(f"{x['name']} {_pct_word(x['chg_pct'])}" for x in pick)})
    fd = w.get("foreign_days") or []
    if market == "KR" and fd:
        out.append({"topic": "외국인 수급과 지수", "text": "[한 주] 외국인 코스피 순매수와 지수 (week.foreign_days, 억원) — "
                    + " · ".join(f"{x.get('weekday')} {x.get('kospi'):,}" for x in fd if isinstance(x.get("kospi"), (int, float)))})
    return out


def _chart_rule(b, market):
    """69절 drivers[].chart 칸 설명 (그 편에서 쓸 수 있는 kind 만)."""
    w = b.get("week") or {}
    kinds = ['{"kind": "cum", "tickers": [week.movers 의 ticker 2개 — 본문에 이름이 나온 종목], "after": N}']
    if market == "KR" and w.get("foreign_days"):
        kinds.append('{"kind": "foreign", "after": N} (외국인 코스피 순매수 하루 막대)')
    if market == "US" and len(w.get("indices") or []) >= 2:
        kinds.append('{"kind": "idx", "names": [week.indices 의 지수 이름 2개], "after": N} (두 지수 하루 등락 막대)')
    return ('"그 본문에 끼울 그래프 하나 또는 null. ' + " / ".join(kinds).replace('"', "'")
            + '. N = 본문 몇째 문장 뒤에 끼울지 (숫자, 0 = 본문 앞). 문단마다 다른 그래프로. 그래프가 필요 없으면 null"')


def _close_marks(t):
    """74절: 마침표가 강조 표시 안에 있으면 밖으로 ('…했습니다.**' → '…했습니다**.')."""
    return re.sub(r"다\.(\*\*|==)(?=\s|$)", r"다\1.", t or "")


def _anchor(raw_body, final_body, after):
    """AI 가 준 after(초안 문장 수) → 검사 · 고쳐 쓰기 뒤 본문에서의 자리 (70절 Q68). 뺀 문장만큼 당긴다."""
    import commentary as c
    from difflib import SequenceMatcher
    rs = [c.unmark(x) for x in chart_sentences(raw_body)]
    fs = [c.unmark(x) for x in chart_sentences(final_body)]
    a = max(0, min(after, len(rs)))
    for j in range(a - 1, -1, -1):
        best = max(range(len(fs)), key=lambda i: SequenceMatcher(None, rs[j], fs[i]).ratio(), default=None)
        if best is not None and SequenceMatcher(None, rs[j], fs[best]).ratio() >= 0.6:
            return best + 1
    return 0


def charts_out(doc, out, raw, b, market, log=print):
    """69절 drivers[].chart {kind, …, after}. 틀 · 대상이 어긋나면 그 칸만 비운다 (null)."""
    import commentary as c
    w = b.get("week") or {}
    movers = {str(x.get("ticker") or "").upper(): x for x in w.get("movers") or []}
    names = {str(x.get("name") or "") for x in w.get("indices") or []}
    by_cand = {}
    for d in (raw or {}).get("drivers") or []:
        if isinstance(d, dict):
            by_cand.setdefault((c._ints([d.get("cand")]) or [0])[0], d)
    used = set()
    for o, d in zip(out["drivers"], doc["drivers"]):
        d["body"] = _close_marks(d["body"])
        rd = by_cand.get(o["cand"]) or {}
        ch, why = rd.get("chart"), None
        d["chart"] = None
        if not isinstance(ch, dict):
            continue
        kind, body = ch.get("kind"), c.unmark(d["body"])
        try:
            after = int(ch.get("after"))
        except (TypeError, ValueError):
            after = None
        res = {"kind": kind}
        if after is None:
            why = "after 가 숫자가 아님"
        elif kind == "cum":
            ts = [str(t).strip().upper() for t in ch.get("tickers") or []][:2]
            if len(ts) != 2 or len(set(ts)) != 2 or any(t not in movers for t in ts):
                why = f"tickers 가 week.movers 2개가 아님 ({ts})"
            elif any(movers[t].get("name") and movers[t]["name"] not in body for t in ts):
                why = f"본문에 이름이 없는 종목 ({', '.join(movers[t]['name'] for t in ts if movers[t]['name'] not in body)})"
            res["tickers"] = ts
        elif kind == "foreign":
            if market != "KR" or not w.get("foreign_days"):
                why = "foreign 은 한국 편 · week.foreign_days 가 있을 때만"
        elif kind == "idx":
            ns = [str(x).strip() for x in ch.get("names") or []][:2]
            if market != "US" or len(ns) != 2 or len(set(ns)) != 2 or any(n not in names for n in ns):
                why = f"idx 는 미국 편 · week.indices 이름 2개 ({ns})"
            res["names"] = ns
        else:
            why = f"모르는 kind ({kind})"
        key = json.dumps({k: v for k, v in res.items()}, ensure_ascii=False, sort_keys=True)
        if not why and key in used:
            why = "앞 문단과 같은 그래프"
        if why:
            log(f"  chart 뺌 ({d['heading']}): {why}")
            continue
        used.add(key)
        res["after"] = _anchor(c.plain(c._clean(rd.get("body"))), d["body"], after)
        if res["after"] != after:
            log(f"  chart.after {after} → {res['after']} ({d['heading']}: 뺀 · 고친 문장만큼)")
        d["chart"] = res
    doc["overview"] = _close_marks(doc["overview"])


def day_notes_out(raw, ctx, b, log=print):
    """69절 day_notes {날짜: 한 문장}. 걸린 문장은 고쳐 쓰지 않고 그날 칸만 뺀다 (tail 과 같은 길)."""
    import commentary as c
    days = [str(x.get("date")) for x in (b.get("week") or {}).get("days") or []]
    notes = (raw or {}).get("day_notes")
    if not isinstance(notes, dict):
        log("  day_notes: 칸이 없음 → 빈 칸")
        return {}
    out, nums = {}, []
    for day in days:
        x = c.plain(c._clean(notes.get(day)))
        x = c.unmark((c.sentences(x) or [""])[0]).strip()
        if not x:
            log(f"  day_notes {day}: 없음")
            continue
        x = c.famous_walk(x)   # 직함을 떼고 검사, 붙이기는 검사 뒤 (tail 과 같게)
        p = c.sentence_problems(x, ctx, False, c.STORY_FORBIDDEN)
        f = ctx.field_check(x, ctx)
        if f:
            p.append(f)
        if not c.POLITE_END.search(x):
            p.append("'-습니다'체가 아님")
        p += c.speaker_problems(x, ctx)[0]
        p = [y for y in p if not y.startswith(c.SOFT)]
        if p:
            log(f"    day_notes {day} 뺌 ({' · '.join(p)}):", x)
            continue
        if len(x) > 80:
            log(f"  day_notes {day}: {len(x)}자 (50자 안팎보다 김, 그대로 둠)")
        out[day] = c.famous_titled(c.num_fix(c.unsign(x), nums))
    extra = [k for k in notes if k not in days]
    if extra:
        log(f"  day_notes: 장 날이 아닌 날짜 뺌 ({', '.join(map(str, extra))})")
    c.num_log(nums, log)
    return out


def tail_out(raw, ctx, log=print):
    """58절 Q51 tail {heading, body}. 걸린 문장은 고쳐 쓰지 않고 뺀다 (us_last와 대조). 2문장이 안 되면 None."""
    import commentary as c
    t = c.famous_walk((raw or {}).get("tail") or {})
    if not isinstance(t, dict):
        return None
    heading = c.undash(c.unmark(c.plain(c._clean(t.get("heading"))))) or "금요일 밤 뉴욕증시"
    body = c.plain(c._clean(t.get("body")))
    _, _, us = ctx.week_views
    keep = []
    for s in c.sentences(body):
        x = c.unmark(s)
        p = c.sentence_problems(x, ctx, False, c.STORY_FORBIDDEN)
        if us is not None:
            f = c.field_number_problem(x, us)
            if f:
                p.append(f)
        if not c.POLITE_END.search(x.strip()):
            p.append("'-습니다'체가 아님")
        p += c.speaker_problems(x, ctx)[0]
        p = [y for y in p if not y.startswith(c.SOFT)]
        if p:
            log(f"    tail 문장 뺌 ({' · '.join(p)}):", s)
            continue
        keep.append(s)
    if len(keep) < 2:
        log(f"  tail: 남은 문장 {len(keep)}개 → tail 없음")
        return None
    nums = []   # 숫자 표기 (12-05 블로그 요청). 문장 검사가 끝난 뒤에 바꾼다
    out = {"heading": c.famous_titled(c.num_fix(heading, nums)),   # 유명인 직함은 검사 뒤에 붙인다 (12-06)
           "body": c.famous_titled(c.num_fix(c.unsign(c.marks_clean(" ".join(keep), heading, log)), nums))}
    c.num_log(nums, log)
    return out


# ---------- 한 편 (주말 편) ----------

def _broadcasts(day, slot, now):
    import commentary as c
    f = BROADCAST_FROM.get((_d(day).weekday(), slot))
    if not f:
        return []
    base = _d(day).replace(tzinfo=config.KST)
    start = base + timedelta(days=f[0], hours=f[1], minutes=f[2])
    # 75절 Q71: 지난 편을 나중에 dry 로 다시 돌려도 재료가 같게, 방송 끝은 그 편 마감(일 06:55)까지
    end = min(now, base.replace(hour=SUN_DEADLINE[0], minute=SUN_DEADLINE[1])) if _d(day).weekday() == 6 else now
    return c.load_summaries(start, end)


def run_one(day, slot, status, dry=False, force=False, log=print, out=print, model=None, rnd=1, deadline=None):
    """주말 편 한 편. 이미 ready 주간 글이 있으면 쓰지 않는다 (dry · force 빼고). → 문서 또는 None"""
    import commentary as c
    kind, market = kind_of(day, slot)
    key, free = f"{day}-{slot}", dry or force
    wkey = (_d(day).weekday(), slot)
    log(f"주간 시황 {key} {kind} {rnd}차" + (f", 마감 {deadline:%m-%d %H:%M}" if deadline and not free else ""))
    old = None if dry else c.existing(key)
    if old and old.get("kind") == kind and old.get("status") == "ready" and not force:
        log("이미 있는 주간 글 (ready) → 끝 (다시 쓰려면 --force)")
        return None
    doc = {"date": day, "slot": slot, "format": "story", "kind": kind, "publishAt": publish_at(day, slot), "reason": "",
           "title": "", "summary": "", "overview": "", "indexLine": "", "market": "", "drivers": [], "sectors": [],
           "pointsTitle": "", "points": [], "takeaway": "", "oneLine": "", "banner": {}, "tickers": [], "sources": [],
           "tail": None, "briefing": None, "center": None, "model": ""}
    try:
        now = datetime.now(config.KST)
        if deadline and not free and now > deadline:
            raise c.Skip("마감 넘김")
        briefing = c.load_briefing(day, slot, log)
        if briefing is None and wkey == (5, "pm") and rnd == 1 and not free:   # 토 1차: 묶음이 늦으면 08:00까지
            until = now.replace(hour=BRIEFING_WAIT[0], minute=BRIEFING_WAIT[1], second=0, microsecond=0)
            while briefing is None and datetime.now(config.KST) + timedelta(seconds=c.BRIEFING_POLL_SEC) <= until:
                log(f"묶음 기다림 ({until:%H:%M}까지, {c.BRIEFING_POLL_SEC}초 뒤 다시)")
                time.sleep(c.BRIEFING_POLL_SEC)
                briefing = c.load_briefing(day, slot, log)
        items = _broadcasts(day, slot, datetime.now(config.KST))
        doc["briefing"] = key if briefing else None
        doc.update(compose(day, slot, items, briefing, model, log, deadline=None if free else deadline,
                           budget=BUDGETS.get((wkey, rnd))))
        if deadline and not free and datetime.now(config.KST) > deadline:
            raise c.Skip("마감 넘김")
        doc["status"], doc["round"] = status, rnd
    except c.Skip as e:
        log(f"건너뜀: {e.args[0]}")
        if old and old.get("status") == "ready" and not dry:
            log("이미 있는 ready 글을 그대로 둠")
            return None
        doc.update(status="skip", reason=e.args[0], round=rnd)
    if dry:
        md = markdown(doc) if doc["status"] != "skip" else None
        # out = 시험 결과(trials)에만 담기고 Actions 로그에는 찍히지 않는다 (private.Report.line)
        if md:
            out(f"\n===== 주간 시황 =====\n{md}\n===== 끝 =====\n")
        out(json.dumps(doc, ensure_ascii=False, indent=2, default=str))
        c.dry_files(key, doc, md, log)
        return doc
    c.save(key, doc, log)
    return doc


def scheduled(status, log=print, out=print, model=None):
    """예약 실행: 지금 시각으로 할 편을 정한다 (58절 Q46)."""
    import commentary as c
    if not ON:
        log("주간 시황이 꺼져 있음 (COMMENTARY_WEEKLY) → 끝")
        return
    now = datetime.now(config.KST)
    today = now.strftime("%Y-%m-%d")
    at = lambda d, hm: _d(d).replace(hour=hm[0], minute=hm[1], tzinfo=config.KST)
    if now.weekday() == 5 and now.hour < 12:   # 토 아침: 한국 돌아보기 (1차 07:45 · 2차 08:35)
        rnd = 1 if (now.hour, now.minute) < (8, 20) else 2
        doc = run_one(today, "pm", status, log=log, out=out, model=model, rnd=rnd, deadline=at(today, SAT_DEADLINE[rnd]))
        if doc and doc.get("status") == "ready":
            c._dispatch(today, "pm", log)
        return
    if now.weekday() == 5:   # 토 17:10: 일요일 두 편 1차. 발행 부르기는 일 06:00 실행이 한다
        sun = (now + timedelta(days=1)).strftime("%Y-%m-%d")
        for slot in ("am", "pm"):
            run_one(sun, slot, status, log=log, out=out, model=model, rnd=1, deadline=at(sun, SUN_DEADLINE))
        return
    if now.weekday() == 6 and now.hour < 7:   # 일 06:00: 빠진 편만 2차, 끝나면 두 편 다 발행 부르기
        for slot in ("am", "pm"):
            run_one(today, slot, status, log=log, out=out, model=model, rnd=2, deadline=at(today, SUN_DEADLINE))
        for slot in ("am", "pm"):
            d = c.existing(f"{today}-{slot}") or {}
            if d.get("status") == "ready" and d.get("kind"):
                c._dispatch(today, slot, log)
        return
    log(f"주간 편 실행 시각이 아님 ({now:%a %H:%M}) → 끝")


def markdown(doc):
    """시험 결과로 보는 주간 글."""
    import commentary as c
    dt = _d(doc["date"])
    what = "돌아보기" if doc.get("kind") == "week-review" else "미리 보기"
    head = f"{dt.month}.{dt.day:02d} {'미국' if doc['slot'] == 'am' else '한국'} 주간 시황 ({what})"
    b = doc.get("banner") or {}
    out = [f"# {head} : {doc['title']}", "", f"_검색 설명: {doc['summary']}_", "",
           "배너 제목 후보: " + (" | ".join(" / ".join(x) for x in b.get("titles") or []) or "(없음)"),
           "배너 요약: " + (" · ".join(b.get("keys") or []) or "(없음)"), "",
           f"_kind {doc.get('kind')} · publishAt {doc.get('publishAt')} · 강조: **굵게** = 결과 · ==보라== = 원인 · 해석_", "",
           "## 한눈에 보기", "", doc["overview"], "",
           "## " + ("한 주를 움직인 변수" if what == "돌아보기" else "다음 주 볼 것" if dt.weekday() == 6 else "이번 주 볼 것"), ""]
    for n, d in enumerate(doc["drivers"], 1):
        out += [f"**{n}. {d['heading']}**", "", d["body"], ""]
        ch = d.get("chart")
        if ch:
            what = {"cum": f"누적 등락 선 {' · '.join(ch.get('tickers') or [])}", "foreign": "외국인 순매수 막대",
                    "idx": f"지수 하루 등락 막대 {' · '.join(ch.get('names') or [])}"}.get(ch["kind"], ch["kind"])
            out += [f"_[그래프: {what} — {ch['after']}째 문장 뒤]_", ""]
    if doc.get("day_notes"):
        out += ["## 요일별 한 줄 (day_notes)", ""] + [f"- {k} {WEEKDAY[_d(k).weekday()]}: {v}" for k, v in doc["day_notes"].items()] + [""]
    if doc.get("takeaway") or doc.get("sectors"):
        out += ["## 업종과 주요 종목", "", f"> {doc.get('takeaway') or '(takeaway 없음)'}", ""]
        if doc["sectors"]:
            out += ["| 업종 | 주간 등락 (chg_pct) | 다음 주에 볼 것 |", "|---|---|---|"]
            out += [f"| {x['name']} | {x['chg_pct']:+.2f} | {x['check']} |" for x in doc["sectors"]]
            out.append("")
    for x in doc.get("thoughts") or []:   # 69절 ② ③
        out += [f"- **[{x['verdict']}] {x['when']}** {x['said']}", f"  - {x['line']} — {x['result']}"]
    if doc.get("thoughts"):
        out[-2 * len(doc["thoughts"]):-2 * len(doc["thoughts"])] = ["## 이번 주 전문가 의견, 맞았을까 (thoughts)", ""]
        out.append("")
    if doc.get("watch"):
        out += ["## 이번 주 일정과 닿는 업종 (watch)", ""] + [f"- {x['sector']} · {x['event']}: {x['why']}" for x in doc["watch"]] + [""]
    if doc.get("views"):
        out += ["## 전문가들이 본 이번 주 (views)", ""] + [f"- {x['when']} {x['said']} → 확인: {x['check']}" for x in doc["views"]] + [""]
    if doc.get("carry"):
        out += ["## 지난주에서 넘어온 질문 (carry)", ""] + [f"- {k}: {v}" for k, v in doc["carry"].items()] + [""]
    if doc.get("records_notes"):
        out += ["## Newfact 기록 (records_notes)", ""] + [f"- {k}: {v}" for k, v in doc["records_notes"].items()] + [""]
    if doc.get("earnings_note"):
        out += ["## 실적 발표 예정 (earnings_note)", "", doc["earnings_note"], ""]
    t = doc.get("tail") or {}
    if t:
        out += [f"## {t['heading']}", "", t["body"], ""]
    size =(len(c.unmark(doc["overview"])) + sum(len(c.unmark(d["body"])) for d in doc["drivers"])
            + len(doc.get("takeaway") or ""))
    out += [f"글 길이: {size}자" + (f" (+ tail {len(c.unmark(t['body']))}자)" if t else ""),
            f"종목: {' · '.join(doc['tickers'])}", f"모델: {doc['model']} · 요청 수: {doc.get('calls')}"]
    return "\n".join(out)


def main():
    import commentary as c
    ap = argparse.ArgumentParser(description="알파스코프 주간 시황 (57 · 58절)")
    ap.add_argument("--date", help="편 날짜 YYYY-MM-DD (토 · 일 · 월). 비우면 예약 실행 (지금 시각으로 정함)")
    ap.add_argument("--slot", choices=["am", "pm"], help="am = 미국 · pm = 한국")
    ap.add_argument("--dry", action="store_true", help="columns에 저장하지 않고 시험 결과로만")
    ap.add_argument("--force", action="store_true", help="이미 있음 · 마감 무시하고 다시 씀 (켠 뒤 손 실행용)")
    ap.add_argument("--round", type=int, choices=[1, 2], default=1)
    ap.add_argument("--model", help=f"쓸 모델 (기본 {c.STORY_MODEL})")
    a = ap.parse_args()
    status = os.environ.get("COMMENTARY_STATUS") or "draft-test"
    if status not in ("draft-test", "ready"):
        sys.exit(f"COMMENTARY_STATUS 값이 이상함: {status}")
    if not a.date:
        rep = private.Report("commentary", f"주간 시황 예약 {datetime.now(config.KST):%Y-%m-%d %H:%M}")
        try:
            scheduled(status, log=rep.log, out=rep.line, model=a.model)
        finally:
            rep.save()
        return
    if not a.slot or not kind_of(a.date, a.slot):
        sys.exit("주간 편은 토 pm · 일 am · 일 pm · 월 am 이다 (--date · --slot)")
    if os.environ.get("BRIEFING_DIR") and not a.dry:
        sys.exit("표본 묶음(BRIEFING_DIR)은 dry 시험에서만 쓴다")
    if not (a.dry or a.force or ON):
        sys.exit("주간 시황이 꺼져 있음 (COMMENTARY_WEEKLY). 시험은 --dry로")
    rep = private.Report("commentary", f"주간 시황 {a.date}-{a.slot} {'시험 (dry)' if a.dry else '쓰는 과정'}")
    try:
        if owned(a.date, a.slot):
            run_one(a.date, a.slot, status, dry=a.dry, force=a.force, log=rep.log, out=rep.line, model=a.model, rnd=a.round)
        else:   # 월요일 아침: 평일 아침 편 실행 그대로, 글만 주간 미리 보기 틀로
            c.run(a.date, a.slot, status, force=a.force, dry=a.dry, log=rep.log, out=rep.line, model=a.model,
                  rnd=a.round, week=True)
    finally:
        rep.save()


if __name__ == "__main__":
    main()
