#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
한강라면 매장 노트북용 실시간 수집 봇 (1분마다)

- 목록은 HTTP로 3개월치를 가져오고(빠름), 여러 품목 묶음거래는 영수증 상세를
  '한 번만' 열어 캐시(bundle_cache.json)에 저장해 재사용한다 → 매 사이클이 가볍다.
- 결과 docs/data.json 이 바뀌었을 때만 git commit & push 한다.
- 노트북이 켜져 있는 동안 계속 돌고, 끄면 멈춘다(다시 켜면 재개).

한 번만 설치: setup.bat  /  실행: run.bat
"""

import os, re, json, sys, time, calendar, subprocess
from datetime import datetime, timezone, timedelta
import requests

KST = timezone(timedelta(hours=9))
MONTHS_BACK = 3
INTERVAL = 60  # 초

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DATA_PATH = os.path.join(REPO, "docs", "data.json")
CACHE_PATH = os.path.join(HERE, "bundle_cache.json")

MACHINES = [
    ("라면1", "hgdandae2", "vendingpay"),
    ("라면2", "hgdandae3", "vendingpay"),
    ("냉동",  "hgdandae4", "bangsopener"),
    ("냉장",  "hgdandae5", "bangsopener"),
    # 슬림(hgdandae1)은 매장에서 철거되어 수집 중단.
]
PLATFORMS = {
    "vendingpay": {
        "list":    "https://vendingpay.kr/dongseo/tech/app/api/sales_res_td.do",
        "machine": "https://vendingpay.kr/dongseo/tech/app/{code}",
        "receipt": "https://vendingpay.kr/dongseo/tech/app/receipt_prev.do",
        "f_product": "product", "f_amount": "price", "f_dt": "datetime", "f_id": "orderno",
        "stock": "https://vendingpay.kr/dongseo/tech/app/ipgo.do",
        "params": lambda code, y, m: {"id": code, "ym": f"{y}-{m:02d}-01",
                                      "tm": f"{y}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"},
    },
    "bangsopener": {
        "list":    "http://bangsopener.co.kr/opener/appadmin/tsres.do",
        "machine": "http://bangsopener.co.kr/opener/kiosk/adminapp/{code}",
        "receipt": "http://bangsopener.co.kr/opener/kiosk/appadmin/receipt_prev.do",
        "f_product": "product", "f_amount": "amount", "f_dt": "datetime", "f_id": "ordern",
        "stock": "http://bangsopener.co.kr/opener/kiosk/appadmin/proup.do",
        "params": lambda code, y, m: {"id": code, "datetime": f"{y}-{m:02d}"},
        # 사이트가 바뀌며 "외N개" 표시가 사라짐 → 주문마다 상세를 확인해 품목을 정확히 나눔.
        # 영수증 표는 화면에서 JS로 그려져서(HTML엔 없음) 표 대신 원본 JSON API를 바로 부른다.
        # (한 번 확인한 주문은 캐시에 저장돼 다시 부르지 않음)
        "always_detail": True,
        "detail_json": True,
        "detail_path": "/opener/kiosk/store_name.do",   # id=Store_Nm & ordern=주문번호 → 품목 JSON
        # 재고(상품수정) 화면이 새 JSON API로 전면 교체됨(2026-12). 표 긁기 대신 API 직접 호출.
        "stock_json":   True,
        "stock_list":   "/opener/kiosk/ipgopro.do",   # GET id=코드 → 상품 목록(no,product,quan,price,seq,exdate)
        "stock_update": "/opener/kiosk/proup.do",     # POST id=코드, JSON 배열(바뀐 상품 전체 레코드)
        "stock_delete": "/opener/kiosk/prodele.do",   # GET id,apikey,no
        "stock_add":    "/opener/kiosk/ipgost.do",    # GET id,apikey,product,quan,price
        "stock_open":   "/opener/kiosk/opendr.do",    # GET id,apikey,ac=5,ms=0 (키오스크 반영)
    },
}

DT_RE = re.compile(r"(\d{2,4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})")
MULTI_RE = re.compile(r"외\s*[1-9]")
SUFFIX_RE = re.compile(r"외\s*\d+\s*개\s*$")
UA = {"User-Agent": "Mozilla/5.0 (hanriver-local-bot)"}

# ── 재고(읽기) ─────────────────────────────────────────────
STOCK = {}          # {기계이름: [{product, qty}]}
LAST_STOCK = 0.0
STOCK_EPOCH = 0     # 프로그램이 재고를 바꿀 때마다 +1 (jobs.py) → 그 사이 읽은 옛날 재고는 버림
STOCK_EVERY = 300   # 재고 읽기 주기(초). 재고 페이지는 브라우저로 읽어서 무거워 5분 간격
MAX_PATH = os.path.join(HERE, "stock_max.json")   # 상품별 역대/설정 최대치(게이지 기준)

def load_max():
    try:
        with open(MAX_PATH, encoding="utf-8") as f: return json.load(f)
    except Exception: return _json_from_git("scraper/stock_max.json") or {}
def save_max(m):
    try:
        with open(MAX_PATH, "w", encoding="utf-8") as f: json.dump(m, f, ensure_ascii=False)
    except Exception: pass

STOCK_MAX = {}   # {"기계\x01상품": 최대수량(게이지 기준)}

# 고정 최대치 규칙: 라면1·라면2 기계는 상품별 최대가 정해져 있음
CAP_MACHINES = {"라면1", "라면2"}
CAP_SPECIAL = {"용기1": 50, "용기2": 30}   # 특정 상품
CAP_DEFAULT = 8                             # 그 외(라면류)

def fixed_max(machine, product):
    """정해진 최대치가 있으면 반환, 없으면 None(=자동 최고수량 방식)."""
    if machine in CAP_MACHINES:
        return CAP_SPECIAL.get(product, CAP_DEFAULT)
    return None

STOCK_JS = r"""
(cols) => {
  const out = [];
  document.querySelectorAll('tr').forEach(tr => {
    const cs = [...tr.querySelectorAll('td,th')];
    const val = i => { const c = cs[i]; if (!c) return ''; const inp = c.querySelector('input,select'); return ((inp ? inp.value : c.textContent) || '').trim(); };
    const name = val(cols.name);
    if (!name || name === '상품명' || !/[가-힣]/.test(name)) return;
    const q = val(cols.qty); if (!/^\d+$/.test(q)) return;
    const p = val(cols.price); const o = val(cols.order);
    out.push({ product: name, qty: parseInt(q, 10), price: /^\d+$/.test(p) ? parseInt(p, 10) : null, order: o });
  });
  return out;
}
"""

# 새 오프너(냉장/냉동) 재고 API 호출용 ── 브라우저 컨텍스트(세션/쿠키)에서 fetch
STOCK_FETCH_JS = r"""
(args) => {
  const [url, id] = args;
  return fetch(url + '?id=' + encodeURIComponent(id) + '&_=' + Date.now(),
               {headers:{'X-Requested-With':'XMLHttpRequest'}})
    .then(r => r.json()).catch(e => ({__err: String(e)}));
}
"""
STOCK_POST_JS = r"""
(args) => {
  const [url, id, body] = args;
  return fetch(url + '?id=' + encodeURIComponent(id), {
    method: 'POST', headers: {'Content-Type': 'application/json; charset=utf-8'}, body: body
  }).then(r => r.text()).then(t => ({ok: true, text: t})).catch(e => ({ok: false, text: String(e)}));
}
"""
STOCK_GET_JS = r"""
(args) => {
  const [url, params] = args;
  const qs = Object.keys(params).map(k => encodeURIComponent(k) + '=' + encodeURIComponent(params[k])).join('&');
  return fetch(url + '?' + qs, {headers: {'X-Requested-With': 'XMLHttpRequest'}})
    .then(r => r.text()).then(t => ({ok: true, text: t})).catch(e => ({ok: false, text: String(e)}));
}
"""

def _rows_from_ipgopro(res):
    """ipgopro.do JSON → [{product, qty, price, order, no}] (게이지/표시용)."""
    out = []
    if not isinstance(res, list): return out
    for r in res:
        if not isinstance(r, dict): continue
        name = (r.get("product") or "").strip()
        if not name: continue
        try: qty = int(re.sub(r"\D", "", str(r.get("quan") or "0")) or "0")
        except Exception: qty = 0
        try: price = int(re.sub(r"\D", "", str(r.get("price") or "0")) or "0")
        except Exception: price = None
        out.append({"product": name, "qty": qty, "price": price,
                    "order": str(r.get("seq") or ""), "no": str(r.get("no") or "")})
    return out


def read_all_stock():
    """각 기계의 재고(상품·수량·가격)를 읽는다(읽기 전용).
    벤딩페이(라면)=편집 페이지 표를 읽고, 오프너(냉장/냉동)=새 JSON API로 읽는다."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None
    out = {}
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_context(ignore_https_errors=True).new_page()
        try:
            for name, code, plat_key in MACHINES:
                plat = PLATFORMS[plat_key]
                try:
                    pg.goto(plat["machine"].format(code=code), wait_until="networkidle", timeout=45000)
                    pg.wait_for_timeout(600)
                    if plat.get("stock_json"):
                        store = pg.evaluate("() => localStorage.getItem('Store_Nm')") or code
                        res = pg.evaluate(STOCK_FETCH_JS, [plat["stock_list"], store])
                        rows = _rows_from_ipgopro(res)
                        if not rows:                       # 한 번 비면 잠깐 뒤 재시도
                            pg.wait_for_timeout(1000)
                            rows = _rows_from_ipgopro(pg.evaluate(STOCK_FETCH_JS, [plat["stock_list"], store]))
                        out[name] = rows
                    else:
                        pg.goto(plat["stock"], wait_until="networkidle", timeout=45000)
                        pg.wait_for_timeout(800)
                        out[name] = pg.evaluate(STOCK_JS, EDIT[plat_key]["cols"])
                except Exception as e:
                    log(f"[{name}] 재고 읽기 실패: {e}")
        finally:
            b.close()
    return out


