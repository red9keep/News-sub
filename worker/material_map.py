"""재료 지도 줄 번호 (블로그 요청 2026-12-13, News-doc `요청-재료-지도-줄-번호.md` S1 ~ S4).

방송 이슈(summaries.issues[]) 한 줄마다 칸 네 개를 더한다. 지금 분류(category · 방향)는 그대로 둔다.
    map_line : 줄 번호 하나(예: 'A8-3b' · 'C②') 또는 'C①' · '재료 아님' · '여럿' · '모름'. 'AI 실패'면 빈 값
    map_who  : 회사 · 정부 · 중앙은행 · 증권사 · 시장 · 없음
    map_cand : '여럿'일 때만 후보 줄 2 ~ 3개, 아니면 []
    map_by   : '파이썬' · 모델 이름 · 'AI 실패'

판정 글 = 이슈의 세부 주제 `topic` (블로그 상태 저장소의 subtopic), 프롬프트의 `[방송]` 꼴.
순서 세 단계는 기사 수집기(News-text)와 같다 — 줄 번호 · 규칙 · 프롬프트를 바꾸지 말 것 (두 수집기가 같아야 한다).
  1. 파이썬: PY_RULES 가운데 한 줄만 걸리면 그 줄 (그 글의 종목 이름 · 티커를 지운 뒤, 어절 첫머리에서만)
  2. AI: 40건씩, 프롬프트 그대로 · temperature 0 · JSON. 같은 글은 한 번만 보내고 결과를 나눠 씀
  3. 파이썬 검수: 걸린 글만 '(앞 답 고칠 것: <까닭>)'을 붙여 한 번 더. 그래도 걸리면 map_line 비우고 map_by = 'AI 실패'
AI 호출 자체가 실패(한도 429 · 혼잡)하면 'AI 실패'로 적지 않고 그대로 두어 다음 실행에서 다시 판정한다.

종목 의견(picks)은 AI 없이(S2): 방송 의견 = N9, 증권사 의견 소개(source = report) = C②, 그 가운데 목표가가 있으면 C③.
"""
import re

import config
import llm

BATCH = 40
WHO = ("회사", "정부", "중앙은행", "증권사", "시장", "없음")
SPECIAL = ("C①", "재료 아님", "여럿", "모름")
PY = "파이썬"
AI_FAIL = "AI 실패"

