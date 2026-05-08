from flask import Flask, request, jsonify, render_template_string
import requests
import zipfile
import io
import xml.etree.ElementTree as ET
import threading
import os

app = Flask(__name__)
DART_BASE = "https://opendart.fss.or.kr/api"

_corp_cache = {}
_cache_lock = threading.Lock()

YEARS = ["2025", "2024", "2023", "2022", "2021"]

REPORT_CODES = {
    "사업보고서":  "11011",
    "반기보고서":  "11012",
    "1분기보고서": "11013",
    "3분기보고서": "11014",
}

FINANCIAL_ITEMS = [
    ("매출액",     ["매출액", "수익(매출액)", "영업수익", "매출"]),
    ("영업이익",   ["영업이익", "영업이익(손실)", "영업손익"]),
    ("당기순이익", ["당기순이익", "당기순이익(손실)", "분기순이익", "반기순이익", "당기순손익"]),
    ("자산총계",   ["자산총계"]),
    ("부채총계",   ["부채총계"]),
    ("자본총계",   ["자본총계", "자본합계"]),
]


def load_corp_codes(api_key):
    with _cache_lock:
        if api_key in _corp_cache:
            return _corp_cache[api_key], None
        try:
            resp = requests.get(f"{DART_BASE}/corpCode.xml", params={"crtfc_key": api_key}, timeout=30)
        except requests.Timeout:
            return None, "DART 서버 응답 시간이 초과되었습니다."
        except requests.ConnectionError:
            return None, "DART 서버에 연결할 수 없습니다. 네트워크를 확인해 주세요."
        except Exception as e:
            return None, f"네트워크 오류: {e}"

        if resp.status_code != 200:
            return None, f"API 서버 오류 (HTTP {resp.status_code})"

        try:
            cache = {}
            with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
                with z.open("CORPCODE.xml") as f:
                    tree = ET.parse(f)
            for corp in tree.getroot().findall("list"):
                name = (corp.findtext("corp_name") or "").strip()
                code = (corp.findtext("corp_code") or "").strip()
                stock_code = (corp.findtext("stock_code") or "").strip()
                if name and code:
                    cache.setdefault(name, []).append(
                        {"corp_code": code, "corp_name": name, "stock_code": stock_code}
                    )
            _corp_cache[api_key] = cache
            return cache, None
        except zipfile.BadZipFile:
            try:
                msg = resp.json().get("message", "유효하지 않은 API 키입니다.")
                return None, f"API 키 오류: {msg}"
            except Exception:
                return None, "유효하지 않은 응답입니다. API 키를 확인해 주세요."
        except Exception as e:
            return None, f"데이터 처리 오류: {e}"


def extract_financials(accounts):
    lookup = {}
    for acc in accounts:
        nm = (acc.get("account_nm") or "").strip()
        raw = (acc.get("thstrm_amount") or "").replace(",", "").strip()
        if nm and nm not in lookup:
            try:
                lookup[nm] = int(raw) if raw and raw not in ("-", "") else None
            except ValueError:
                lookup[nm] = None

    result = {}
    for label, names in FINANCIAL_ITEMS:
        value = None
        for name in names:
            if name in lookup:
                value = lookup[name]
                break
        if value is None:
            for nm, amt in lookup.items():
                for name in names:
                    if name in nm:
                        value = amt
                        break
                if value is not None:
                    break
        result[label] = value
    return result


# ── API 라우트 ──────────────────────────────────────────────────────

@app.route("/api/search")
def search_company():
    corp_name = (request.args.get("corp_name") or "").strip()
    api_key   = (request.args.get("api_key") or "").strip()
    if not api_key:
        return jsonify({"error": "API 키를 입력해 주세요."}), 400
    if not corp_name:
        return jsonify({"error": "회사명을 입력해 주세요."}), 400

    cache, err = load_corp_codes(api_key)
    if err:
        return jsonify({"error": err}), 400

    results = []
    for name, corps in cache.items():
        if corp_name in name:
            results.extend(corps)

    if not results:
        return jsonify({"error": f'"{corp_name}"을(를) 포함한 회사를 찾을 수 없습니다.'}), 404

    results.sort(key=lambda x: (x["corp_name"] != corp_name, not x["stock_code"]))
    return jsonify({"companies": results[:10]})