def log(*a): print(datetime.now(KST).strftime("%H:%M:%S"), *a, flush=True)


# ── 재고 쓰기(수정·삭제·추가) ─────────────────────────────
# 각 플랫폼의 편집 페이지와 열(입력칸) 위치
EDIT = {
    "vendingpay": {
        "edit_url": "https://vendingpay.kr/dongseo/tech/app/ipgo.do",
        "cols": {"order": 0, "name": 1, "qty": 2, "price": 3},
        "add_url": "https://vendingpay.kr/dongseo/tech/app/ipgo.do",
        "add_cols": {"order": 0, "name": 1, "qty": 2, "price": 3},
        "add_btn": "입고",
    },
    "bangsopener": {
        "edit_url": "http://bangsopener.co.kr/opener/kiosk/appadmin/proup.do",
        "cols": {"order": 0, "name": 1, "qty": 2, "price": 4},   # 유통기한이 3번
        "add_url": "http://bangsopener.co.kr/opener/kiosk/appadmin/ipgo.do",
        "add_cols": {"name": 0, "qty": 1, "price": 2},
        "add_btn": "저장",
    },
}

# 한 행을 찾아(이름 또는 추가버튼 기준) 입력칸을 채우고 버튼을 누른다.
JS_CONFIRM_YES = r"""
() => {
  const btns = [...document.querySelectorAll('button,a,input[type=button],input[type=submit],[onclick]')];
  const yes = btns.filter(b => { const t=(b.textContent||b.value||'').trim(); return t==='예'||t==='확인'; });
  for (let i = yes.length - 1; i >= 0; i--) {
    const b = yes[i], r = b.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) { b.click(); return true; }
  }
  return false;
}
"""

