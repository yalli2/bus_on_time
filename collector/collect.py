#!/usr/bin/env python3
"""
서울·경기 버스 실제 운행 수집기 (bus_on_time)

공공데이터포털의 '버스위치정보' API를 일정 간격으로 조회해서,
각 차량이 노선의 몇 번째 정류장을 지나고 있는지 기록하고
두 번의 조회 사이에 지나간 정류장의 통과(도착) 시각을 추정해 저장합니다.

  - 서울: ws.bus.go.kr (서울특별시_버스위치정보조회 / 노선정보조회)
  - 경기: apis.data.go.kr/6410000 (경기도_버스위치정보 / 버스노선 조회 v2)

결과
  data/index.json                         수집 중인 노선 목록
  data/<region>/<routeId>/route.json      노선 정보(정류장 목록, 계획 배차간격)
  data/<region>/<routeId>/<YYYY-MM-DD>.json  일자별 운행 기록

표준 라이브러리만 사용합니다 (pip 설치 불필요).

사용법
  SEOUL_BUS_KEY=... GG_BUS_KEY=... python collector/collect.py --duration 2100
  python collector/collect.py --once          # 한 번만 조회 (테스트용)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

KST = dt.timezone(dt.timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CONFIG = ROOT / "config" / "routes.json"
STATE_FILE = DATA / "_state.json"
CUTOFF_HOUR = 4          # 운행일 기준: 새벽 4시 전은 전날 운행으로 봄
TRIP_GAP_SEC = 1800      # 30분 넘게 안 보이면 새 운행으로 봄
MAX_INTERP_SEC = 1200    # 20분 넘게 비어 있으면 그 사이 통과 시각은 추정하지 않음
ROUTE_REFRESH_DAYS = 3   # 노선 정보 갱신 주기

SEOUL_BASE = "http://ws.bus.go.kr/api/rest"
GG_BASE = "https://apis.data.go.kr/6410000"


# ───────────────────────── 공통 유틸 ─────────────────────────
def log(*a):
    print(dt.datetime.now(KST).strftime("[%H:%M:%S]"), *a, flush=True)


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


def service_day(t: dt.datetime) -> dt.date:
    return (t - dt.timedelta(hours=CUTOFF_HOUR)).date()


def day_seconds(t: dt.datetime, day: dt.date) -> int:
    """운행일 0시 기준 초 (자정을 넘기면 86400 이상)"""
    base = dt.datetime.combine(day, dt.time(0, 0), KST)
    return int((t - base).total_seconds())


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, obj, compact=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if compact:
        txt = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    else:
        txt = json.dumps(obj, ensure_ascii=False, indent=1)
    tmp.write_text(txt, encoding="utf-8")
    tmp.replace(path)


def as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def to_int(x, default=None):
    try:
        return int(float(str(x).strip()))
    except (TypeError, ValueError):
        return default


def fetch_json(url: str, retries: int = 2):
    """GET → JSON. 테스트에서는 이 함수를 바꿔 끼워 모의 응답을 넣습니다."""
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode("utf-8", errors="replace")
            if raw.lstrip().startswith("<"):
                # 키 오류 등은 XML로 오는 경우가 많음
                raise RuntimeError("JSON이 아닌 응답: " + raw[:200].replace("\n", " "))
            return json.loads(raw)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"요청 실패: {last}")


def key_param(env_name: str) -> str:
    k = os.environ.get(env_name, "").strip()
    if not k:
        return ""
    # 포털의 '인코딩 키'를 넣어도, '디코딩 키'를 넣어도 동작하도록
    return urllib.parse.quote(urllib.parse.unquote(k), safe="")


# ───────────────────────── 서울 API ─────────────────────────
class Seoul:
    region = "seoul"
    env = "SEOUL_BUS_KEY"

    def __init__(self):
        self.key = key_param(self.env)

    def _get(self, path, **params):
        q = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
        url = f"{SEOUL_BASE}/{path}?serviceKey={self.key}&resultType=json&{q}"
        js = fetch_json(url)
        hdr = js.get("msgHeader") or {}
        cd = str(hdr.get("headerCd", "0"))
        if cd not in ("0", "4"):  # 4 = 결과 없음
            raise RuntimeError(f"서울 API 오류 {cd}: {hdr.get('headerMsg')}")
        return as_list((js.get("msgBody") or {}).get("itemList"))

    def find_route(self, entry):
        if entry.get("routeId"):
            return str(entry["routeId"])
        items = self._get("busRouteInfo/getBusRouteList", strSrch=entry["name"])
        exact = [i for i in items if str(i.get("busRouteNm")) == str(entry["name"])]
        if not exact:
            raise RuntimeError(f"서울 노선 '{entry['name']}'을(를) 찾지 못했습니다")
        return str(exact[0]["busRouteId"])

    def route_info(self, rid):
        info = (self._get("busRouteInfo/getRouteInfo", busRouteId=rid) or [{}])[0]
        stops = self._get("busRouteInfo/getStaionByRoute", busRouteId=rid)
        type_names = {"1": "공항", "2": "마을", "3": "간선", "4": "지선", "5": "순환",
                      "6": "광역", "7": "인천", "8": "경기", "9": "폐지", "0": "공용"}
        term = to_int(info.get("term"))
        return {
            "region": "seoul",
            "routeId": rid,
            "name": str(info.get("busRouteNm") or ""),
            "typeName": type_names.get(str(info.get("routeType")), "서울"),
            "start": info.get("stStationNm"),
            "end": info.get("edStationNm"),
            "firstTime": fmt_hm(info.get("firstBusTm")),
            "lastTime": fmt_hm(info.get("lastBusTm")),
            "company": info.get("corpNm"),
            "headway": {"term": term, "source": "서울 노선정보 term(배차간격, 분)"},
            "stops": [
                {
                    "seq": to_int(s.get("seq")),
                    "id": str(s.get("station") or ""),
                    "name": s.get("stationNm"),
                    "ars": str(s.get("arsId") or ""),
                    "dir": s.get("direction"),
                }
                for s in stops
                if to_int(s.get("seq")) is not None
            ],
        }

    def positions(self, rid):
        """[(차량번호, 현재 정류장 순번, 관측시각)]"""
        out = []
        for b in self._get("buspos/getBusPosByRtid", busRouteId=rid):
            if str(b.get("isrunyn", "1")) == "0":
                continue
            plate = b.get("plainNo") or b.get("vehId")
            seq = to_int(b.get("sectOrd"))
            if not plate or seq is None:
                continue
            t = None
            tm = str(b.get("dataTm") or "")
            if len(tm) >= 14:
                try:
                    t = dt.datetime.strptime(tm[:14], "%Y%m%d%H%M%S").replace(tzinfo=KST)
                except ValueError:
                    t = None
            out.append((str(plate), seq, t))
        return out


# ───────────────────────── 경기 API (v2) ─────────────────────────
class Gyeonggi:
    region = "gyeonggi"
    env = "GG_BUS_KEY"

    def __init__(self):
        self.key = key_param(self.env)

    def _get(self, path, list_key, **params):
        q = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
        url = f"{GG_BASE}/{path}?serviceKey={self.key}&format=json&{q}"
        js = fetch_json(url)
        js = js.get("response", js)
        hdr = js.get("msgHeader") or {}
        cd = str(hdr.get("resultCode", "0"))
        if cd not in ("0", "4"):
            raise RuntimeError(f"경기 API 오류 {cd}: {hdr.get('resultMessage')}")
        body = js.get("msgBody") or {}
        return as_list(body.get(list_key))

    def find_route(self, entry):
        if entry.get("routeId"):
            return str(entry["routeId"])
        items = self._get("busrouteservice/v2/getBusRouteListv2", "busRouteList", keyword=entry["name"])
        exact = [i for i in items if str(i.get("routeName")) == str(entry["name"])]
        area = entry.get("area")
        if area:
            exact = [i for i in exact if area in str(i.get("regionName", ""))]
        if not exact:
            raise RuntimeError(f"경기 노선 '{entry['name']}' ({area or '지역 미지정'})을(를) 찾지 못했습니다")
        if len(exact) > 1:
            log(f"  ! '{entry['name']}' 후보가 {len(exact)}개 있어 첫 번째를 씁니다:",
                ", ".join(f"{i.get('regionName')}:{i.get('routeId')}" for i in exact),
                "→ config에 area 또는 routeId를 지정하세요")
        return str(exact[0]["routeId"])

    def route_info(self, rid):
        info = (self._get("busrouteservice/v2/getBusRouteInfoItemv2", "busRouteInfoItem", routeId=rid) or [{}])[0]
        stops = self._get("busrouteservice/v2/getBusRouteStationListv2", "busRouteStationList", routeId=rid)
        return {
            "region": "gyeonggi",
            "routeId": rid,
            "name": str(info.get("routeName") or ""),
            "typeName": info.get("routeTypeName") or "경기",
            "area": info.get("regionName"),
            "start": info.get("startStationName"),
            "end": info.get("endStationName"),
            "firstTime": fmt_hm(info.get("upFirstTime")),
            "lastTime": fmt_hm(info.get("upLastTime")),
            "company": info.get("companyName"),
            "headway": {
                "peak": to_int(info.get("peekAlloc")),
                "offpeak": to_int(info.get("nPeekAlloc")),
                "source": "경기 노선정보 peekAlloc/nPeekAlloc(첨두/비첨두 배차간격, 분)",
            },
            "stops": [
                {
                    "seq": to_int(s.get("stationSeq")),
                    "id": str(s.get("stationId") or ""),
                    "name": s.get("stationName"),
                    "ars": str(s.get("mobileNo") or "").strip(),
                    "turn": str(s.get("turnYn", "N")) == "Y",
                }
                for s in stops
                if to_int(s.get("stationSeq")) is not None
            ],
        }

    def positions(self, rid):
        out = []
        for b in self._get("buslocationservice/v2/getBusLocationListv2", "busLocationList", routeId=rid):
            plate = b.get("plateNo") or b.get("vehId")
            seq = to_int(b.get("stationSeq"))
            if plate and seq is not None:
                out.append((str(plate), seq, None))
        return out


def fmt_hm(v):
    s = "".join(ch for ch in str(v or "") if ch.isdigit())
    if len(s) >= 12:          # yyyyMMddHHmm...
        s = s[8:12]
    if len(s) == 3:
        s = "0" + s
    return f"{s[:2]}:{s[2:4]}" if len(s) >= 4 else None


APIS = {"seoul": Seoul, "gyeonggi": Gyeonggi}


# ───────────────────────── 통과 시각 추정 ─────────────────────────
class Recorder:
    """차량별 직전 위치를 기억해 두었다가, 다음 조회에서 앞으로 나아간 만큼
    그 사이 정류장들의 통과 시각을 선형 보간으로 추정한다."""

    def __init__(self, state: dict, poll: int):
        self.state = state          # {routeKey: {plate: {...}}}
        self.poll = poll
        self.days: dict[tuple, dict] = {}   # (region, rid, date) → day json

    def day_doc(self, region, rid, day: str):
        k = (region, rid, day)
        if k not in self.days:
            p = DATA / region / rid / f"{day}.json"
            doc = read_json(p) or {"region": region, "routeId": rid, "date": day, "poll": self.poll, "trips": []}
            doc["_idx"] = {t["id"]: t for t in doc["trips"]}
            self.days[k] = doc
        return self.days[k]

    def put(self, region, rid, trip, seq, t_epoch, unc):
        day = trip["day"]
        doc = self.day_doc(region, rid, day)
        tr = doc["_idx"].get(trip["id"])
        if tr is None:
            tr = {"id": trip["id"], "v": trip["plate"], "t": {}}
            doc["trips"].append(tr)
            doc["_idx"][trip["id"]] = tr
        base = dt.datetime.fromisoformat(day + "T00:00:00+09:00").timestamp()
        tr["t"][str(seq)] = [int(round(t_epoch - base)), int(round(unc))]

    def observe(self, region, rid, obs, poll_time: dt.datetime, max_seq: int):
        rkey = f"{region}:{rid}"
        st = self.state.setdefault(rkey, {})
        seen = set()
        n_events = 0
        for plate, seq, t in obs:
            t = t or poll_time
            te = t.timestamp()
            seen.add(plate)
            prev = st.get(plate)
            new_trip = (
                prev is None
                or te - prev["t"] > TRIP_GAP_SEC
                or seq < prev["seq"] - 2              # 회차 후 다시 1번부터 → 새 운행
            )
            if new_trip:
                st[plate] = {
                    "seq": seq, "t": te, "plate": plate,
                    "id": f"{plate}@{int(te)}",
                    "day": service_day(t).isoformat(),
                }
                continue
            if seq == prev["seq"]:
                prev["t"] = te          # 같은 구간에 머무는 중 → 가장 최근 관측으로 기준점 갱신
                continue
            if seq < prev["seq"]:
                continue                # 1~2칸 뒤로 튄 값은 위치 오차로 보고 무시
            p, n = prev["seq"], seq
            dt_s = te - prev["t"]
            if 0 < dt_s <= MAX_INTERP_SEC:
                step = dt_s / (n - p)
                unc = max(step / 2, 15)
                if p == 1:   # 기점 출발 시각
                    self.put(region, rid, prev, 1, prev["t"] + 0.25 * step, unc)
                    n_events += 1
                for k in range(p + 1, n + 1):
                    tk = prev["t"] + (k - p - 0.5) * step
                    self.put(region, rid, prev, k, tk, unc)
                    n_events += 1
            prev["seq"], prev["t"] = n, te
        # 오래 안 보인 차량 정리
        cutoff = poll_time.timestamp() - TRIP_GAP_SEC
        for plate in [p for p, v in st.items() if p not in seen and v["t"] < cutoff]:
            del st[plate]
        return n_events

    def flush(self):
        for (region, rid, day), doc in self.days.items():
            out = {k: v for k, v in doc.items() if k != "_idx"}
            out["trips"].sort(key=lambda tr: min((v[0] for v in tr["t"].values()), default=0))
            out["updated"] = now_kst().isoformat(timespec="seconds")
            write_json(DATA / region / rid / f"{day}.json", out, compact=True)


# ───────────────────────── 노선 준비 / 인덱스 ─────────────────────────
def prepare_routes(cfg, apis):
    cache = read_json(DATA / "_routes_cache.json", {})
    ready = []
    for entry in cfg.get("routes", []):
        region = entry.get("region")
        api = apis.get(region)
        if api is None or not api.key:
            log(f"  - 건너뜀: {entry} (지역 또는 {APIS.get(region, Seoul).env} 키 없음)")
            continue
        ck = f"{region}|{entry.get('name')}|{entry.get('area', '')}|{entry.get('routeId', '')}"
        try:
            rid = cache.get(ck) or api.find_route(entry)
            cache[ck] = rid
            rpath = DATA / region / rid / "route.json"
            info = read_json(rpath)
            stale = True
            if info and info.get("updated"):
                age = now_kst() - dt.datetime.fromisoformat(info["updated"])
                stale = age.days >= ROUTE_REFRESH_DAYS
            if stale:
                info = api.route_info(rid)
                if entry.get("label"):
                    info["label"] = entry["label"]
                if entry.get("headway"):            # 계획 배차간격 직접 지정 시 덮어쓰기
                    info["headway"] = {**entry["headway"], "source": "config/routes.json 직접 지정"}
                info["updated"] = now_kst().isoformat(timespec="seconds")
                write_json(rpath, info)
                log(f"  노선 정보 갱신: {region} {info['name']} ({rid}), 정류장 {len(info['stops'])}개")
            ready.append((api, region, rid, info))
        except Exception as e:  # noqa: BLE001
            log(f"  ! 노선 준비 실패 {entry}: {e}")
    write_json(DATA / "_routes_cache.json", cache)
    return ready


def build_index(poll):
    routes = []
    for region in ("seoul", "gyeonggi"):
        base = DATA / region
        if not base.exists():
            continue
        for rdir in sorted(base.iterdir()):
            info = read_json(rdir / "route.json")
            if not info:
                continue
            dates = sorted(p.stem for p in rdir.glob("????-??-??.json"))
            routes.append({
                "key": f"{region}:{info['routeId']}",
                "region": region,
                "routeId": info["routeId"],
                "name": info.get("name"),
                "label": info.get("label"),
                "typeName": info.get("typeName"),
                "area": info.get("area"),
                "start": info.get("start"),
                "end": info.get("end"),
                "headway": info.get("headway"),
                "stops": len(info.get("stops", [])),
                "dates": dates,
            })
    write_json(DATA / "index.json", {
        "generated": now_kst().isoformat(timespec="seconds"),
        "poll_seconds": poll,
        "routes": routes,
    })


def in_service(cfg, t: dt.datetime) -> bool:
    sh = cfg.get("service_hours") or {"start": "04:30", "end": "01:00"}
    s = dt.time.fromisoformat(sh["start"])
    e = dt.time.fromisoformat(sh["end"])
    cur = t.timetz().replace(tzinfo=None)
    return (s <= cur or cur < e) if e < s else (s <= cur < e)


def budget_check(cfg, ready, poll):
    sh = cfg.get("service_hours") or {"start": "04:30", "end": "01:00"}
    s = dt.datetime.combine(dt.date.today(), dt.time.fromisoformat(sh["start"]))
    e = dt.datetime.combine(dt.date.today(), dt.time.fromisoformat(sh["end"]))
    if e <= s:
        e += dt.timedelta(days=1)
    per_route = int((e - s).total_seconds() / poll)
    limit = cfg.get("daily_limit", 1000)
    for region in ("seoul", "gyeonggi"):
        n = sum(1 for r in ready if r[1] == region)
        if n:
            total = n * per_route
            flag = "OK" if total <= limit else "⚠ 일일 한도 초과 예상"
            log(f"  트래픽 예상 {region}: 노선 {n}개 × {per_route}회 = {total}회/일 (한도 {limit}) {flag}")


# ───────────────────────── 메인 ─────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=int, default=2100, help="실행 시간(초). 기본 35분")
    ap.add_argument("--once", action="store_true", help="한 번만 조회")
    ap.add_argument("--interval", type=int, help="조회 간격(초). 기본은 config의 poll_seconds")
    ap.add_argument("--ignore-hours", action="store_true", help="운행 시간대 밖에서도 조회")
    args = ap.parse_args()

    cfg = read_json(CONFIG, {})
    poll = args.interval or int(cfg.get("poll_seconds", 180))
    if not args.ignore_hours and not in_service(cfg, now_kst()):
        log("운행 시간대가 아니어서 종료합니다.")
        build_index(poll)
        return

    apis = {r: cls() for r, cls in APIS.items()}
    if not any(a.key for a in apis.values()):
        log("API 키가 없어 수집을 건너뜁니다. SEOUL_BUS_KEY / GG_BUS_KEY 환경변수(또는 GitHub Secrets)를 설정하세요.")
        return

    log("노선 준비 중…")
    ready = prepare_routes(cfg, apis)
    if not ready:
        log("수집할 노선이 없습니다. config/routes.json을 확인하세요.")
        sys.exit(1)
    budget_check(cfg, ready, poll)

    state = read_json(STATE_FILE, {})
    rec = Recorder(state, poll)
    deadline = time.time() + (0 if args.once else args.duration)
    last_flush = time.time()
    rounds = 0
    while True:
        tick = time.time()
        pt = now_kst()
        if not args.ignore_hours and not in_service(cfg, pt):
            log("운행 시간대가 끝나 종료합니다.")
            break
        for api, region, rid, info in ready:
            try:
                obs = api.positions(rid)
                n = rec.observe(region, rid, obs, pt, len(info.get("stops", [])))
                log(f"  {region} {info['name']}: 차량 {len(obs)}대, 통과 기록 +{n}")
            except Exception as e:  # noqa: BLE001
                log(f"  ! {region} {info.get('name')} 조회 실패: {e}")
        rounds += 1
        if time.time() - last_flush > 600:
            rec.flush()
            write_json(STATE_FILE, state, compact=True)
            last_flush = time.time()
        if args.once or time.time() + poll > deadline:
            break
        time.sleep(max(1, poll - (time.time() - tick)))

    rec.flush()
    write_json(STATE_FILE, state, compact=True)
    build_index(poll)
    log(f"완료: {rounds}회 조회")


if __name__ == "__main__":
    main()