@app.route("/api/financial")
def get_financial():
    corp_code  = (request.args.get("corp_code") or "").strip()
    api_key    = (request.args.get("api_key") or "").strip()
    year       = (request.args.get("year") or "").strip()
    reprt_code = (request.args.get("reprt_code") or "11011").strip()

    if not all([corp_code, api_key, year]):
        return jsonify({"error": "필수 파라미터가 누락되었습니다."}), 400
    if reprt_code not in REPORT_CODES.values():
        return jsonify({"error": "유효하지 않은 보고서 코드입니다."}), 400

    try:
        result, fs_type_used = None, None
        for fs_div in ["CFS", "OFS"]:
            try:
                resp = requests.get(f"{DART_BASE}/fnlttSinglAcnt.json", params={
                    "crtfc_key": api_key,
                    "corp_code": corp_code,
                    "bsns_year": year,
                    "reprt_code": reprt_code,
                    "fs_div": fs_div,
                }, timeout=15)
            except requests.Timeout:
                return jsonify({"error": "요청 시간이 초과되었습니다."}), 504

            data   = resp.json()
            status = data.get("status")
            if status == "000":
                result       = extract_financials(data.get("list", []))
                fs_type_used = "연결" if fs_div == "CFS" else "별도"
                break
            elif status == "013":
                continue
            elif status == "010":
                return jsonify({"error": "API 키가 유효하지 않습니다."}), 401
            else:
                return jsonify({"error": f"API 오류: {data.get('message', '알 수 없는 오류')}"}), 400

        if result is None:
            return jsonify({"error": f"{year}년 데이터가 없습니다."}), 404

        result["fs_type"] = fs_type_used
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": f"서버 오류: {e}"}), 500


@app.route("/api/audit")
def get_audit_reports():
    """감사보고서 목록 조회 (외부감사 관련 공시, pblntf_ty=F)"""
    corp_code = (request.args.get("corp_code") or "").strip()
    api_key   = (request.args.get("api_key") or "").strip()
    if not all([corp_code, api_key]):
        return jsonify({"error": "필수 파라미터가 누락되었습니다."}), 400

    try:
        resp = requests.get(f"{DART_BASE}/list.json", params={
            "crtfc_key":  api_key,
            "corp_code":  corp_code,
            "bgn_de":     "20200101",
            "end_de":     "20261231",
            "pblntf_ty":  "F",        # 외부감사 관련
            "page_count": 40,
            "page_no":    1,
        }, timeout=15)
        data   = resp.json()
        status = data.get("status")

        if status == "013":
            return jsonify({"reports": []})
        if status == "010":
            return jsonify({"error": "API 키가 유효하지 않습니다."}), 401
        if status != "000":
            return jsonify({"error": f"API 오류: {data.get('message', '알 수 없는 오류')}"}), 400

        reports = []
        for item in data.get("list", []):
            nm = item.get("report_nm", "")
            if "감사보고서" in nm:
                reports.append({
                    "rcept_no":   item.get("rcept_no", ""),
                    "report_nm":  nm,
                    "rcept_dt":   item.get("rcept_dt", ""),
                    "flr_nm":     item.get("flr_nm", ""),
                })

        reports.sort(key=lambda x: x["rcept_dt"], reverse=True)
        return jsonify({"reports": reports})
    except requests.Timeout:
        return jsonify({"error": "요청 시간이 초과되었습니다."}), 504
    except Exception as e:
        return jsonify({"error": f"서버 오류: {e}"}), 500


