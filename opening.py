"""온라인 수시대관 오픈 규칙 예측 · 검증 · 학습

관측으로 알게 된 것
- 11/27: '매월 1일 오픈' 가설로 시작
- 11/28~30: 날짜마다 '사용일 3일 전' 하루씩만 열림 (11/28→12/1, 11/29→12/2, 11/30→12/3)
- 11/30 저녁: 12/3까지 다시 닫힘 (월말 처리로 추정)
- 12/1: 12/4~12/31이 한꺼번에 열림
- 날짜 상태는 코트마다 다르다. 정규대관으로 꽉 찬 날(주로 주말)은 그 코트에서 '예약불가'로 보인다.
  → 12개 코트 중 하나라도 열린 날짜를 '열린 날짜'로 본다.
  → 규칙 범위 안이라도 꽉 찬 날은 닫혀 보일 수 있어서, 범위의 '양 끝'이 맞는지로 판정한다.

방식: 후보 규칙 여러 개를 모든 관측에 대해 채점하고, 가장 잘 맞는 규칙을 현재 규칙으로 쓴다.
상태는 관측 기록 파일(observations.jsonl)에서 매번 새로 계산한다. (같은 관측을 두 번 반영하는 일이 없도록)
"""
import calendar
import json
import os
import threading
from datetime import date, datetime, timedelta

STATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")
OBS_FILE = os.path.join(STATE_DIR, "observations.jsonl")
STATE_FILE = os.path.join(STATE_DIR, "opening_state.json")  # 화면/디버깅용 사본
_lock = threading.Lock()

LEAD = 3  # 사용일 N일 전 (사이트 이용가능일 시작 = 오늘+3 으로도 확인됨)
EDGE_TOLERANCE = 3  # 범위 끝 날짜가 꽉 차서 안 보일 수 있는 여유(일)
CONFIRM_HITS = 3  # 3일 이상 맞고 최근 불일치가 없으면 확정
RECENT = 5  # 최근 며칠의 판정으로 '현재 규칙'을 고를지 (하루에 판정 1개: 그날 마지막 관측)


# ---------- 유틸 ----------
def ymd(d):
    return d.strftime("%Y%m%d")


def from_ymd(s):
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def ym_of(d):
    return f"{d.year}{d.month:02d}"


def add_month(ym, n):
    y, m = int(ym[:4]), int(ym[4:]) - 1 + n
    return f"{y + m // 12}{m % 12 + 1:02d}"


def month_end(d):
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def md(d):
    return f"{d.month}/{d.day}"


# ---------- 후보 규칙 ----------
# window(today) -> (첫 날짜, 마지막 날짜) : 오늘 온라인으로 신청할 수 있는 사용일 범위
def h_month_end(t, n=None):
    a = t + timedelta(days=LEAD)
    return a, max(a, month_end(t))


def h_single(t, n=None):
    a = t + timedelta(days=LEAD)
    return a, a


def h_rolling(t, n=30):
    return t + timedelta(days=LEAD), t + timedelta(days=n)


HYPOTHESES = {
    "month_end": (h_month_end, f"사용일 {LEAD}일 전부터 이번 달 말일까지 (말일까지 {LEAD}일이 안 남으면 {LEAD}일 뒤 하루만)"),
    "single": (h_single, f"사용일 {LEAD}일 전 하루만"),
    "rolling": (h_rolling, "사용일 {n}일 전 ~ " + f"{LEAD}일 전 (매일 하루씩 밀림)"),
}


def window(key, t, n):
    return HYPOTHESES[key][0](t, n)


def describe(key, n):
    return HYPOTHESES[key][1].format(n=n)


def judge(key, t, n, opened):
    """관측 하나를 후보 규칙으로 판정. True/False, 판정 불가면 None."""
    if not opened:
        return None  # 전부 닫힘: 오픈 전/점검/월말 처리일 수 있어 판정 보류
    a, b = window(key, t, n)
    ds = [from_ymd(x) for x in opened]
    lo, hi = min(ds), max(ds)
    if lo < a or hi > b:
        return False  # 범위 밖 날짜가 열림
    return (lo - a).days <= EDGE_TOLERANCE and (b - hi).days <= EDGE_TOLERANCE


def predicted_open_day(key, n, d):
    """사용일 d 가 처음 신청 가능해지는 날 (규칙상)."""
    for back in range(62, -1, -1):
        t = d - timedelta(days=back)
        a, b = window(key, t, n)
        if a <= d <= b:
            return t
    return None