JS_FIND_ROW = r"""
(a) => {
  const rows = [...document.querySelectorAll('tr')];
  for (let i = 0; i < rows.length; i++) {
    const ins = rows[i].querySelectorAll('input');
    if (a.findBy === 'name') {
      if (ins.length > a.nameIdx && (ins[a.nameIdx].value||'').trim() === a.oldName) return i;
    } else {
      const b = [...rows[i].querySelectorAll('button,a,[onclick]')].find(x=>(x.textContent||'').trim().indexOf(a.btnText)>=0);
      if (b && ins.length >= a.minInputs) return i;
    }
  }
  return -1;
}
"""


def _sets_for_update(cols, ch):
    s = [{"idx": cols["name"], "val": ch["name"]},
         {"idx": cols["qty"], "val": int(ch["qty"])},
         {"idx": cols["price"], "val": int(ch["price"])}]
    if "order" in cols and ch.get("order") not in (None, ""):
        s.append({"idx": cols["order"], "val": ch["order"]})
    return s

def _sets_for_add(add_cols, ch):
    s = [{"idx": add_cols["name"], "val": ch["name"]},
         {"idx": add_cols["qty"], "val": int(ch["qty"])},
         {"idx": add_cols["price"], "val": int(ch["price"])}]
    if "order" in add_cols and ch.get("order") not in (None, ""):
        s.append({"idx": add_cols["order"], "val": ch["order"]})
    return s