# ── HTML ────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>DART 재무제표 조회</title>
<style>
  :root {
    --primary: #2563eb; --primary-dark: #1d4ed8;
    --bg: #f8fafc; --card: #fff; --border: #e2e8f0;
    --text: #1e293b; --muted: #64748b;
    --error: #dc2626; --success: #16a34a;
    --pos: #15803d; --neg: #b91c1c;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: 'Segoe UI', sans-serif; background: var(--bg); color: var(--text); min-height: 100vh; }

  header { background: var(--primary); color: #fff; padding: 1.25rem 1.5rem; }
  header h1 { font-size: 1.2rem; font-weight: 700; }
  header p  { font-size: .82rem; opacity: .8; margin-top: .2rem; }

  main { max-width: 1100px; margin: 2rem auto; padding: 0 1rem; }

  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 1.5rem; margin-bottom: 1.5rem; box-shadow: 0 1px 4px rgba(0,0,0,.06); }

  label { display: block; font-size: .78rem; font-weight: 600; color: var(--muted); margin-bottom: .3rem; text-transform: uppercase; letter-spacing: .04em; }
  input[type=text], input[type=password], select {
    width: 100%; padding: .62rem .9rem; border: 1px solid var(--border); border-radius: 8px;
    font-size: .93rem; color: var(--text); outline: none; transition: border-color .15s; background: #fff;
  }
  input:focus, select:focus { border-color: var(--primary); box-shadow: 0 0 0 3px rgba(37,99,235,.12); }
  .row { display: flex; gap: 1rem; flex-wrap: wrap; }
  .field { flex: 1; min-width: 180px; }

  button {
    padding: .65rem 1.4rem; background: var(--primary); color: #fff; border: none;
    border-radius: 8px; font-size: .93rem; font-weight: 600; cursor: pointer;
    transition: background .15s; white-space: nowrap;
  }
  button:hover     { background: var(--primary-dark); }
  button:disabled  { background: #94a3b8; cursor: not-allowed; }

  /* 회사 목록 */
  #company-list { margin-top: 1rem; display: none; }
  #company-list h3 { font-size: .85rem; color: var(--muted); margin-bottom: .5rem; }
  .company-item {
    display: flex; align-items: center; gap: .75rem; padding: .55rem .9rem;
    border: 1px solid var(--border); border-radius: 8px; margin-bottom: .35rem;
    cursor: pointer; transition: background .1s;
  }
  .company-item:hover { background: #eff6ff; border-color: var(--primary); }
  .company-item .name  { font-weight: 600; }
  .company-item .badge { font-size: .7rem; padding: .12rem .45rem; border-radius: 99px; background: #dbeafe; color: var(--primary); font-weight: 600; }
  .company-item .code  { font-size: .78rem; color: var(--muted); margin-left: auto; }

  /* 상태 */
  #status { display: none; }
  .loader { display: flex; align-items: center; gap: .75rem; color: var(--muted); padding: .75rem 0; }
  .spinner { width: 20px; height: 20px; border: 3px solid #e2e8f0; border-top-color: var(--primary); border-radius: 50%; animation: spin .7s linear infinite; flex-shrink: 0; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .error-box { background: #fef2f2; border: 1px solid #fecaca; border-radius: 8px; padding: .85rem 1rem; color: var(--error); font-size: .88rem; }
  .error-box strong { display: block; margin-bottom: .2rem; }

  /* 탭 */
  .tabs { display: flex; gap: .25rem; margin-bottom: 1.25rem; border-bottom: 2px solid var(--border); }
  .tab {
    padding: .55rem 1.1rem; font-size: .9rem; font-weight: 600; cursor: pointer;
    border-bottom: 2px solid transparent; margin-bottom: -2px; color: var(--muted);
    transition: color .15s, border-color .15s;
  }
  .tab.active { color: var(--primary); border-bottom-color: var(--primary); }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }

  /* 결과 헤더 */
  #result { display: none; }
  .result-header { display: flex; align-items: baseline; gap: .75rem; margin-bottom: 1rem; flex-wrap: wrap; }
  .result-header h2 { font-size: 1.15rem; }
  .fs-badge { font-size: .72rem; padding: .18rem .55rem; border-radius: 99px; background: #f0fdf4; color: var(--success); font-weight: 600; }
  .meta-text { font-size: .78rem; color: var(--muted); }

  /* 테이블 */
  table { width: 100%; border-collapse: collapse; font-size: .88rem; }
  th, td { padding: .65rem .95rem; text-align: right; border-bottom: 1px solid var(--border); }
  th { background: #f8fafc; font-weight: 700; font-size: .75rem; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
  th:first-child, td:first-child { text-align: left; min-width: 110px; }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: #f8fafc; }
  .sep td { border-top: 2px solid var(--border); background: #fafafa; }
  .na  { color: #cbd5e1; font-size: .82rem; }
  .pos { color: var(--pos); }
  .neg { color: var(--neg); }

  /* 감사보고서 목록 */
  .audit-item {
    display: flex; align-items: center; gap: 1rem; padding: .7rem 1rem;
    border: 1px solid var(--border); border-radius: 8px; margin-bottom: .4rem;
  }
  .audit-item .audit-name  { flex: 1; font-size: .9rem; font-weight: 500; }
  .audit-item .audit-date  { font-size: .8rem; color: var(--muted); white-space: nowrap; }
  .audit-item .audit-filer { font-size: .78rem; color: var(--muted); }
  .audit-item a { font-size: .8rem; padding: .3rem .7rem; border: 1px solid var(--primary); border-radius: 6px; color: var(--primary); text-decoration: none; white-space: nowrap; }
  .audit-item a:hover { background: var(--primary); color: #fff; }
  .no-data { text-align: center; color: var(--muted); padding: 2rem; font-size: .9rem; }

  @media (max-width: 640px) {
    .row { flex-direction: column; }
    th, td { padding: .5rem .55rem; font-size: .8rem; }
    .audit-item { flex-wrap: wrap; }
  }
</style>
</head>
<body>

<header>
  <h1>DART 재무제표 · 감사보고서 조회</h1>
  <p>금융감독원 전자공시시스템 기반 · 최근 5년</p>
</header>

<main>
  <!-- 검색 폼 -->
  <div class="card">
    <div class="row" style="align-items: flex-end;">
      <div class="field">
        <label>API 키</label>
        <input type="password" id="api-key" placeholder="DART OpenAPI 키" autocomplete="off">
      </div>
      <div class="field">
        <label>회사명</label>
        <input type="text" id="corp-name" placeholder="예: 삼성전자" autocomplete="off">
      </div>
      <button id="search-btn" onclick="searchCompany()">검색</button>
    </div>

    <div id="company-list">
      <h3 style="margin-top:1rem;">검색 결과 — 조회할 회사를 선택해 주세요</h3>
      <div id="company-items"></div>
    </div>
  </div>

  <!-- 상태 / 에러 -->
  <div id="status" class="card"></div>

  <!-- 결과 -->
  <div id="result" class="card">
    <div class="result-header">
      <h2 id="result-company"></h2>
      <span class="fs-badge" id="result-fstype"></span>
      <span class="meta-text">단위: 억원 / 조원</span>
    </div>

    <!-- 탭 -->
    <div class="tabs">
      <div class="tab active" onclick="switchTab('fin')">재무제표</div>
      <div class="tab"        onclick="switchTab('audit')">감사보고서</div>
    </div>

    <!-- 재무제표 탭 -->
    <div id="tab-fin" class="tab-panel active">
      <div style="margin-bottom:.9rem; display:flex; align-items:center; gap:.6rem; flex-wrap:wrap;">
        <label style="margin:0; white-space:nowrap;">보고서 유형</label>
        <select id="reprt-type" onchange="changeReportType()" style="width:auto; min-width:130px;">
          <option value="11011">사업보고서</option>
          <option value="11012">반기보고서</option>
          <option value="11013">1분기보고서</option>
          <option value="11014">3분기보고서</option>
        </select>
      </div>
      <div style="overflow-x:auto;">
        <table>
          <thead id="table-head"></thead>
          <tbody id="table-body"></tbody>
        </table>
      </div>
    </div>

    <!-- 감사보고서 탭 -->
    <div id="tab-audit" class="tab-panel">
      <div id="audit-list"></div>
    </div>
  </div>
</main>

<script>
const YEARS = ["2025","2024","2023","2022","2021"];
const ITEMS = [
  { key:"매출액",     label:"매출액",     sep:false },
  { key:"영업이익",   label:"영업이익",   sep:false },
  { key:"당기순이익", label:"당기순이익", sep:false },
  { key:"자산총계",   label:"자산총계",   sep:true  },
  { key:"부채총계",   label:"부채총계",   sep:false },
  { key:"자본총계",   label:"자본총계",   sep:false },
];
const REPORT_LABELS = {
  "11011":"사업보고서","11012":"반기보고서","11013":"1분기보고서","11014":"3분기보고서"
};

let currentCorp = null;
let currentApiKey = "";
let lastFinResults = [];

// ── 유틸 ──────────────────────────────────────────────

function fmt(won) {
  if (won === null || won === undefined) return '<span class="na">—</span>';
  const neg = won < 0, abs = Math.abs(won);
  let s;
  if      (abs >= 1e12) s = (abs/1e12).toFixed(1)+"조원";
  else if (abs >= 1e8)  s = Math.round(abs/1e8).toLocaleString()+"억원";
  else if (abs >= 1e4)  s = Math.round(abs/1e4).toLocaleString()+"만원";
  else                  s = abs.toLocaleString()+"원";
  return neg ? `<span class="neg">▼ -${s}</span>` : s;
}

function fmtDate(d) {
  if (!d || d.length < 8) return d;
  return `${d.slice(0,4)}.${d.slice(4,6)}.${d.slice(6,8)}`;
}

function showLoader(msg) {
  const el = document.getElementById("status");
  el.style.display = "block";
  el.innerHTML = `<div class="loader"><div class="spinner"></div><span>${msg}</span></div>`;
}
function showError(msg) {
  const el = document.getElementById("status");
  el.style.display = "block";
  el.innerHTML = `<div class="error-box"><strong>오류</strong>${msg}</div>`;
}
function hideStatus()  { document.getElementById("status").style.display = "none"; }
function hideResult()  { document.getElementById("result").style.display = "none"; }

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((t,i) => t.classList.toggle("active", ["fin","audit"][i]===name));
  document.querySelectorAll(".tab-panel").forEach(p => p.classList.remove("active"));
  document.getElementById(`tab-${name}`).classList.add("active");
  if (name === "audit" && currentCorp) loadAudit();
}

// ── 검색 ──────────────────────────────────────────────

async function searchCompany() {
  const apiKey   = document.getElementById("api-key").value.trim();
  const corpName = document.getElementById("corp-name").value.trim();
  if (!apiKey)   { showError("API 키를 입력해 주세요."); return; }
  if (!corpName) { showError("회사명을 입력해 주세요."); return; }

  document.getElementById("company-list").style.display = "none";
  hideResult();
  showLoader("회사를 검색하는 중입니다… (최초 실행 시 10~20초 소요)");
  document.getElementById("search-btn").disabled = true;

  try {
    const res  = await fetch(`/api/search?api_key=${enc(apiKey)}&corp_name=${enc(corpName)}`);
    const data = await res.json();
    if (!res.ok) { showError(data.error || "알 수 없는 오류"); return; }
    hideStatus();
    renderCompanyList(data.companies, apiKey);
  } catch {
    showError("서버에 연결할 수 없습니다. 서버가 실행 중인지 확인해 주세요.");
  } finally {
    document.getElementById("search-btn").disabled = false;
  }
}

function enc(v) { return encodeURIComponent(v); }

function renderCompanyList(companies, apiKey) {
  const items = document.getElementById("company-items");
  items.innerHTML = "";
  companies.forEach(c => {
    const d = document.createElement("div");
    d.className = "company-item";
    d.innerHTML = `
      <span class="name">${c.corp_name}</span>
      ${c.stock_code ? `<span class="badge">상장</span>` : ""}
      <span class="code">${c.corp_code}</span>`;
    d.onclick = () => selectCorp(c, apiKey);
    items.appendChild(d);
  });
  document.getElementById("company-list").style.display = "block";
}

// ── 회사 선택 → 재무 + 감사 로드 ──────────────────────

async function selectCorp(corp, apiKey) {
  currentCorp   = corp;
  currentApiKey = apiKey;
  document.getElementById("company-list").style.display = "none";
  hideResult();

  // 탭 초기화
  document.querySelectorAll(".tab")[0].click(); // 재무제표 탭으로
  document.querySelectorAll(".tab").forEach((t,i) => t.classList.toggle("active", i===0));
  document.getElementById("tab-fin").classList.add("active");
  document.getElementById("tab-audit").classList.remove("active");
  document.getElementById("audit-list").innerHTML = "";

  await loadFinancials();
}

async function loadFinancials() {
  const reprtCode = document.getElementById("reprt-type").value;
  showLoader(`${currentCorp.corp_name} 재무제표를 불러오는 중…`);

  const fetches = YEARS.map(year =>
    fetch(`/api/financial?api_key=${enc(currentApiKey)}&corp_code=${currentCorp.corp_code}&year=${year}&reprt_code=${reprtCode}`)
      .then(r => r.json().then(d => ({ year, ok: r.ok, data: d })))
      .catch(() => ({ year, ok: false, data: { error: "네트워크 오류" } }))
  );
  const results = await Promise.all(fetches);
  lastFinResults = results;

  if (!results.some(r => r.ok)) {
    showError(`${currentCorp.corp_name}: ${results[0]?.data?.error || "데이터 없음"}`);
    return;
  }

  hideStatus();
  renderTable(results);
}

async function changeReportType() {
  if (!currentCorp) return;
  await loadFinancials();
}

function renderTable(results) {
  const firstOk = results.find(r => r.ok);
  const fsType  = firstOk?.data?.fs_type || "";
  const reprtLabel = REPORT_LABELS[document.getElementById("reprt-type").value] || "";

  document.getElementById("result-company").textContent = currentCorp.corp_name;
  document.getElementById("result-fstype").textContent  = fsType ? `${fsType}재무제표` : "";

  document.getElementById("table-head").innerHTML = `<tr>
    <th>항목 (${reprtLabel})</th>
    ${results.map(r => `<th>${r.year}년</th>`).join("")}
  </tr>`;

  const tbody = document.getElementById("table-body");
  tbody.innerHTML = "";

  ITEMS.forEach(item => {
    const tr = document.createElement("tr");
    if (item.sep) tr.className = "sep";
    const cells = results.map(r =>
      `<td>${r.ok ? fmt(r.data[item.key]) : '<span class="na">조회불가</span>'}</td>`
    ).join("");
    tr.innerHTML = `<td>${item.label}</td>${cells}`;
    tbody.appendChild(tr);
  });

  addRatio(tbody, "영업이익률", results, d => ratio(d["영업이익"], d["매출액"]), true);
  addRatio(tbody, "순이익률",   results, d => ratio(d["당기순이익"], d["매출액"]), true);
  addRatio(tbody, "부채비율",   results, d => ratio(d["부채총계"], d["자본총계"]), false);

  document.getElementById("result").style.display = "block";
}

function ratio(a, b) {
  return (b && b !== 0 && a !== null && a !== undefined) ? (a / b * 100) : null;
}

function addRatio(tbody, label, results, fn, isMarginal) {
  const tr = document.createElement("tr");
  tr.className = "sep";
  const cells = results.map(r => {
    if (!r.ok) return `<td><span class="na">—</span></td>`;
    const v = fn(r.data);
    if (v === null) return `<td><span class="na">—</span></td>`;
    const cls = isMarginal ? (v >= 0 ? "pos" : "neg") : (v <= 100 ? "pos" : "neg");
    return `<td><span class="${cls}">${v.toFixed(1)}%</span></td>`;
  }).join("");
  tr.innerHTML = `<td>${label}</td>${cells}`;
  tbody.appendChild(tr);
}

// ── 감사보고서 ────────────────────────────────────────

let auditLoaded = false;

async function loadAudit() {
  if (auditLoaded) return;
  const listDiv = document.getElementById("audit-list");
  listDiv.innerHTML = `<div class="loader"><div class="spinner"></div><span>감사보고서를 불러오는 중…</span></div>`;

  try {
    const res  = await fetch(`/api/audit?api_key=${enc(currentApiKey)}&corp_code=${currentCorp.corp_code}`);
    const data = await res.json();

    if (!res.ok) {
      listDiv.innerHTML = `<div class="error-box"><strong>오류</strong>${data.error}</div>`;
      return;
    }
    if (!data.reports || data.reports.length === 0) {
      listDiv.innerHTML = `<div class="no-data">최근 5년간 제출된 감사보고서가 없습니다.</div>`;
      return;
    }

    listDiv.innerHTML = data.reports.map(r => `
      <div class="audit-item">
        <div>
          <div class="audit-name">${r.report_nm}</div>
          <div class="audit-filer">${r.flr_nm}</div>
        </div>
        <div class="audit-date">${fmtDate(r.rcept_dt)}</div>
        <a href="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=${r.rcept_no}" target="_blank" rel="noopener">DART 보기</a>
      </div>
    `).join("");
    auditLoaded = true;
  } catch {
    listDiv.innerHTML = `<div class="error-box"><strong>오류</strong>서버에 연결할 수 없습니다.</div>`;
  }
}

// 회사 선택 시 감사보고서 캐시 초기화
function selectCorp(corp, apiKey) {
  auditLoaded   = false;
  currentCorp   = corp;
  currentApiKey = apiKey;
  document.getElementById("company-list").style.display = "none";
  hideResult();
  document.getElementById("audit-list").innerHTML = "";

  // 재무제표 탭으로 초기화
  document.querySelectorAll(".tab").forEach((t,i) => t.classList.toggle("active", i===0));
  document.querySelectorAll(".tab-panel").forEach((p,i) => p.classList.toggle("active", i===0));

  loadFinancials();
}

// ── 단축키 ────────────────────────────────────────────
document.getElementById("corp-name").addEventListener("keydown", e => { if (e.key==="Enter") searchCompany(); });
document.getElementById("api-key").addEventListener("keydown",   e => { if (e.key==="Enter") document.getElementById("corp-name").focus(); });
</script>
</body>
</html>"""


@app.route("/")
def index():
    return render_template_string(HTML)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"서버 시작: http://localhost:{port}")
    app.run(debug=False, port=port)