# ---------- 프롬프트 (요청 문서 그대로, 끝의 [글] 다음에 글을 붙인다) ----------
PROMPT = '너는 주식 재료 분류기다. 아래 [글]마다 [줄 목록]에서 줄 번호 하나를 고른다.\n\n[판정 순서]\n1. 글이 말하는 중심 사건 하나를 찾는다 = 제목이 알리는 \'새로 일어난 일\'. 배경 설명 · 앞날 예상 · "주가 급등" 같은 반응 문구는 중심이 아니다.\n2. 그 일을 한 주체(s)를 고른다: 회사 / 정부(정부 · 국회 · 지자체 · 규제 기관 · 외국 정부 · 국제기구) / 중앙은행 / 증권사(증권사 · 투자은행 · 신용평가사 · 분석가) / 시장(지수 · 투자자 전체) / 없음.\n3. 주체와 일에 맞는 줄(l)을 고른다. 회사가 한 일 = A 줄, 회사 밖의 일 = B 줄, 시장과 투자자의 반응 = C 줄.\n4. 사건 없이 주가 움직임만 = "C①". 투자 권유 · 추천 목록("~3선" · "살까" · "더 나은 투자처") · 종목 비교 · 시장 규모 전망 보고서 · 인물 신변 · 스포츠 · 연예 · 행사 · 캠페인 · 사회 공헌 = "재료 아님".\n5. 서로 다른 두 사건이 같은 무게로 나오면 l = "여럿", c = 후보 줄 2 ~ 3개.\n6. 목록 어디에도 맞지 않거나 글만으로 알 수 없으면 l = "모름". 짐작해서 붙이지 않는다.\n\n[헷갈리는 경우 — 꼭 지킨다]\n- [방송] 글은 사건이 아니라 방송에서 다룬 주제다(예: "부동산 시장과 신용 여건 압박" = B11). 주제가 가리키는 재료 줄을 고른다. 방송 주제에는 "재료 아님"을 쓰지 않는다 — 투자 권유 · 생활 이야기 · 사회 문제처럼 주식과 상관없는 것만 예외.\n- 주가 움직임과 그 까닭이 된 사건이 같이 적혀 있으면 그 사건의 줄을 고른다("매각에 12% 급등" = A8-3b). C① 은 까닭이 된 사건이 하나도 없을 때만.\n- 원자재 · 가상자산 시세(유가 · 금 · 구리 · 비트코인) = B3-1, 시장 금리 · 환율 = B2-4, 해외 증시 흐름 = N6. 이런 시세가 중심인 글은 C① 이 아니다 — C① 은 종목 · 지수의 주가 움직임만 적은 글.\n- 나라 전체 통계(물가 · 고용 · 성장률 · 소매판매 · 나라 전체 수출입) = B2-1. 한 업계의 통계(반도체 수출 · 자동차 생산 · 업계 출하) = B3-2b.\n- [한국 기사]의 "사건:" 이 제목과 다른 일이면 제목을 따른다.\n- 증권사 · 투자은행이 종목을 유망주로 선정 · 추천 · 최선호주로 꼽음 = C② (A18 수상이 아니다). 목표주가 = C③.\n- 소송 · 손해배상 청구를 당함 = A15-2. 판결 · 선고 = A15-1. 과징금 · 제재 = A15-3. 개인정보 유출 자체 = A14.\n- 공장 · 데이터센터의 건설 중단 · 가동 중단 = A14. A5 는 회사가 돈을 넣어 짓거나 늘리기로 한 결정만.\n- 은행 · 카드사 · 보험사가 대출금리 · 수수료 · 요금을 바꿈 = A2-2. 중앙은행의 기준금리 결정 = B2-2. 시장 금리 · 환율 움직임 = B2-4.\n- 정부 · 지자체 · 공공기관의 사업 · 지원 정책 = B4. 정부 지원을 특정 회사가 받음 = A17.\n- 나라끼리의 협력 · 정상회담 = B7-2. A4 는 회사끼리만.\n- 증자 대금 납입 · 전환사채 발행 = A9-1. 회사가 남의 회사 지분을 삼 = A20(경영권을 사면 A8-2).\n- 말이 중심인 글: 회사 대표 · CEO = A22, 장관 · 정치인 = B8-3, 미국 대통령 = B8-2, 중앙은행 인사 = B8-1, 유명 투자자 = C⑪-2.\n- 업계 전체 수요 · 제품 값 · 업황 = B3-3. 한 사건으로 여러 회사가 함께 피해 · 수혜 = B6. \'관련주 · 테마주\'로 묶은 기사 = C⑧.\n- 외국의 국내 정치(다른 나라 선거 · 정권 교체)는 N5 가 아니다 — B7-2 또는 재료 아님.\n- 회사가 연루된 의혹 · 스캔들 = A12, 수사 · 기소 · 조사로 이어진 것 = A15-2.\n- 회사가 배당 · 자사주를 발표함 = A9-3. 배당주 소개 · 배당 수익률 비교 글 = 재료 아님.\n- 기사 끝의 증권사 · 언론사 이름은 주체가 아니다(예: "...수혜 전망-밸류파인더").\n\n[줄 목록] (줄 번호 + 뜻)\nA1-1 정기 실적 발표 · 실적 예상 대비 · 실적과 함께 낸 전망\nA1-2 실적 철이 아닌 때 회사가 전망을 바꾸거나 미리 알림\nA1-3 회사의 중장기 목표(몇 년 뒤 매출 · 이익 · ROE 목표, 비전 20XX)\nA1-4 실적 수준 — 매출 · 이익이 늘고 있나(분기 재무 흐름)\nA2-1 정기 판매 발표(월 판매량 · 분기 인도량)\nA2-2 회사가 정한 값(제품 가격 · 요금 · 대출금리 · 수수료) 인상 · 인하\nA2-3 점유율 · 흥행 · 판매 순위(남이 낸 통계)\nA3 수주 · 공급 계약 체결 · 해지\nA4 회사끼리 제휴 · 협력 · MOU · 공동 개발\nA5 회사의 투자 · 증설 · 공장 · 데이터센터 짓기 결정\nA6 신제품 · 새 서비스 · 신기술 공개 · 출시 · 양산\nA7-1 의약품 · 의료기기의 임상 결과 · 허가 결정(FDA · 식약처 · EMA)\nA7-2 학회 · 논문 발표\nA7-3 의약품 · 의료기기가 아닌 인허가(통신 인증 · 원전 재가동 · 금융업 인가 · 사업 면허)\nA8-1 인수 · 합병 — 인수당하는 쪽\nA8-2 인수 · 합병 — 인수하는 쪽\nA8-3a 회사분할 · 분사\nA8-3b 자산 · 사업부 · 지분 매각\nA8-3c 사업 접기 · 철수\nA9-1 주식 발행(유상증자 · 전환사채 · 신주인수권부사채)\nA9-2 빚 조달(회사채 · 차입)\nA9-3 주주환원(자사주 · 배당) · 주식 수 바꾸기(분할 · 병합 · 무상증자 · 감자)\nA10 대주주 · 임원 지분 사고팔기 · 경영권 분쟁 · 공개매수\nA11-1 대표 · 회장 · CEO 교체 · 선임 · 사임 · 별세\nA11-2 그 밖 임원 인사 · 조직 개편 · 사명 변경 · 본사 이전\nA12 지배구조 · 경영진 논란 · 내부 갈등\nA13 노사 · 파업 · 감원 · 희망퇴직 · 채용\nA14 사고 · 해킹 · 개인정보 유출 · 화재 · 생산 · 가동 · 건설 중단 · 리콜 · 재가동\nA15-1 예정된 판결 · 선고 · 결정\nA15-2 회사가 당한 수사 · 압수수색 · 기소 · 제소 · 손해배상 소송\nA15-3 한 회사를 겨냥한 규제 · 과징금 · 제재\nA16-1 회계 문제(재무제표 고침 · 감사인 변경 · 감사의견)\nA16-2 상장 유지 위험(관리종목 · 거래정지 · 상장폐지 · 회생 · 파산)\nA16-3 신규 상장 · 자회사 상장 · 공모 · 상장 철회\nA16-4 풍문 해명 · 조회공시 답\nA17 정부가 특정 회사를 지원(국책 과제 선정 · 보조금 · 정책 자금)\nA18 회사의 수상 · 인증 획득 · 평가 등급 · 순위\nA19 회사의 신사업 · 새 시장 진출\nA20 다른 회사 지분 투자 · 출자 · 합작\nA21 재무 상태 · 유동성 위기 · 손상 · 자본잠식\nA22 회사 대표 · CEO · 경영진의 발언 · 경영 방침\nA23-1 지수 편입 · 편출(코스피200 · MSCI · S&P 500 등)\nA23-2 보호예수 · 의무보유 해제\nA24 회사가 협력사 · 가맹점 · 대리점을 지원\nB1 시장 전체 흐름(지수 마감 · 개장 시황)\nB2-1 경제 지표 발표(물가 · 고용 · 성장률 · 수출입 · 소비)\nB2-2 중앙은행의 기준금리 결정\nB2-3 중앙은행 긴급 회의 · 비정기 조치\nB2-4 시장 금리 · 국채 금리 · 환율 움직임\nB2-5 기관의 경제 전망(IMF · OECD · 정부 · 연구소 성장률 전망)\nB3-1 원자재 · 가상자산 시세(유가 · 금 · 구리 · 비트코인)\nB3-2a 업계 경기 조사(BSI)\nB3-2b 업계 통계 발표(생산 · 수출 · 출하 통계)\nB3-2c 업계 수익성(업종 전체 이익률)\nB3-3 뉴스 속 업황(업계 수요 · 제품 값 · 공급 부족 · 사이클)\nB4 업계 전체에 걸리는 정책 · 규제 · 법안 · 관세 · 수출 통제\nB5-1 경쟁사에 생긴 일이 이 회사에 미침\nB5-2 거래처(고객 · 공급사)에 생긴 일이 이 회사에 미침\nB5-3 해외 같은 업종 회사의 일\nB6 업계 공통 사건으로 여러 회사가 함께 수혜 · 피해(직격탄)\nB7-1 전쟁 · 충돌 · 공습 · 휴전\nB7-2 나라 사이 협정 · 정상회담 · 외교 · 통상 합의\nB8-1 중앙은행 인사(총재 · 의장 · 위원)의 발언\nB8-2 미국 대통령의 발언 · 글 · 조치\nB8-3 그 밖 정부 · 정치 인물(장관 · 총리 · 의원)의 발언\nB9 증시 제도 · 증시 부양책 · 주식 세금\nB10 나라 살림(예산 · 국채 발행 · 셧다운 · 국가 신용등급)\nB11 부동산 시장 · 집값 · 부동산 정책\nC② 증권사 · 투자은행의 투자의견 · 종목 추천 · 유망주 선정\nC③ 증권사 목표주가 변경\nC④ 증권사 실적 추정치 변경 · 컨센서스\nC⑤ 신용평가사의 회사 신용등급 변경\nC⑥ 외국인 · 기관 · 개인 투자자의 사고팔기\nC⑦ 지수 전망 · 투자 전략(증권사 · 기관이 시장 전체를 보는 말)\nC⑧ 테마 · 관련주 · 수혜주 묶음 기사 · 업종 사이 돈 이동\nC⑨ 신용잔고 · 예탁금 · 공매도 잔고\nC⑨-1 파생 시장(선물 · 옵션 사고팔기 · 풋콜)\nC⑩-1 ETF · 펀드 새 상품 · 상품 소식 · 연기금 운용 성과\nC⑩-2 ETF 로 들어오고 나간 돈\nC⑪-1 유명 투자자 · 큰손의 보유 공개 · 사고판 내역(13F 등)\nC⑪-2 유명 투자자의 발언\nC⑫ 회사채 · 가산금리 · 부도보험료 · 주가 수준 진단(비싸다 · 싸다)\nN1 수급 달력(옵션 · 선물 만기 · 지수 정기 변경 · 배당 기준일 · 연말 매도)\nN2 강제 매매(반대매매 · 마진콜 · 강제 청산 · 캐리 트레이드 청산 · ELS 손실 구간)\nN3 공매도 투자사 · 언론 탐사팀 · 조사 회사가 직접 낸 보고서(공매도 보고서 · 탐사 보도 · 공급망 점검). 정부 조사 · 의혹 보도는 아님\nN4 시장 전체 돌발 사건(전염병 · 자연재해 · 한파 · 금융기관 파산)\nN5 한국 · 미국 국내 정치 사건(탄핵 · 계엄 · 선거 · 특검)\nN6 해외 시장에서 넘어온 흐름(간밤 뉴욕증시 · 해외 증시 급변)\nN7 개인 투자자 쏠림 · 빚투 · 밈 주식 · 숏 스퀴즈\nN8 매물 부담(블록딜 · 대량 매각 · 오버행)\n이익 실현 오른 뒤 계기 없이 차익 매물\nC① 사건 없이 주가 움직임만 적은 글\n\n[출력] JSON 하나만, 다른 글 없이:\n{"r":[{"i":"글 번호","s":"주체","l":"줄 번호","c":[]}]}\n- 모든 글 번호를 한 번씩, 받은 차례대로. c 는 l 이 "여럿"일 때만 채운다.\n- l 은 [줄 목록]의 줄 번호 그대로(예: "A8-3b", "C②") 또는 "C①" · "재료 아님" · "여럿" · "모름".\n- s 는 회사 · 정부 · 중앙은행 · 증권사 · 시장 · 없음 중 하나.\n\n[글]\n'