def _write_stock_json(machine, code, plat, changes):
    """오프너(냉장/냉동) 새 재고 API로 수정/삭제/추가.
    수정=proup.do(JSON POST, apikey 불필요), 삭제=prodele.do, 추가=ipgost.do(둘 다 apikey 필요).
    changes: [{action:'update'|'delete'|'add', oldName, order, name, qty, price}]"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return [{"action": c.get("action"), "name": c.get("name"), "ok": False, "msg": "Playwright 없음"} for c in changes]

    def _raw(res): return res if isinstance(res, list) else []

    results = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_context(ignore_https_errors=True).new_page()
        try:
            pg.goto(plat["machine"].format(code=code), wait_until="networkidle", timeout=45000)
            pg.wait_for_timeout(500)
            store = pg.evaluate("() => localStorage.getItem('Store_Nm')") or code
            apikey = pg.evaluate("() => localStorage.getItem('apikey')") or ""

            def cur_map():
                m = {}
                for r in _raw(pg.evaluate(STOCK_FETCH_JS, [plat["stock_list"], store])):
                    if isinstance(r, dict):
                        m[(r.get("product") or "").strip()] = r
                return m

            byname = cur_map()
            updates = []   # (표시이름, 전체레코드)
            for ch in changes:
                act = ch.get("action")
                key = (ch.get("oldName") or ch.get("name") or "").strip()
                rec = byname.get(key)
                if act == "delete":
                    if not rec:
                        results.append({"action": act, "name": ch.get("oldName"), "ok": False, "msg": "상품 없음"}); continue
                    r = pg.evaluate(STOCK_GET_JS, [plat["stock_delete"],
                                                   {"id": store, "apikey": apikey, "no": rec.get("no")}])
                    txt = (r or {}).get("text", "") or ""
                    ok = bool((r or {}).get("ok")) and ("권한" not in txt)
                    results.append({"action": act, "name": ch.get("oldName"), "ok": ok,
                                    "msg": "삭제됨" if ok else f"실패({(txt[:20] or '권한/apikey')})"})
                elif act == "add":
                    r = pg.evaluate(STOCK_GET_JS, [plat["stock_add"],
                                                   {"id": store, "apikey": apikey, "product": ch.get("name"),
                                                    "quan": str(int(ch.get("qty") or 0)), "price": str(int(ch.get("price") or 0))}])
                    txt = (r or {}).get("text", "") or ""
                    ok = bool((r or {}).get("ok")) and ("권한" not in txt) and ("실패" not in txt)
                    results.append({"action": act, "name": ch.get("name"), "ok": ok,
                                    "msg": "추가됨" if ok else f"실패({(txt[:20] or '권한/apikey')})"})
                else:  # update (수량·가격·상품명·순서)
                    if not rec:
                        results.append({"action": act, "name": ch.get("name"), "ok": False, "msg": "상품 없음"}); continue
                    try:
                        seq = int(ch["order"]) if str(ch.get("order") or "").strip() else int(re.sub(r"\D", "", str(rec.get("seq") or "0")) or "0")
                    except Exception:
                        seq = 0
                    full = {"no": rec.get("no"), "seq": seq,
                            "product": ch.get("name") or rec.get("product"),
                            "quan": str(int(ch.get("qty") or 0)),
                            "exdate": rec.get("exdate") or "없음",
                            "price": int(ch.get("price") or 0)}
                    updates.append((full["product"], full))

            if updates:
                body = json.dumps([f for _, f in updates], ensure_ascii=False)
                r = pg.evaluate(STOCK_POST_JS, [plat["stock_update"], store, body])
                txt = (r or {}).get("text", "") or ""
                posted = bool((r or {}).get("ok")) and ("권한" not in txt)
                pg.wait_for_timeout(600)
                after = cur_map()
                for nm, full in updates:
                    rec2 = after.get((nm or "").strip())
                    ok = posted and rec2 is not None and str(rec2.get("quan")) == str(full["quan"])
                    results.append({"action": "update", "name": nm, "ok": ok,
                                    "msg": "반영됨" if ok else f"실패({(txt[:20] or '확인불가')})"})
                # 키오스크 화면 반영(apikey 없으면 실패할 수 있으나 DB 저장은 이미 끝남)
                try:
                    pg.evaluate(STOCK_GET_JS, [plat["stock_open"],
                                               {"id": store, "apikey": apikey, "ac": "5", "ms": "0"}])
                except Exception:
                    pass
        finally:
            b.close()
    return results


def write_stock(machine, changes):
    """changes: [{action:'update'|'delete'|'add', oldName, order,name,qty,price}]
    실제 편집 페이지에서 행을 찾아 수정/삭제/추가한다. 마지막에 다시 읽어 확인."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return [{"action": c.get("action"), "name": c.get("name"), "ok": False, "msg": "Playwright 없음"} for c in changes]
    minfo = {name: (code, plat_key) for name, code, plat_key in MACHINES}
    if machine not in minfo:
        return [{"action": c.get("action"), "name": c.get("name"), "ok": False, "msg": "기계 없음"} for c in changes]
    code, plat_key = minfo[machine]; plat = PLATFORMS[plat_key]; ed = EDIT[plat_key]
    if plat.get("stock_json"):                     # 오프너(냉장/냉동) = 새 JSON API 방식
        res = _write_stock_json(machine, code, plat, changes)
        LAST_STOCK_RESET()
        return res
    ops = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        pg = b.new_context(ignore_https_errors=True).new_page()
        pg.on("dialog", lambda d: d.accept())
        try:
            pg.goto(plat["machine"].format(code=code), wait_until="networkidle", timeout=45000)
            pg.wait_for_timeout(500)
            for ch in changes:
                act = ch.get("action")
                try:
                    if act == "add":
                        target_url = ed["add_url"]
                        find = {"findBy": "addbtn", "btnText": ed["add_btn"], "minInputs": len(ed["add_cols"])}
                        sets = _sets_for_add(ed["add_cols"], ch); btn = ed["add_btn"]
                    elif act == "delete":
                        target_url = ed["edit_url"]
                        find = {"findBy": "name", "nameIdx": ed["cols"]["name"], "oldName": ch["oldName"]}
                        sets = []; btn = "삭제"
                    else:
                        target_url = ed["edit_url"]
                        find = {"findBy": "name", "nameIdx": ed["cols"]["name"], "oldName": ch.get("oldName", ch["name"])}
                        sets = _sets_for_update(ed["cols"], ch); btn = "수정"

                    done = False
                    for attempt in range(2):   # 밀리면 한 번 재시도
                        pg.goto(target_url, wait_until="networkidle", timeout=45000)
                        try: pg.wait_for_function("document.querySelectorAll('input').length > 3", timeout=8000)
                        except Exception: pass
                        pg.wait_for_timeout(700)
                        idx = pg.evaluate(JS_FIND_ROW, find)
                        if idx < 0:
                            pg.wait_for_timeout(1000); continue
                        row = pg.locator("tr").nth(idx)
                        for s in sets:
                            inp = row.locator("input").nth(s["idx"]); inp.click(); inp.fill(str(s["val"]))
                        row.get_by_text(btn, exact=False).first.click()
                        pg.wait_for_timeout(800)
                        try: pg.evaluate(JS_CONFIRM_YES)                    # '예' 팝업 승인
                        except Exception: pass
                        # 저장 반영(새로고침/ajax)이 끝날 때까지 대기 → 다음 항목과 충돌 방지
                        try: pg.wait_for_load_state("networkidle", timeout=15000)
                        except Exception: pass
                        pg.wait_for_timeout(1500)
                        done = True; break
                    ops.append((ch, done))
                    if not done: log(f"[{machine}] {act} 행 못 찾음: {ch.get('name') or ch.get('oldName')}")
                except Exception as e:
                    ops.append((ch, False)); log(f"[{machine}] {act} 오류: {e}")
            try:
                pg.goto(ed["edit_url"], wait_until="networkidle", timeout=45000)
                try: pg.wait_for_function("document.querySelectorAll('input').length > 3", timeout=8000)
                except Exception: pass
                pg.wait_for_timeout(1200)
                rows_read = pg.evaluate(STOCK_JS, ed["cols"])
                if not rows_read:
                    pg.wait_for_timeout(1500); rows_read = pg.evaluate(STOCK_JS, ed["cols"])
                cur = {(r["product"] or "").strip(): r for r in rows_read}
            except Exception:
                cur = {}
        finally:
            b.close()

    results = []
    for ch, clicked in ops:
        act = ch.get("action"); nm = ch.get("name") or ch.get("oldName")
        if not clicked:
            results.append({"action": act, "name": nm, "ok": False, "msg": "행/버튼 못 찾음"}); continue
        row = cur.get((ch.get("name") or "").strip())
        if act == "delete":
            ok = (ch["oldName"].strip() not in cur)
            results.append({"action": act, "name": ch["oldName"], "ok": ok, "msg": "삭제됨" if ok else "실패(아직 남음)"})
        else:
            ok = row is not None and str(row.get("qty")) == str(ch["qty"])
            results.append({"action": act, "name": nm, "ok": ok,
                            "msg": ("추가됨" if act == "add" else "반영됨") if ok else f"실패(현재 {row.get('qty') if row else '없음'})"})
    # 저장 뒤 재고 다시 읽어서 폰에도 반영되게
    LAST_STOCK_RESET()
    return results