# ---------- 상태 계산 ----------
def read_observations():
    out = []
    try:
        with open(OBS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    o = json.loads(line)
                    if "open_dates" in o:
                        out.append(o)
    except FileNotFoundError:
        pass
    return out


def build_state(observations):
    verdicts = {k: {} for k in HYPOTHESES}  # 날짜 → 그날 마지막 판정
    # 롤링 후보의 N은 전체 관측에서 본 가장 먼 날짜로 먼저 정해 두고 채점 (채점 중에 바뀌면 무조건 맞아 버림)
    roll_n = max([LEAD] + [(from_ymd(x) - datetime.fromisoformat(o["at"]).date()).days
                           for o in observations for x in o["open_dates"]])
    log, dates = [], {}
    events = {"day": None, "month": None}  # 오픈 시각 범위 (하루씩 열림 / 한 달치 한꺼번에)
    close_window = None
    ever_opened = set()
    prev_shape = None
    prev = None

    def add_log(now, msg):
        log.append(f"{now:%m/%d %H:%M} {msg}")

    for obs in observations:
        now = datetime.fromisoformat(obs["at"])
        t = now.date()
        opened = set(obs["open_dates"])

        # 사이트 이용가능일 모양 변화
        try:
            pa, pb = (date.fromisoformat(x.strip()) for x in obs["period"].split("~"))
            shape = f"시작=오늘{(pa - t).days:+d}일, 끝=오늘{(pb - t).days:+d}일"
            if prev_shape and shape != prev_shape:
                add_log(now, f"사이트 이용가능일 설정 변경: {obs['period']}")
            prev_shape = shape
        except Exception:
            pass

        # 후보 규칙 채점 (하루에 하나: 그날 마지막 판정)
        for k in HYPOTHESES:
            r = judge(k, t, roll_n, opened)
            if r is not None:
                verdicts[k][t.isoformat()] = r

        # 날짜별 닫힘→열림 / 전체 닫힘 기록
        # - 관측 방식이 같은 관측끼리만 비교 (1번 코트만 본 예전 관측 ↔ 12개 코트 관측은 비교 불가)
        # - 처음 열린 날짜만 '오픈'으로 봄 (예약 취소로 다시 열린 날짜는 제외)
        comparable = prev is not None and ("courts" in prev) == ("courts" in obs)
        if comparable:
            pt = datetime.fromisoformat(prev["at"])
            prev_open = set(prev["open_dates"])
            first = sorted(x for x in opened - prev_open if x not in ever_opened)
            day_new = [x for x in first if (from_ymd(x) - t).days == LEAD]
            bulk = [x for x in first if x not in day_new]
            if pt.date() == t:
                lo = pt.strftime("%H:%M")
            elif pt.date() == t - timedelta(days=1):
                lo = "00:00"
            else:
                lo = None  # 관측 공백이 길어 시각은 못 좁힘
            for kind, xs in (("day", day_new), ("month", bulk)):
                if not xs:
                    continue
                rng = md(from_ymd(xs[0])) + (f"~{md(from_ymd(xs[-1]))}" if len(xs) > 1 else "")
                add_log(now, f"새로 열림: {rng} ({len(xs)}일) · {pt:%m/%d %H:%M}~{now:%H:%M} 사이")
                for x in xs:
                    dates.setdefault(x, {})["opened"] = f"{pt:%m/%d %H:%M} ~ {now:%m/%d %H:%M}"
                if lo and (kind == "day" or len(xs) >= 5):
                    events[kind] = narrow(events[kind], lo, now.strftime("%H:%M"))
            if prev_open and not opened:
                add_log(now, f"전부 닫힘 ({pt:%m/%d %H:%M}~{now:%H:%M} 사이)")
                if pt.date() == t:
                    close_window = narrow(close_window, pt.strftime("%H:%M"), now.strftime("%H:%M"))
        ever_opened |= opened
        prev = obs

    scores = {}
    for k, v in verdicts.items():
        days = sorted(v)
        scores[k] = {"checks": len(days), "hits": sum(v[d] for d in days),
                     "hit_days": [d for d in days if v[d]], "recent": [v[d] for d in days[-RECENT:]]}

    # 현재 규칙: 최근 며칠 적중률 → 전체 적중 일수 순
    def rank(k):
        sc = scores[k]
        rec = sc["recent"]
        return (sum(rec) / len(rec) if rec else 0, sc["hits"])

    best = max(HYPOTHESES, key=rank)
    sc = scores[best]
    misses = sc["recent"].count(False)
    if sc["hits"] >= CONFIRM_HITS and misses == 0:
        status = "확정"
    elif sc["hits"]:
        status = "유력" if misses == 0 else "부분 일치"
    else:
        status = "관측 중"
    return {
        "best": best, "status": status, "roll_n": roll_n, "scores": scores,
        "time": events, "close_window": close_window, "dates": dates,
        "log": log[-12:], "last_obs": observations[-1] if observations else None,
        "obs_count": len(observations),
    }


def narrow(w, lo, hi):
    if w and max(w["lo"], lo) <= min(w["hi"], hi):
        return {"lo": max(w["lo"], lo), "hi": min(w["hi"], hi), "n": w["n"] + 1}
    return {"lo": lo, "hi": hi, "n": 1}


def load_state():
    with _lock:
        return build_state(read_observations())


# ---------- 관측 ----------
def collect(fetch_json, company, part, open_states, now, courts):
    """12개 코트의 이번 달·다음 달 날짜 상태를 모아 '한 코트라도 열린 날짜'를 만든다."""
    detail = fetch_json("rest/facilities/place_detail", company_code=company, part_code=part, place_code=courts[0])
    cur = ym_of(now.date())
    months = [cur, add_month(cur, 1)]
    count = {}
    for ym in months:
        for pc in courts:
            days = fetch_json("rest/facilities/place_month_state_list", company_code=company, part_code=part,
                              place_code=pc, base_date=ym + "01", rent_type="1001", mem_no="")
            for d in days if isinstance(days, list) else []:
                key = d["date"].replace("-", "")
                if key[:6] == ym and d.get("state_cd") in open_states:
                    count[key] = count.get(key, 0) + 1
    return {"at": now.isoformat(timespec="seconds"), "period": detail.get("period", ""),
            "receipt": detail.get("receipt_period", ""), "months": months,
            "open_dates": sorted(count), "open_courts": count, "courts": len(courts)}


def observe(fetch_json, company, part, open_states, now, courts):
    obs = collect(fetch_json, company, part, open_states, now, courts)
    with _lock:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(OBS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(obs, ensure_ascii=False) + "\n")
        state = build_state(read_observations())
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    return state


def poll_interval(state, now):
    return 1800


# ---------- 화면용 요약 ----------
def summary(state, now):
    t = now.date()
    best, n = state["best"], state["roll_n"]
    a, b = window(best, t, n)
    sc = state["scores"][best]

    # 앞으로 4일 동안 새로 열릴 날짜
    upcoming = []
    for i in range(0, 45):
        day = t + timedelta(days=i)
        a2, b2 = window(best, day, n)
        if i:
            pa, pb = window(best, day - timedelta(days=1), n)
            new = [a2 + timedelta(days=j) for j in range((b2 - a2).days + 1) if a2 + timedelta(days=j) > pb]
        else:
            new = [a2 + timedelta(days=j) for j in range((b2 - a2).days + 1)]
        if new:
            upcoming.append({"openDay": day.isoformat(), "from": ymd(new[0]), "to": ymd(new[-1]), "count": len(new)})
        if len(upcoming) >= 5:
            break

    # 달력용: 이번 달 ~ 두 달 뒤 날짜별 예상 오픈일
    open_days = {}
    start = t.replace(day=1)
    for i in range(0, 92):
        d = start + timedelta(days=i)
        p = predicted_open_day(best, n, d)
        if p:
            open_days[ymd(d)] = ymd(p)

    lo = state["last_obs"]
    return {
        "rule": {"key": best, "desc": describe(best, n), "status": state["status"],
                 "hits": sc["hits"], "checks": sc["checks"], "days": len(sc["hit_days"])},
        "candidates": [{"key": k, "desc": describe(k, n), "hits": s["hits"], "checks": s["checks"],
                        "recentMiss": s["recent"].count(False)} for k, s in state["scores"].items()],
        "todayWindow": {"from": ymd(a), "to": ymd(b)},
        "openNow": lo["open_dates"] if lo and lo["at"][:10] == t.isoformat() else None,
        "upcoming": upcoming,
        "openDays": open_days,
        "timeWindows": state["time"],
        "closeWindow": state["close_window"],
        "log": state["log"],
        "lastObs": {k: lo[k] for k in ("at", "period", "open_dates")} if lo else None,
        "obsCount": state["obs_count"],
    }