# 줄 목록: 프롬프트의 [줄 목록] 에서 읽는다 (줄 번호 = 첫 낱말, '이익 실현'만 두 낱말)
LINES = []
for _ln in PROMPT.split("[줄 목록] (줄 번호 + 뜻)\n", 1)[1].split("\n\n", 1)[0].splitlines():
    LINES.append("이익 실현" if _ln.startswith("이익 실현") else _ln.split(" ", 1)[0])
LINE_SET = set(LINES)

# ---------- 파이썬이 정하는 말 (요청 문서 표 그대로. 문서 표에 빠진 바깥 괄호 '(?:' · ')' 만 씌움) ----------
# S5 (12-13 밤): A14(개인정보 유출 · 해킹)는 뺌 — 정부 규제 · 과징금 · 보안 정책 글을 회사 사고로 정해서. A14 는 AI 가 판정
PY_RULES = [(line, re.compile("(?:" + rx + ")")) for line, rx in [
    ('C③', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:목표(주)?가\\S{0,2} (상향|하향|유지|제시|올려|내려)'),
    ('C②', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:투자의견\\S{0,2} (상향|하향)|커버리지 개시'),
    ('A9-1', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:유상증자|전환사채|신주인수권부사채'),
    ('A9-3', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:자사주\\S{0,2} (매입|소각|취득)|무상증자|현금배당'),
    ('A7-1', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:FDA (승인|허가)|품목허가|임상 ?[123]상'),
    ('B2-1', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:소비자물가|CPI|비농업|실업률'),
    ('A3', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:단일판매|공급계약 체결|규모 수주'),
    ('재료 아님', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:FA 계약|입단|보상선수|프로야구|K리그'),
    ('재료 아님', '(?<=^)|(?<=[\\s·,\\\'"‘’“”…()\\[\\]/\\-<>「」『』:;!?…0-9]))(?:\\S*\\s?시장(\\s규모)?\\S{0,2} .{0,25}\\d{4}년(까지)?.{0,40}(달러|원)\\s?(규모|전망|성장|도달|기록)'),
]]

PY_WHO = {"C③": "증권사", "C②": "증권사", "B2-1": "정부", "재료 아님": "없음"}   # 나머지(A…)는 회사

# ---------- 검수: 사람 이름 ----------
PERSON = {
    "B8-1": (r"연준|Fed|FOMC|파월|워시|한은|한국은행|금통위|총재|중앙은행|ECB|BOJ|일본은행|인민은행|영란은행",
             "글에 중앙은행 인물이 없으니 B8-1 이 아니다"),
    "B8-2": (r"트럼프|대통령|백악관", "글에 미국 대통령이 없으니 B8-2 가 아니다"),
    "B2-2": (r"연준|Fed|FOMC|한은|한국은행|금통위|중앙은행|ECB|BOJ|일본은행|기준금리|인민은행|영란은행",
             "글에 중앙은행이 없으니 B2-2 가 아니다"),
}
COMPANY_OK_OTHER = ("A15-2", "A15-3", "A17")   # 회사 줄이지만 주체가 정부 · 중앙은행 · 시장이어도 됨


def models():
    """판정 모델: MATERIAL_MAP_MODELS (쉼표), 기본 블로그 시험 모델 gemini-3.1-flash-lite → 요약 모델."""
    return config.MATERIAL_MAP_MODELS


def strip_names(text, names):
    """그 글의 종목 이름 · 티커를 지운다 (회사 이름 속 낱말이 파이썬 규칙에 걸리지 않게)."""
    for n in sorted({n for n in names if n and len(n) >= 2}, key=len, reverse=True):
        text = text.replace(n, " ")
    return text


def python_line(text, names=()):
    """파이썬 규칙 가운데 한 줄만 걸리면 그 줄, 아니면 None (둘 이상 걸리면 AI 로)."""
    t = strip_names(text, names)
    hit = {line for line, rx in PY_RULES if rx.search(t)}
    return hit.pop() if len(hit) == 1 else None


def fields(line, who, cand=(), by=PY):
    return {"map_line": line, "map_who": who, "map_cand": list(cand), "map_by": by}


def failed():
    return fields("", "", (), AI_FAIL)


def pick_fields(p):
    """종목 의견 한 건 → 칸 네 개 (AI 없음, S2)."""
    if p.get("source") == "report":
        return fields("C③" if p.get("targetPrice") else "C②", "증권사")
    return fields("N9", "없음")


def check(text, r):
    """AI 답 한 건 r = {"s","l","c"} 검수 → 까닭(한국어) 또는 None."""
    line, who, cand = r.get("l"), r.get("s"), r.get("c") or []
    if not isinstance(line, str) or (line not in LINE_SET and line not in SPECIAL):
        return f"줄 목록에 없는 줄 '{line}' 을 골랐다"
    if who not in WHO:
        return f"주체 '{who}' 는 회사 · 정부 · 중앙은행 · 증권사 · 시장 · 없음 가운데 하나가 아니다"
    if line == "여럿":
        if not isinstance(cand, list) or len(cand) < 2 or any(c not in LINE_SET for c in cand):
            return "'여럿' 이면 줄 목록에 있는 후보 줄 2 ~ 3개를 c 에 적어야 한다"
    if line.startswith("A") and who in ("정부", "중앙은행", "시장") and line not in COMPANY_OK_OTHER:
        return f"{line} 은 회사가 한 일의 줄인데 주체가 {who} 다"
    if line == "B2-2" and who != "중앙은행":
        return "B2-2 는 중앙은행의 기준금리 결정인데 주체가 중앙은행이 아니다"
    if line in ("C②", "C③", "C④", "C⑤") and who not in ("증권사", "회사"):
        return f"{line} 은 증권사의 일인데 주체가 {who} 다"
    if line in PERSON and not re.search(PERSON[line][0], text):
        return PERSON[line][1]
    return None


def _ask(texts, model_log, log, notes=None):
    """texts[i] → 답 dict 또는 까닭(str). 호출 실패는 llm.LLMError 로 올린다.
    notes: 다시 물을 때 글 뒤에 붙일 까닭. 검수는 까닭을 뺀 원래 글로 한다 (까닭 속 '중앙은행'이 사람 이름 검사를 통과시키지 않게)."""
    shown = [f"{t} (앞 답 고칠 것: {w})" for t, w in zip(texts, notes)] if notes else texts
    body = "\n".join(f"{n}. [방송] {t}" for n, t in enumerate(shown, 1))
    raw = llm.generate_json(PROMPT + body, log=log, what="재료 지도", models=models(), wait_429=False)  # 한도면 기다리지 않고 다음 실행
    model_log.append(llm.last_model().split(":", 1)[-1])
    rows = raw.get("r") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return ["답이 {\"r\":[...]} 꼴이 아니다"] * len(texts)
    got, dup = {}, set()
    for x in rows:
        if not isinstance(x, dict):
            continue
        try:
            i = int(str(x.get("i")).strip().rstrip("."))
        except ValueError:
            continue
        if not 1 <= i <= len(texts):
            continue   # 없는 글 번호 — 그 글은 '빠짐'으로 걸린다
        if i in got:
            dup.add(i)
        got[i] = x
    out = []
    for n, t in enumerate(texts, 1):
        if n in dup:
            out.append("같은 글 번호에 답을 두 번 했다")
        elif n not in got:
            out.append("이 글 번호에 답이 없다")
        else:
            why = check(t, got[n])
            out.append(why or got[n])
    return out


def judge(units, log=print):
    """units: {글: [이름들]} → {글: 칸 네 개}. AI 호출이 실패하면 그 묶음부터는 결과에 넣지 않는다(다음 실행에서 다시).
    돌려주는 것: (결과, 건수 {'파이썬','AI','AI 실패'}, 쓴 모델 목록)"""
    out, n = {}, {"파이썬": 0, "AI": 0, "AI 실패": 0}
    ai = []
    for text, names in units.items():
        line = python_line(text, names)
        if line:
            out[text] = fields(line, PY_WHO.get(line, "회사"))
            n["파이썬"] += 1
        else:
            ai.append(text)
    used = []
    for k in range(0, len(ai), BATCH):
        part = ai[k:k + BATCH]
        try:
            first = _ask(part, used, log)
            redo = [(t, a) for t, a in zip(part, first) if isinstance(a, str)]
            again = _ask([t for t, _ in redo], used, log, notes=[w for _, w in redo]) if redo else []
        except llm.LLMError as e:
            log(f"재료 지도: AI 호출 실패 ({e}) — 남은 {len(ai) - k}건은 다음 실행에서 다시")
            break
        model = used[-1]
        fixed = dict(zip((t for t, _ in redo), again))
        for t, a in zip(part, first):
            a = fixed.get(t, a)
            if isinstance(a, str):
                out[t] = failed()
                n["AI 실패"] += 1
            else:
                out[t] = fields(a["l"], a["s"], a.get("c") if a["l"] == "여럿" else (), model)
                n["AI"] += 1
    return out, n, sorted(set(used))


def apply(summaries, log=print):
    """[(영상ID, 요약 dict)] → {영상ID: 칸을 붙인 issues} (판정이 끝난 영상만) · 건수 · 쓴 모델.
    같은 글(topic)은 영상이 달라도 한 번만 판정한다."""
    units = {}
    for _, d in summaries:
        names = [p.get("name") for p in d.get("picks") or []] + [p.get("ticker") for p in d.get("picks") or []]
        for it in d.get("issues") or []:
            t = " ".join(str(it.get("topic") or "").split())
            if t:
                units.setdefault(t, set()).update(names + list(it.get("tickers") or []))
    res, n, used = judge(units, log=log)
    done = {}
    for vid, d in summaries:
        issues, ok = [], True
        for it in d.get("issues") or []:
            t = " ".join(str(it.get("topic") or "").split())
            if not t:
                issues.append({**it, **fields("모름", "없음")})   # 주제가 빈 이슈: 판정할 글이 없음
            elif t in res:
                issues.append({**it, **res[t]})
            else:
                ok = False
                break
        if ok:
            done[vid] = issues
    return done, n, used


# ---------- S9 ~ S13 지난 요약 소급 (블로그 요청 12-16) ----------
# mapStatus 칸이 없는 지난 요약(켠 날 12-13 22:22 전)에 지금과 같은 판정으로 칸 네 개를 붙인다. 가장 앞 날부터 하루씩.
# 수집 실행마다 정기 판정(map_materials) 뒤에 BACK_UNITS 주제까지 (40건 묶음 두 번 = 요청 2 ~ 4번).
# 모델은 정기 판정 첫 모델(gemini-3.1-flash-lite)만 — 요약 모델(3.5 lite) 한도를 쓰지 않는다. 429면 그 실행은 멈추고 다음 실행에서.
# 이미 mapStatus 가 있는 요약(done · pending)은 건드리지 않는다 (S10). 붙인 이슈에는 map_back = 붙인 한국 날짜 (S11).
# 어디까지 했는지 · 건수(S13)는 Firestore meta/mapBack 에 남긴다
BACK_UNITS = 80
BACK_END = "2026-12-14"   # 이 날(KST) 전에 저장된 요약까지 (정기 판정은 12-13 23:00 회차부터)


def back_candidates(rows):
    """소급할 요약: mapStatus 가 없고 이슈가 있는 것."""
    return [(vid, d) for vid, d in rows if not d.get("mapStatus") and d.get("issues")]


def backfill(log=print, units=BACK_UNITS):
    """한 번(수집 실행 하나) 소급. 반환: 이번에 붙인 요약 수 (끝났거나 꺼져 있으면 0)."""
    from datetime import datetime, timedelta

    import store
    db = store.init()
    ref = db.collection("meta").document("mapBack")
    st = (ref.get().to_dict() or {})
    if st.get("finishedAt"):
        return 0
    if not st.get("day"):
        first = next(iter(db.collection("summaries").order_by("createdAt").limit(1).stream()), None)
        made = (first.to_dict() or {}).get("createdAt") if first else None
        st["day"] = made.astimezone(config.KST).strftime("%Y-%m-%d") if made else BACK_END
        st["firstDay"] = st["day"]
    today = datetime.now(config.KST).strftime("%Y-%m-%d")
    picked, topics, day = [], set(), st["day"]
    while day < BACK_END and len(topics) < units:
        rows = store.summaries_of_day(day)
        for vid, d in sorted(back_candidates(rows), key=lambda r: str(r[1].get("createdAt") or "")):
            new = {" ".join(str(it.get("topic") or "").split()) for it in d["issues"]} - {""}
            if picked and len(topics | new) > units:
                break
            picked.append((vid, d))
            topics |= new
        else:
            day = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            continue
        break
    if not picked:
        st.update(day=day, finishedAt=store.now_utc())
        ref.set(st, merge=True)
        log(f"재료 지도 소급: 끝 ({st.get('firstDay')} ~ {BACK_END} 전, 요약 {st.get('summaries', 0)}개)", "info")
        return 0
    keep = config.MATERIAL_MAP_MODELS
    config.MATERIAL_MAP_MODELS = keep[:1]   # S12: 정기 판정 첫 모델만
    try:
        done, n, used = apply(picked, log=lambda msg, *a: log(msg))
    finally:
        config.MATERIAL_MAP_MODELS = keep
    lines = 0
    for vid, d in picked:
        if vid not in done:
            continue
        issues = [{**it, "map_back": today} for it in done[vid]]
        extra = {}
        if d.get("picks") and not all("map_line" in p for p in d["picks"]):   # 종목 의견도 지금 요약과 같게 (AI 없음)
            extra["picks"] = [{**p, **pick_fields(p)} for p in d["picks"]]
        store.set_summary_fields(vid, issues=issues, mapStatus="done", mapAt=store.now_utc(), mapBack=today, **extra)
        lines += len(issues)
    days = sorted({(d.get("createdAt").astimezone(config.KST).strftime("%Y-%m-%d")) for vid, d in picked if vid in done})
    for k, v in (("summaries", len(done)), ("lines", lines), ("py", n["파이썬"]), ("ai", n["AI"]), ("fail", n["AI 실패"])):
        st[k] = st.get(k, 0) + v
    st["models"] = sorted(set(st.get("models") or []) | set(used))
    st["lastDay"] = max([st.get("lastDay") or ""] + days)
    st["day"] = day   # 그날 남은 요약은 다음 실행에서 (다 붙인 요약은 mapStatus 가 생겨 다시 고르지 않음)
    ref.set(st, merge=True)
    log(f"재료 지도 소급: {', '.join(days) or day} 요약 {len(done)}/{len(picked)}개 · 이슈 {lines}줄 (같은 주제 묶어 판정: "
        f"파이썬 {n['파이썬']} · AI {n['AI']} · AI 실패 {n['AI 실패']}" + (f", 모델 {', '.join(used)}" if used else "")
        + f") · 누적 요약 {st['summaries']}개", "info")
    return len(done)


# ---------- 시험 (trial material-map): 최근 요약에 저장 없이 판정만, 글은 비공개 시험 결과에 ----------

def main():
    import argparse
    from datetime import datetime, timedelta, timezone
    from collections import Counter

    import private
    import store
    from google.cloud.firestore_v1.base_query import FieldFilter

    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    args = ap.parse_args()
    db = store.init()
    since = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    rows = [(d.id, d.to_dict() or {}) for d in db.collection("summaries").where(filter=FieldFilter("createdAt", ">=", since)).stream()]
    rep = private.Report("material-map", f"재료 지도 줄 번호 시험 (최근 {args.hours:g}시간 요약 {len(rows)}개)")
    done, n, used = apply(rows, log=rep.log)
    lines = Counter()
    for vid, issues in done.items():
        for it in issues:
            lines[it["map_line"] or AI_FAIL] += 1
            rep.line(f"{vid}  {it['map_line'] or '-':<6} {it['map_who']:<4} {it['map_by']:<22} {it.get('topic')}"
                     + (f"  후보 {it['map_cand']}" if it["map_cand"] else ""))
    picks = Counter(pick_fields(p)["map_line"] for _, d in rows for p in d.get("picks") or [])
    print(f"요약 {len(rows)}개 중 판정 끝 {len(done)}개 · 같은 주제 묶은 단위: 파이썬 {n['파이썬']} · AI {n['AI']} · AI 실패 {n['AI 실패']}"
          f" · 모델 {', '.join(used) or '-'} · AI 요청 {llm.requests_made}번")
    print("이슈 줄 분포: " + ", ".join(f"{k} {v}" for k, v in lines.most_common()))
    print("종목 의견: " + (", ".join(f"{k} {v}" for k, v in picks.most_common()) or "없음"))
    rep.save()


if __name__ == "__main__":
    main()