def LAST_STOCK_RESET():
    global LAST_STOCK
    LAST_STOCK = 0.0
def clean_name(s): return SUFFIX_RE.sub("", (s or "").strip()).strip() or "(상품)"
def to_int(v):
    d = re.sub(r"\D", "", str(v or "")); return int(d) if d else 0
def norm_dt(v):
    m = DT_RE.search(str(v or ""))
    if not m: return None
    y, mo, d, hh, mm = m.groups()
    if len(y) == 2: y = "20" + y
    return f"{y}-{int(mo):02d}-{int(d):02d}T{int(hh):02d}:{mm}"
def recent_months(n):
    out = []; t = datetime.now(KST); y, m = t.year, t.month
    for _ in range(n):
        out.append((y, m)); m -= 1
        if m == 0: m = 12; y -= 1
    return out
_SSL_FALLBACK = False   # 벤딩페이 인증서 체인 깨짐 → 검증 끄고 재시도한 적 있음(1회만 알림)

def fetch_list(plat, code, y, m):
    global _SSL_FALLBACK
    params = plat["params"](code, y, m)
    try:
        r = requests.get(plat["list"], params=params, headers=UA, timeout=25)
    except requests.exceptions.SSLError:
        # 사이트가 중간 인증서를 빠뜨리고 보냄(브라우저는 자동 보완, 파이썬은 실패).
        # 읽기 전용 조회라 인증서 검증을 끄고 한 번 더 시도한다.
        if not _SSL_FALLBACK:
            log("⚠ 벤딩페이 SSL 인증서 체인 문제 감지 → 검증 생략하고 수집 계속 (사이트 쪽 변경)")
            _SSL_FALLBACK = True
        try:
            requests.packages.urllib3.disable_warnings()
        except Exception:
            pass
        r = requests.get(plat["list"], params=params, headers=UA, timeout=25, verify=False)
    r.raise_for_status(); j = r.json()
    if isinstance(j, dict):
        for k in ("list", "data", "rows"):
            if isinstance(j.get(k), list): return j[k]
        return []
    return j if isinstance(j, list) else []


def load_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f: return json.load(f)
    except Exception: return {}
def save_cache(c):
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f: json.dump(c, f, ensure_ascii=False)
    except Exception as e: log("캐시 저장 실패:", e)


_HDR_NAMES = {"품명", "상품명", "상품", "수량", "금액", "합계", "소계", "총액",
              "할인", "결제금액", "공급가액", "부가세", "단가", "판매금액"}

def parse_detail(html):
    """영수증 상세 표에서 품목을 뽑는다. 열 순서가 달라도(name/qty/amount,
    name/amount, name/qty/단가/합계 등) 견디도록 숫자 셀을 해석한다."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser"); items = []
    for tr in soup.select("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) < 2: continue
        name = cells[0].strip()
        if not name or name in _HDR_NAMES: continue
        if any(k in name for k in ("합계", "소계", "총액", "할인")): continue
        nums = []
        for c in cells[1:]:
            cc = c.replace(",", "").replace("원", "").strip()
            if re.fullmatch(r"-?\d+", cc): nums.append(int(cc))
        if not nums: continue
        if len(nums) == 1:
            qty, amount = 1, nums[0]
        else:
            amount = max(nums)                                   # 합계 금액 = 가장 큰 수
            small = [n for n in nums if 0 < n < 100 and n != amount]
            qty = small[0] if small else 1                       # 수량 = 100 미만의 작은 수
        if amount <= 0: continue
        items.append({"product": name, "qty": qty, "amount": amount})
    return items


def parse_json_detail(res):
    """store_name.do 응답(JSON 배열)에서 품목을 뽑는다.
    res[0]=가게정보, res[1:]=품목({product, quan, price(단가)})."""
    items = []
    if not isinstance(res, list):
        return items
    for row in res[1:]:
        if not isinstance(row, dict):
            continue
        prod = str(row.get("product", "")).strip()
        try:
            quan = int(row.get("quan") or 1)
            price = int(re.sub(r"[^\d-]", "", str(row.get("price", "0"))) or "0")
        except Exception:
            continue
        if not prod or quan <= 0:
            continue
        amount = price * quan                         # 줄 합계 = 단가 × 수량
        if amount <= 0:
            continue
        items.append({"product": prod, "qty": quan, "amount": amount})
    return items


MAX_DETAIL_PER_CYCLE = 60   # 한 주기에 새로 여는 영수증 상세 최대 건수(첫 실행 폭주 방지)
PARSE_VER = 3               # 상세 파서 버전. 올리면 '미해결(None)' 주문만 자동 재조회.
_DEBUG_DUMPS = 0            # 파싱 실패 영수증 HTML 저장 횟수(진단용, 최대 3개)

def resolve_bundles(need):
    """need: {(platform,code): [oid,...]}. 새 주문만 영수증 상세를 열어 품목을 캐시에 저장."""
    global _DEBUG_DUMPS
    cache = load_cache()
    # 파서 버전이 바뀌면, 예전에 못 나눈(None) 주문만 지워서 다시 시도. 잘 나뉜 건 그대로 보존.
    if cache.get("_ver") != PARSE_VER:
        for k in [k for k, v in cache.items() if k != "_ver" and v is None]:
            cache.pop(k, None)
        cache["_ver"] = PARSE_VER; save_cache(cache)
    # 최근 거래부터 먼저 상세를 확인(오늘/어제 내역이 바로 갈라지도록). 중복 제거.
    todo = {}
    for k, v in need.items():
        seen = set(); lst = []
        for oid, when in sorted(v, key=lambda x: x[1] or "", reverse=True):
            if not oid or oid in cache or oid in seen: continue
            seen.add(oid); lst.append(oid)
        if lst: todo[k] = lst
    if not todo: return cache
    remaining = sum(len(v) for v in todo.values())
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        log("Playwright 없음 → 묶음거래는 대표상품으로 처리 (설치하면 정확해짐)")
        for k, ids in todo.items():
            for o in ids: cache[o] = None   # None = 미해결(대표상품 사용)
        save_cache(cache); return cache

    budget = MAX_DETAIL_PER_CYCLE
    ok_cnt = fail_cnt = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(ignore_https_errors=True).new_page()
        try:
            for (plat_key, code), ids in todo.items():
                if budget <= 0: break
                plat = PLATFORMS[plat_key]
                try:
                    page.goto(plat["machine"].format(code=code), wait_until="networkidle", timeout=45000)
                except Exception as e:
                    log("기계 열기 실패", code, e)

                # ── 방식 A: 원본 JSON API 직접 호출(오프너 냉장/냉동) ──
                if plat.get("detail_json"):
                    # 가게 식별자(Store_Nm). 기계 페이지가 localStorage에 넣어둠. 없으면 코드로 대체.
                    try:
                        store = page.evaluate("() => localStorage.getItem('Store_Nm')") or code
                    except Exception:
                        store = code
                    dpath = plat["detail_path"]
                    for oid in ids:
                        if budget <= 0: break
                        budget -= 1
                        try:
                            # 한 번 실패하면 잠깐 쉬고 다시 시도(일시적 응답 지연 자동 복구).
                            res = page.evaluate(
                                """async (a) => {
                                    const [path, store, oid] = a;
                                    let last = null;
                                    for (let k = 0; k < 2; k++) {
                                        try {
                                            const u = path + '?id=' + encodeURIComponent(store)
                                                      + '&ordern=' + encodeURIComponent(oid);
                                            const r = await fetch(u, {headers:{'X-Requested-With':'XMLHttpRequest'}});
                                            if (r.ok) {
                                                const j = await r.json();
                                                if (Array.isArray(j) && j.length > 1) return j;
                                                last = j;
                                            } else { last = {__err: r.status}; }
                                        } catch (e) { last = {__err: String(e)}; }
                                        await new Promise(res => setTimeout(res, 400));
                                    }
                                    return last;
                                }""",
                                [dpath, store, oid])
                            items = parse_json_detail(res)
                            if items:
                                cache[oid] = items; ok_cnt += 1
                            else:
                                # 상품 항목이 없는 주문(옛날/취소/환불) → 대표상품으로 처리(합계는 정상).
                                # 응답에 로그인 정보가 섞여 오므로 파일로 저장하지 않는다.
                                cache[oid] = None; fail_cnt += 1
                        except Exception as e:
                            log("상세 실패", oid, e); cache[oid] = None; fail_cnt += 1
                    continue

                # ── 방식 B: 영수증 화면을 열어 표를 읽음(벤딩페이 라면) ──
                for oid in ids:
                    if budget <= 0: break
                    budget -= 1
                    try:
                        page.goto(plat["receipt"], wait_until="networkidle", timeout=45000)
                        page.wait_for_function("typeof receipt === 'function'", timeout=8000)
                        page.evaluate(f"receipt('{oid}')")
                        page.wait_for_url("**/receipt.do", timeout=15000)
                        try:
                            page.wait_for_selector("#rece table tbody tr, table tbody tr", timeout=8000)
                        except Exception:
                            pass
                        page.wait_for_timeout(200)
                        html = page.content()
                        items = parse_detail(html)
                        if items:
                            cache[oid] = items; ok_cnt += 1
                        else:
                            cache[oid] = None; fail_cnt += 1
                            # 처음 몇 건은 원본 HTML을 남겨 레이아웃을 확인할 수 있게 함
                            if _DEBUG_DUMPS < 3:
                                try:
                                    dp = os.path.join(HERE, f"receipt_debug_{oid}.html")
                                    with open(dp, "w", encoding="utf-8") as f: f.write(html)
                                    _DEBUG_DUMPS += 1
                                    log(f"  상세 파싱 0건 → 원본 저장: {os.path.basename(dp)}")
                                except Exception: pass
                    except Exception as e:
                        log("상세 실패", oid, e); cache[oid] = None; fail_cnt += 1
        finally:
            browser.close()
    if ok_cnt or fail_cnt:
        left = max(0, remaining - ok_cnt - fail_cnt)
        log(f"영수증 상세 {ok_cnt}건 확인" + (f", 상세없음 {fail_cnt}건" if fail_cnt else "")
            + (f", {left}건 다음 주기에 계속" if left else ""))
    save_cache(cache); return cache


def build():
    months = recent_months(MONTHS_BACK)
    rows_by_machine = []   # (name, [row,...])
    need = {}
    for name, code, plat_key in MACHINES:
        plat = PLATFORMS[plat_key]; rows = []
        for (y, m) in months:
            try: data = fetch_list(plat, code, y, m)
            except Exception as e: log(f"목록 실패 {name} {y}-{m:02d}:", e); continue
            for row in data:
                if "취소" in str(row.get("stat", "")) or "실패" in str(row.get("stat", "")): continue
                praw = str(row.get(plat["f_product"], "")).strip()
                when = norm_dt(row.get(plat["f_dt"]))
                if not when: continue
                oid = str(row.get(plat["f_id"], "")).strip()
                amt = to_int(row.get(plat["f_amount"]))
                # 묶음 판정: vendingpay는 "외N개" 표시로, bangsopener는 표시가 없어져서
                # 주문마다 영수증 상세를 열어 확인(always_detail).
                bundle = bool(plat.get("always_detail")) or bool(MULTI_RE.search(praw))
                rows.append({"praw": praw, "when": when, "oid": oid, "amt": amt, "bundle": bundle})
                if bundle and oid:
                    need.setdefault((plat_key, code), []).append((oid, when))
        rows_by_machine.append((name, rows))

    cache = resolve_bundles(need)

    tx = []
    for name, rows in rows_by_machine:
        for r in rows:
            if r["bundle"] and r["oid"] and cache.get(r["oid"]):
                for it in cache[r["oid"]]:
                    q = max(1, it["qty"]); unit = it["amount"] // q; rem = it["amount"] - unit * q
                    for k in range(q):
                        tx.append({"machine": name, "product": it["product"],
                                   "amount": unit + (rem if k == 0 else 0), "datetime": r["when"]})
            else:
                tx.append({"machine": name, "product": clean_name(r["praw"]),
                           "amount": r["amt"], "datetime": r["when"]})
    tx.sort(key=lambda t: t["datetime"], reverse=True)

    # 내역(거래 원본)은 최근 7일치만 유지 (그 이전은 요약 백업으로만 남음)
    cutoff = (datetime.now(KST) - timedelta(days=6)).strftime("%Y-%m-%d")
    tx_today = [t for t in tx if t["datetime"][:10] >= cutoff]

    # 날짜별 매출 요약 누적 (기계별 c=건수 v=금액, p=상품별) — 영구 백업
    newdays = {}
    for t in tx:
        d = t["datetime"][:10]; m = t["machine"]; pr = t["product"]; v = t["amount"]
        dd = newdays.setdefault(d, {})
        mm = dd.setdefault(m, {"c": 0, "v": 0, "p": {}})
        mm["c"] += 1; mm["v"] += v
        pp = mm["p"].setdefault(pr, {"c": 0, "v": 0}); pp["c"] += 1; pp["v"] += v
    prev = current_data() or {}
    daily = dict(prev.get("daily") or {})
    for d, val in newdays.items():   # 최근 3개월치는 새로 덮어씀, 그 이전 날은 그대로 보존
        daily[d] = val

    # 재고 갱신
    global STOCK, LAST_STOCK, STOCK_MAX
    if time.time() - LAST_STOCK >= STOCK_EVERY:
        try:
            ep = STOCK_EPOCH
            s = read_all_stock()
            if s is not None and STOCK_EPOCH != ep:
                log("재고 읽는 중에 수정이 있어서 이번 읽기는 버림 (다음에 다시 읽음)")
                LAST_STOCK = time.time() - STOCK_EVERY + 60
                s = None
            if s is not None:
                for mname, items in s.items():
                    for it in items:
                        cap = fixed_max(mname, it["product"])
                        if cap is not None:
                            it["max"] = cap                     # 정해진 최대치
                        else:
                            k = mname + "\x01" + it["product"]
                            STOCK_MAX[k] = max(STOCK_MAX.get(k, 0), it["qty"])  # 역대 최고
                            it["max"] = STOCK_MAX[k]
                STOCK = s; LAST_STOCK = time.time(); save_max(STOCK_MAX)
                log("재고 갱신")
        except Exception as e:
            log("재고 갱신 실패:", e)

    return tx_today, daily


def current_data():
    """지금 data.json. 파일이 깨졌으면(깃 충돌 표시 등) 마지막 정상 커밋 값 → 옛날 매출 백업이 사라지지 않게."""
    try:
        with open(DATA_PATH, encoding="utf-8") as f: return json.load(f)
    except Exception: return _json_from_git("docs/data.json")


def _json_from_git(path):
    for ref in ("HEAD", "origin/main"):
        try: return json.loads(git("show", f"{ref}:{path}").stdout)
        except Exception: pass
    return None


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True,
                          encoding="utf-8", errors="replace")


# 봇이 스스로 고쳐 쓰는 파일들. 깃에서 부딪혀도 이 노트북 값을 쓰면 된다.
BOT_FILES = ("docs/data.json", "scraper/stock_max.json", "scraper/error.log")
PUSH_PENDING = True    # 아직 깃허브에 못 올린 내용이 있을 수 있음(시작할 때 한 번은 확인)


def _unmerged():
    return [x for x in (git("-c", "core.quotepath=off", "diff", "--name-only", "--diff-filter=U").stdout or "").splitlines() if x]


def _git_unstick():
    """깃이 꼬여서 멈춘 상태(rebase/merge 중, 충돌 남은 파일, 오래된 잠금 파일)를 풀어 줌
    → 매출이 조용히 안 올라가는 일 방지."""
    gd = os.path.join(REPO, ".git")
    try:
        lk = os.path.join(gd, "index.lock")
        if os.path.exists(lk) and time.time() - os.path.getmtime(lk) > 600:
            os.remove(lk); log("오래된 git 잠금 파일 지움")
        if os.path.isdir(os.path.join(gd, "rebase-merge")) or os.path.isdir(os.path.join(gd, "rebase-apply")):
            git("rebase", "--abort"); log("멈춰 있던 git rebase 를 되돌림")
        if os.path.exists(os.path.join(gd, "MERGE_HEAD")):
            git("merge", "--abort"); log("멈춰 있던 git merge 를 되돌림")
        for path in _unmerged():
            full = os.path.join(REPO, *path.split("/"))
            try:
                with open(full, "rb") as f: body = f.read()
            except OSError: body = None
            git("reset", "-q", "--", path)              # 충돌 표시만 해제 (파일 내용은 그대로)
            if body is None or b"<<<<<<< " in body:     # 내용까지 섞였으면 정상본으로
                if body is not None and path not in BOT_FILES:
                    bd = os.path.join(gd, "conflict-backup"); os.makedirs(bd, exist_ok=True)
                    with open(os.path.join(bd, time.strftime("%Y%m%d_%H%M%S_") + os.path.basename(path)), "wb") as f: f.write(body)
                git("checkout", "HEAD", "--", path)
                if path == "scraper/stock_max.json" and STOCK_MAX: save_max(STOCK_MAX)
            log("깃 충돌 정리:", path)
    except Exception as e:
        log("git 상태 정리 실패:", e)


def _pull():
    """깃허브의 새 내용을 받는다. 봇이 계속 바꾸는 파일은 잠깐 치워 뒀다가 되돌려서 충돌이 안 나게."""
    keep = {}
    for path in BOT_FILES[1:]:
        full = os.path.join(REPO, *path.split("/"))
        if git("diff", "--quiet", "--", path).returncode == 1 and os.path.exists(full):
            with open(full, "rb") as f: keep[full] = f.read()
            git("checkout", "--", path)
    try:
        # theirs = 지금 올리려는 봇 커밋
        pl = git("pull", "--rebase", "-X", "theirs", "--autostash")
        _git_unstick()
    finally:
        for full, body in keep.items():
            with open(full, "wb") as f: f.write(body)
    if pl.returncode != 0:
        log("pull 실패:", ((pl.stderr or "") or (pl.stdout or "")).strip()[:300])
    return pl.returncode == 0


def push_if_changed(tx, daily):
    global PUSH_PENDING
    _git_unstick()     # 파일 쓰기 전에 (되돌리기가 새로 쓴 data.json 을 덮지 않게)
    prev = current_data()
    same = bool(prev and prev.get("transactions") == tx and prev.get("stock") == STOCK and prev.get("daily") == daily)
    if same and not PUSH_PENDING:
        return False  # 매출·재고·백업 모두 변화 없음 → 커밋 안 함
    data = prev if same else {
        "generated_at": datetime.now(KST).isoformat(timespec="minutes"),
        "machines": [m[0] for m in MACHINES], "transactions": tx, "stock": STOCK, "daily": daily}
    PUSH_PENDING = True
    for _ in range(2):
        # pull 뒤에도 다시 씀 → 깃이 두 버전을 섞어 놓는 일이 없게
        with open(DATA_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        git("add", "docs/data.json")
        c = git("commit", "-m", "매출/재고 갱신 [skip ci]", "--", "docs/data.json")
        out = (c.stdout or "") + (c.stderr or "")
        if c.returncode != 0 and git("diff", "HEAD", "--quiet", "--", "docs/data.json").returncode != 0:
            log("commit 실패 → 다음 주기에 다시:", out.strip()[:300]); return False
        pr = git("push")
        if pr.returncode == 0:
            PUSH_PENDING = False
            return not same or "Everything up-to-date" not in (pr.stderr or "")
        if not _pull(): break      # 깃허브에 새 내용이 있으면 받고 한 번 더
    log("push 실패 → 다음 주기에 다시:", ((pr.stderr or "") or (pr.stdout or "")).strip()[:300])
    return False


STOCK_MAX = load_max()   # GUI 로 켜도 저장된 최대치를 이어서 씀 (전에는 켤 때마다 초기화됐음)


def main():
    global STOCK_MAX
    STOCK_MAX = load_max()
    log(f"봇 시작 — {INTERVAL}초마다 수집 (Ctrl+C로 종료). 저장소: {REPO}")
    try:    # '한강라면 관리' 프로그램이 보낸 재고 작업 받기 (15초마다)
        import jobs
        jobs.start(sys.modules[__name__], log)
    except Exception as e:
        log("재고 작업 받기 시작 실패:", e)
    while True:
        t0 = time.time()
        try:
            tx, daily = build()
            changed = push_if_changed(tx, daily)
            log(f"오늘 거래 {len(tx)}건" + (" · 갱신 push" if changed else " · 변화 없음"))
        except Exception as e:
            log("사이클 오류:", e)
        time.sleep(max(1, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
