"""Evidence-Backed Shortlister by The Three Bots (Vercel + Supabase edition).

Runs as a Vercel serverless function. All data lives in Supabase (Postgres for
rows, Storage for the original resume files). Scoring is driven by the browser:
it asks this API to score one resume per request, so no background threads are
needed. Every quote shown to the recruiter is verified to exist in the resume
text before it is displayed.
"""
import json
import os
import re
import time
import unicodedata
import uuid
import zipfile
import io
from datetime import date
from urllib.parse import parse_qs, urlencode

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

MODEL = os.environ.get("SHORTLISTER_MODEL", "google/gemini-3.6-flash")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
BUCKET = "resumes"
MAX_RESUME_CHARS = 40000
MAX_TEXT_CHARS = 30000
STALE_SCORING_SECONDS = 100

STATUSES = ["New", "Sent to manager", "Feedback in", "Hold", "Advance", "Reject"]
STRONG_MIN = 75
POSSIBLE_MIN = 50

PUBLIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "public")
app = Flask(__name__)


class PathFix:
    """Vercel forwards /api/<anything> to this one function as /api/index?__p=<anything>.
    Restore the original path so the normal routes below match."""

    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        params = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
        if "__p" in params:
            p = params.pop("__p")[0].strip("/")
            environ["PATH_INFO"] = "/api/" + p if p else "/api"
            environ["QUERY_STRING"] = urlencode(params, doseq=True)
        return self.wsgi(environ, start_response)


app.wsgi_app = PathFix(app.wsgi_app)


# ------------------------------------------------------------------ Supabase
class SupabaseDB:
    """Tiny wrapper over Supabase's REST API (PostgREST + Storage)."""

    def __init__(self):
        self.url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
        self.key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip().strip("\"'").strip()

    def ready(self):
        return bool(self.url and self.key)

    def _h(self, extra=None):
        h = {"apikey": self.key}
        if self.key.startswith("eyJ"):  # legacy JWT keys; new sb_secret_ keys go in apikey only
            h["Authorization"] = "Bearer " + self.key
        h.update(extra or {})
        return h

    def _check(self, r):
        if r.status_code >= 300:
            raise RuntimeError("Database error {}: {} [key={}.. len={} host={}]".format(r.status_code, r.text[:200], self.key[:6], len(self.key), self.url.split("//")[-1].split(".")[0][:4]))
        return r

    # rows
    def select(self, table, cols="*", query=""):
        r = requests.get("{}/rest/v1/{}?select={}{}".format(self.url, table, cols, query), headers=self._h(), timeout=25)
        return self._check(r).json()

    def insert(self, table, rows, upsert=False):
        prefer = "return=minimal" + (",resolution=merge-duplicates" if upsert else "")
        r = requests.post("{}/rest/v1/{}".format(self.url, table), headers=self._h({"Content-Type": "application/json", "Prefer": prefer}),
                          data=json.dumps(rows), timeout=25)
        self._check(r)

    def update(self, table, fields, query):
        r = requests.patch("{}/rest/v1/{}?{}".format(self.url, table, query), headers=self._h({"Content-Type": "application/json", "Prefer": "return=minimal"}),
                           data=json.dumps(fields), timeout=25)
        self._check(r)

    def delete(self, table, query):
        r = requests.delete("{}/rest/v1/{}?{}".format(self.url, table, query), headers=self._h({"Prefer": "return=minimal"}), timeout=25)
        self._check(r)

    # files
    def put_file(self, path, data, mime):
        r = requests.post("{}/storage/v1/object/{}/{}".format(self.url, BUCKET, path),
                          headers=self._h({"Content-Type": mime, "x-upsert": "true"}), data=data, timeout=40)
        self._check(r)

    def get_file(self, path):
        r = requests.get("{}/storage/v1/object/{}/{}".format(self.url, BUCKET, path), headers=self._h(), timeout=40)
        if r.status_code >= 300:
            return None
        return r.content

    def delete_files(self, paths):
        for i in range(0, len(paths), 100):
            r = requests.delete("{}/storage/v1/object/{}".format(self.url, BUCKET),
                                headers=self._h({"Content-Type": "application/json"}),
                                data=json.dumps({"prefixes": paths[i:i + 100]}), timeout=40)
            self._check(r)


DB = SupabaseDB()

def ai_ready():
    return bool(os.environ.get("OPENROUTER_API_KEY"))


# ----------------------------------------------------------------- parsing
def extract_pdf(data):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            return ""
    parts = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(parts)


def extract_docx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf8", "ignore")
    xml = re.sub(r"</w:p>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    for a, b in (("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'")):
        text = text.replace(a, b)
    return text


def extract_text(filename, data):
    """Return text, or '' if it can't be read."""
    name = (filename or "").lower()
    try:
        if name.endswith(".pdf"):
            text = extract_pdf(data)
        elif name.endswith(".docx"):
            text = extract_docx(data)
        else:
            return ""
    except Exception:
        return ""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = text.replace("\x00", "")
    return text if len(re.sub(r"\s", "", text)) >= 80 else ""


def mime_for(filename):
    n = (filename or "").lower()
    if n.endswith(".pdf"):
        return "application/pdf"
    if n.endswith(".docx"):
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return "application/octet-stream"


# ------------------------------------------------------------ verification
def norm_alnum(s):
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"[^a-z0-9]+", "", s)


def quote_in_text(quote, text_norm):
    q = norm_alnum(quote)
    return len(q) >= 12 and q in text_norm


# ------------------------------------------------------------------ AI model
REQ_TOOL = {
    "name": "record_requirements",
    "description": "Record the role requirements extracted from the job description.",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "One short, checkable requirement (max ~20 words)."},
                        "type": {"type": "string", "enum": ["must", "nice"]},
                        "is_hands_on": {
                            "type": "boolean",
                            "description": "True only for the single requirement about hands-on, low hand-holding, end-to-end ownership.",
                        },
                    },
                    "required": ["text", "type", "is_hands_on"],
                },
            }
        },
        "required": ["requirements"],
    },
}

ASSESS_TOOL = {
    "name": "record_assessment",
    "description": "Record the evidence-based assessment of one resume against the requirements.",
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Candidate name exactly as written on the resume (display only)."},
            "linkedin_url": {"type": "string", "description": "LinkedIn URL only if literally present in the resume, else empty string."},
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "req_id": {"type": "integer"},
                        "status": {"type": "string", "enum": ["Met", "Partial", "Not found"]},
                        "quote": {
                            "type": "string",
                            "description": "ONE exact, contiguous quote copied word for word from the resume that supports Met/Partial. Empty string if Not found.",
                        },
                    },
                    "required": ["req_id", "status", "quote"],
                },
            },
            "why": {"type": "string", "description": "2-3 plain sentences: why this candidate is or is not a fit, naming the key requirements."},
            "summary": {"type": "string", "description": "About 50 words on skills, technical competency and work experience."},
            "neutral_facts": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Plain facts a recruiter may want to ask about, e.g. a tenure under one year or an employment gap. No judgement.",
            },
        },
        "required": ["name", "linkedin_url", "results", "why", "summary", "neutral_facts"],
    },
}


def call_tool(system, user, tool, max_tokens=4000):
    """Ask the model (via OpenRouter) to answer by calling one tool, and return its arguments."""
    body = {
        "model": MODEL,
        "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "tools": [{"type": "function", "function": {
            "name": tool["name"], "description": tool["description"], "parameters": tool["input_schema"]}}],
        "tool_choice": {"type": "function", "function": {"name": tool["name"]}},
    }
    headers = {
        "Authorization": "Bearer " + (os.environ.get("OPENROUTER_API_KEY") or ""),
        "Content-Type": "application/json",
        "X-Title": "Evidence-Backed Shortlister",
    }
    started = time.time()
    last = RuntimeError("The AI returned no result.")
    for _ in range(2):
        try:
            r = requests.post(OPENROUTER_URL, headers=headers, data=json.dumps(body), timeout=50)
            if r.status_code >= 300:
                raise RuntimeError("AI error {}: {}".format(r.status_code, r.text[:200]))
            msg = r.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            if calls:
                return json.loads(calls[0]["function"]["arguments"])
            m = re.search(r"\{.*\}", msg.get("content") or "", re.S)
            if m:
                return json.loads(m.group(0))
            raise RuntimeError("The AI returned no structured result.")
        except Exception as e:
            last = e
            if time.time() - started > 12:  # no time left for a retry inside the 60s limit
                break
            time.sleep(1)
    raise last


def extract_requirements(jd, benchmark):
    system = (
        "You are an expert talent acquisition specialist at a startup. You value hands-on practitioners who need "
        "very little hand-holding. Extract the requirements a candidate must show, from the job description "
        "(and the benchmark profile of an ideal candidate, if given)."
    )
    user = (
        "Extract 6 to 8 requirements. Each must be specific and checkable from a resume. Tag each 'must' "
        "(essential) or 'nice' (bonus). Skills, experience and outcomes only: never requirements about gender, age, "
        "marital status, photo, college prestige or location. Include exactly ONE requirement about hands-on, "
        "low hand-holding experience (owning work end to end, with named tools and measurable results), tagged "
        "'must' with is_hands_on true.\n\n"
        "JOB DESCRIPTION:\n" + jd[:MAX_TEXT_CHARS]
    )
    if benchmark:
        user += "\n\nBENCHMARK PROFILE (ideal candidate):\n" + benchmark[:MAX_TEXT_CHARS]
    out = call_tool(system, user, REQ_TOOL, 2000)
    reqs = []
    has_hands_on = False
    for r in out.get("requirements", [])[:8]:
        t = (r.get("text") or "").strip()
        if not t:
            continue
        typ = "must" if r.get("type") == "must" else "nice"
        if r.get("is_hands_on"):
            if has_hands_on:
                continue
            has_hands_on = True
            typ = "must"
        reqs.append({"text": t, "type": typ})
    if not has_hands_on:
        reqs = reqs[:7]
        reqs.append(
            {
                "text": "Hands-on, low hand-holding: owned work end to end, with named tools and measurable results",
                "type": "must",
            }
        )
    return reqs


def score_formula(reqs, results):
    total = 0.0
    got = 0.0
    missing_must = False
    for r in reqs:
        w = 2.0 if r["type"] == "must" else 1.0
        total += w
        st = results.get(str(r["id"]), {}).get("status", "Not found")
        if st == "Met":
            got += w
        elif st == "Partial":
            got += w * 0.5
        elif r["type"] == "must":
            missing_must = True
    pct = round(100.0 * got / total, 1) if total else 0.0
    if pct >= STRONG_MIN:
        band = "Strong"
    elif pct >= POSSIBLE_MIN:
        band = "Possible"
    else:
        band = "Weak"
    capped = False
    if missing_must and band == "Strong":
        band = "Possible"
        capped = True
    return pct, band, capped


def assess_resume(job, reqs, resume_text):
    system_text = (
        "You are an expert talent acquisition specialist at a startup. You value deep, hands-on experience and "
        "people who need very little hand-holding. You assess resumes fairly and explain every judgement with "
        "evidence from the resume.\n\n"
        "RULES:\n"
        "- For every requirement return Met, Partial or Not found.\n"
        "- For Met and Partial return ONE exact quote copied word for word from the resume text. Never paraphrase, "
        "never merge separate lines, never invent. If you cannot find an exact supporting quote, return Not found "
        "with an empty quote.\n"
        "- Judge ONLY skills, experience and outcomes. Ignore and never mention name, gender, age, marital status, "
        "photo, college prestige or location. Ignore answers to application questions.\n"
        "- 'neutral_facts' are plain facts only (e.g. 'Three roles under 12 months between 2021 and 2023', "
        "'Gap between 2019 and 2020'), never a judgement or penalty.\n"
        "- You support a human recruiter; you do not decide.\n\n"
        "JOB DESCRIPTION:\n" + (job.get("jd_text") or "")[:MAX_TEXT_CHARS]
    )
    if job.get("benchmark_text"):
        system_text += "\n\nBENCHMARK PROFILE (ideal candidate):\n" + job["benchmark_text"][:MAX_TEXT_CHARS]
    system_text += "\n\nREQUIREMENTS (score every one):\n" + "\n".join(
        "[{}] ({}) {}".format(r["id"], "MUST-HAVE" if r["type"] == "must" else "nice-to-have", r["text"]) for r in reqs
    )
    system = system_text
    user = "RESUME TEXT:\n" + resume_text[:MAX_RESUME_CHARS]
    return call_tool(system, user, ASSESS_TOOL, 4000)


# ----------------------------------------------------------------- helpers
def get_job():
    rows = DB.select("job", "*", "&id=eq.1")
    return rows[0] if rows else {"id": 1, "jd_text": "", "jd_name": "", "benchmark_text": "", "benchmark_name": "", "req_version": 0}


def get_requirements():
    return DB.select("requirements", "id,text,type", "&order=position.asc")


def bump_and_requeue():
    job = get_job()
    version = int(job.get("req_version") or 0) + 1
    DB.insert("job", {"id": 1, "req_version": version}, upsert=True)
    DB.update("candidates", {"state": "queued", "error": "", "override": 0}, "state=neq.unreadable")
    return version


def eff_score(c):
    return (c.get("score") or 0.0) + (c.get("override") or 0.0)


def effective_state(c):
    if c["state"] == "scoring" and time.time() - (c.get("scoring_started") or 0) > STALE_SCORING_SECONDS:
        return "queued"
    return c["state"]


def ranked(cands):
    done = [c for c in cands if c["state"] == "done"]
    done.sort(key=lambda c: (-eff_score(c), c.get("added_at") or 0, (c.get("name") or "").lower()))
    return [c["id"] for c in done]


def next_action(c, state):
    if state == "unreadable":
        return "Couldn't read this file"
    if state == "error":
        return "Retry analysis"
    if state != "done":
        return "Analyzing..."
    st, band = c["status"], c["band"]
    if st == "New":
        return "Quick check" if band == "Weak" else "Review and send to manager"
    return {
        "Sent to manager": "Awaiting feedback",
        "Feedback in": "Decide",
        "Hold": "Revisit later",
        "Advance": "Schedule next step",
        "Reject": "Closed",
    }.get(st, "")


def top_reason_gap(c, reqs):
    res = c.get("results") or {}
    reason = None
    for want in ("must", "nice"):
        for r in reqs:
            x = res.get(str(r["id"]))
            if r["type"] == want and x and x["status"] == "Met" and x["quote"]:
                reason = {"requirement": r["text"], "quote": x["quote"]}
                break
        if reason:
            break
    if not reason:
        for r in reqs:
            x = res.get(str(r["id"]))
            if x and x["status"] == "Partial" and x["quote"]:
                reason = {"requirement": r["text"], "quote": x["quote"]}
                break
    gap = None
    for want in ("must", "nice"):
        for r in reqs:
            x = res.get(str(r["id"]))
            if r["type"] == want and x and x["status"] == "Not found":
                gap = r["text"]
                break
        if gap:
            break
    return reason, gap


def summary_row(c, rank_map, reqs):
    state = effective_state(c)
    row = {
        "id": c["id"],
        "filename": c["filename"],
        "name": c.get("name") or c["filename"],
        "date_added": c["date_added"],
        "status": c["status"],
        "state": state,
        "error": c.get("error") or "",
        "has_note": bool(c.get("note")),
        "overridden": bool(c.get("override")),
        "rank": rank_map.get(c["id"]),
        "next_action": next_action(c, state),
        "score": c.get("score"),
        "band": c.get("band"),
        "capped": bool(c.get("capped")),
        "linkedin": c.get("linkedin") or "",
    }
    if state == "done":
        reason, gap = top_reason_gap(c, reqs)
        row["top_reason"] = reason
        row["top_gap"] = gap
    return row


def candidate_detail(c, cands, reqs):
    rank_map = {cid: i + 1 for i, cid in enumerate(ranked(cands))}
    d = summary_row(c, rank_map, reqs)
    res = c.get("results") or {}
    d.update(
        {
            "why": c.get("why") or "",
            "summary": c.get("summary") or "",
            "neutral_facts": c.get("neutral_facts") or [],
            "note": c.get("note") or "",
            "feedback": c.get("feedback"),
            "results": [
                dict(
                    req_id=r["id"],
                    requirement=r["text"],
                    type=r["type"],
                    **res.get(str(r["id"]), {"status": "Not found", "quote": "", "quote_rejected": False})
                )
                for r in reqs
            ],
        }
    )
    return d


LIST_COLS = ("id,filename,name,date_added,added_at,state,error,status,note,override,score,band,capped,"
             "linkedin,results,feedback,scoring_started")


def share_text(d):
    lines = [
        "Candidate for your review: {}".format(d["name"]),
        "Fit: {} ({}%). This is a suggestion from the shortlisting tool; the recruiter makes the decision.".format(
            d["band"], round(d["score"] or 0)
        ),
        "",
        "Key evidence:",
    ]
    shown = 0
    for r in d["results"]:
        if r["status"] in ("Met", "Partial") and r["quote"] and shown < 4:
            lines.append('- {} ({}): "{}"'.format(r["requirement"], r["status"], r["quote"]))
            shown += 1
    if not shown:
        lines.append("- No requirement had verifiable supporting evidence.")
    gaps = [r["requirement"] for r in d["results"] if r["status"] == "Not found"]
    lines += ["", "Gaps:"] + (["- " + g for g in gaps[:5]] if gaps else ["- None found against the listed requirements."])
    if d["neutral_facts"]:
        lines += ["", "Worth asking about:"] + ["- " + f for f in d["neutral_facts"]]
    lines += ["", "Please reply with Advance, Hold or Reject and a one-line reason."]
    return "\n".join(lines)


def require_setup():
    if not DB.ready():
        return jsonify(error="Supabase is not connected. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY."), 503
    return None


@app.errorhandler(Exception)
def on_error(e):
    code = getattr(e, "code", 500)
    if not isinstance(code, int):
        code = 500
    return jsonify(error=str(e)[:300], path=request.path, query=request.query_string.decode("utf8", "ignore")[:200]), code


# --------------------------------------------------------------------- API
@app.route("/")
def index():
    return send_from_directory(PUBLIC_DIR, "index.html")


@app.get("/api/state")
def api_state():
    base = {"ai_ready": ai_ready(), "db_ready": DB.ready(), "model": MODEL, "statuses": STATUSES}
    if not DB.ready():
        base.update(requirements=[], candidates=[], jd_loaded=False, req_version=0,
                    counts={"total": 0, "done": 0, "pending": 0, "error": 0, "unreadable": 0})
        return jsonify(base)
    job = get_job()
    reqs = get_requirements()
    cands = DB.select("candidates", LIST_COLS, "&order=added_at.asc")
    rank_map = {cid: i + 1 for i, cid in enumerate(ranked(cands))}
    rows = [summary_row(c, rank_map, reqs) for c in cands]
    counts = {"total": len(rows), "done": 0, "pending": 0, "error": 0, "unreadable": 0}
    for r in rows:
        s = r["state"]
        if s == "done":
            counts["done"] += 1
        elif s in ("queued", "scoring"):
            counts["pending"] += 1
        elif s == "error":
            counts["error"] += 1
        elif s == "unreadable":
            counts["unreadable"] += 1
    base.update(
        jd_loaded=bool(job.get("jd_text")),
        jd_name=job.get("jd_name") or "",
        req_version=job.get("req_version") or 0,
        requirements=reqs,
        counts=counts,
        candidates=rows,
    )
    return jsonify(base)


def read_input(field_text, field_file):
    text = (request.form.get(field_text) or "").strip()
    name = ""
    f = request.files.get(field_file)
    if f and f.filename:
        t = extract_text(f.filename, f.read())
        if not t:
            return None, f.filename, "Couldn't read the file {}.".format(f.filename)
        text, name = t, f.filename
    return text, name, ""


@app.post("/api/job")
def api_job():
    bad = require_setup()
    if bad:
        return bad
    if not ai_ready():
        return jsonify(error="OPENROUTER_API_KEY is not set."), 400
    jd, jd_name, err = read_input("jd_text", "jd_file")
    if err:
        return jsonify(error=err), 400
    bm, bm_name, err = read_input("benchmark_text", "benchmark_file")
    if err:
        return jsonify(error=err), 400
    if len(jd or "") < 40:
        return jsonify(error="Please paste or upload a job description."), 400
    try:
        reqs = extract_requirements(jd, bm or "")
    except Exception as e:
        return jsonify(error="Requirement extraction failed: {}".format(str(e)[:200])), 502
    DB.insert("job", {"id": 1, "jd_text": jd, "jd_name": jd_name, "benchmark_text": bm or "", "benchmark_name": bm_name}, upsert=True)
    DB.delete("requirements", "id=gt.0")
    start = int(time.time())
    DB.insert("requirements", [{"id": start + i, "text": r["text"], "type": r["type"], "position": i} for i, r in enumerate(reqs)])
    bump_and_requeue()
    return api_state()


@app.put("/api/requirements")
def api_requirements():
    bad = require_setup()
    if bad:
        return bad
    incoming = (request.get_json(force=True) or {}).get("requirements", [])
    existing = get_requirements()
    existing_ids = {r["id"] for r in existing}
    next_id = max([int(time.time())] + [r["id"] + 1 for r in existing])
    new = []
    for r in incoming:
        text = (r.get("text") or "").strip()
        if not text:
            continue
        rid = r.get("id")
        if rid not in existing_ids:
            rid = next_id
            next_id += 1
        new.append({"id": rid, "text": text[:300], "type": "must" if r.get("type") == "must" else "nice"})
    if not new:
        return jsonify(error="Keep at least one requirement."), 400
    if [(r["id"], r["text"], r["type"]) for r in new] == [(r["id"], r["text"], r["type"]) for r in existing]:
        return api_state()
    DB.delete("requirements", "id=gt.0")
    DB.insert("requirements", [dict(r, position=i) for i, r in enumerate(new)])
    bump_and_requeue()
    return api_state()


@app.post("/api/resumes")
def api_resumes():
    bad = require_setup()
    if bad:
        return bad
    if not get_requirements():
        return jsonify(error="Add a job description and extract requirements first."), 400
    added = 0
    for f in request.files.getlist("files"):
        if not f.filename:
            continue
        data = f.read()
        text = extract_text(f.filename, data)
        cid = uuid.uuid4().hex[:10]
        ext = os.path.splitext(f.filename)[1].lower()[:6] or ".bin"
        path = "{}{}".format(cid, ext)
        DB.put_file(path, data, mime_for(f.filename))
        DB.insert(
            "candidates",
            {
                "id": cid,
                "filename": f.filename,
                "date_added": date.today().isoformat(),
                "added_at": time.time(),
                "resume_text": text,
                "storage_path": path,
                "state": "queued" if text else "unreadable",
                "error": "" if text else "Couldn't read this file",
                "status": "New",
                "note": "",
                "override": 0,
            },
        )
        added += 1
    return jsonify(ok=True, added=added)


def load_candidate(cid, cols="*"):
    rows = DB.select("candidates", cols, "&id=eq." + cid)
    return rows[0] if rows else None


@app.post("/api/candidates/<cid>/score")
def api_score(cid):
    bad = require_setup()
    if bad:
        return bad
    if not ai_ready():
        return jsonify(error="OPENROUTER_API_KEY is not set."), 400
    cand = load_candidate(cid)
    if not cand:
        return jsonify(error="Not found"), 404
    if effective_state(cand) != "queued":
        return jsonify(ok=True, skipped=True)
    job = get_job()
    version = int(job.get("req_version") or 0)
    reqs = get_requirements()
    DB.update("candidates", {"state": "scoring", "scoring_started": time.time()}, "id=eq." + cid)
    try:
        raw = assess_resume(job, reqs, cand["resume_text"] or "")
        text_norm = norm_alnum(cand["resume_text"])
        by_id = {int(r["req_id"]): r for r in raw.get("results", []) if isinstance(r.get("req_id"), int)}
        results = {}
        for req in reqs:
            r = by_id.get(req["id"], {})
            status = r.get("status", "Not found")
            quote = (r.get("quote") or "").strip()
            rejected = False
            if status in ("Met", "Partial"):
                if not quote_in_text(quote, text_norm):
                    status, quote, rejected = "Not found", "", True
            else:
                status, quote = "Not found", ""
            results[str(req["id"])] = {"status": status, "quote": quote, "quote_rejected": rejected}
        pct, band, capped = score_formula(reqs, results)
        linkedin = (raw.get("linkedin_url") or "").strip()
        if linkedin and norm_alnum(linkedin.replace("https://", "").replace("http://", "")) not in text_norm:
            linkedin = ""
        if int(get_job().get("req_version") or 0) != version:
            return jsonify(ok=True, skipped=True)  # requirements changed meanwhile; it is already re-queued
        DB.update(
            "candidates",
            {
                "state": "done",
                "error": "",
                "name": (raw.get("name") or "").strip() or cand["filename"],
                "linkedin": linkedin,
                "results": results,
                "why": raw.get("why", ""),
                "summary": raw.get("summary", ""),
                "neutral_facts": [f for f in raw.get("neutral_facts", []) if f],
                "score": pct,
                "band": band,
                "capped": capped,
                "scored_version": version,
            },
            "id=eq." + cid,
        )
        return jsonify(ok=True)
    except Exception as e:
        DB.update("candidates", {"state": "error", "error": "{}: {}".format(type(e).__name__, str(e)[:200])}, "id=eq." + cid)
        return jsonify(ok=False, error=str(e)[:200])


@app.get("/api/candidates/<cid>")
def api_candidate(cid):
    bad = require_setup()
    if bad:
        return bad
    c = load_candidate(cid, LIST_COLS + ",why,summary,neutral_facts")
    if not c:
        return jsonify(error="Not found"), 404
    cands = DB.select("candidates", "id,name,added_at,state,score,override")
    return jsonify(candidate_detail(c, cands, get_requirements()))


@app.get("/api/candidates/<cid>/file")
def api_file(cid):
    bad = require_setup()
    if bad:
        return bad
    c = load_candidate(cid, "filename,storage_path")
    if not c:
        return "Not found", 404
    data = DB.get_file(c["storage_path"])
    if data is None:
        return "File not found", 404
    resp = Response(data, mimetype=mime_for(c["filename"]))
    resp.headers["Content-Disposition"] = 'inline; filename="{}"'.format(c["filename"].replace('"', ""))
    return resp


@app.patch("/api/candidates/<cid>")
def api_patch(cid):
    bad = require_setup()
    if bad:
        return bad
    body = request.get_json(force=True) or {}
    fields = {}
    if body.get("status") in STATUSES:
        fields["status"] = body["status"]
    if "note" in body:
        fields["note"] = str(body["note"])[:2000]
    if fields:
        DB.update("candidates", fields, "id=eq." + cid)
    return jsonify(ok=True)


@app.post("/api/candidates/<cid>/move")
def api_move(cid):
    bad = require_setup()
    if bad:
        return bad
    direction = (request.get_json(force=True) or {}).get("direction")
    cands = DB.select("candidates", "id,name,added_at,state,score,override")
    order = ranked(cands)
    if cid not in order:
        return jsonify(error="Not ranked yet"), 400
    by_id = {c["id"]: c for c in cands}
    i = order.index(cid)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(order):
        target = eff_score(by_id[order[j]]) + (0.001 if direction == "up" else -0.001)
        DB.update("candidates", {"override": target - (by_id[cid].get("score") or 0.0)}, "id=eq." + cid)
    return jsonify(ok=True)


@app.post("/api/candidates/<cid>/reset-override")
def api_reset_override(cid):
    bad = require_setup()
    if bad:
        return bad
    DB.update("candidates", {"override": 0}, "id=eq." + cid)
    return jsonify(ok=True)


@app.post("/api/candidates/<cid>/retry")
def api_retry(cid):
    bad = require_setup()
    if bad:
        return bad
    c = load_candidate(cid, "state")
    if not c or c["state"] != "error":
        return jsonify(error="Nothing to retry"), 400
    DB.update("candidates", {"state": "queued", "error": ""}, "id=eq." + cid)
    return jsonify(ok=True)


@app.post("/api/candidates/<cid>/share")
def api_share(cid):
    bad = require_setup()
    if bad:
        return bad
    c = load_candidate(cid, LIST_COLS + ",why,summary,neutral_facts")
    if not c or c["state"] != "done":
        return jsonify(error="Not scored yet"), 400
    cands = DB.select("candidates", "id,name,added_at,state,score,override")
    d = candidate_detail(c, cands, get_requirements())
    if c["status"] in ("New", "Hold"):
        DB.update("candidates", {"status": "Sent to manager"}, "id=eq." + cid)
    return jsonify(text=share_text(d), subject="Candidate for review: {} ({} fit)".format(d["name"], d["band"]))


@app.post("/api/candidates/<cid>/feedback")
def api_feedback(cid):
    bad = require_setup()
    if bad:
        return bad
    body = request.get_json(force=True) or {}
    decision = body.get("decision")
    comment = str(body.get("comment", ""))[:2000].strip()
    if decision not in ("Advance", "Hold", "Reject", "Comment only"):
        return jsonify(error="Choose a decision."), 400
    fb = {
        "decision": None if decision == "Comment only" else decision,
        "comment": comment,
        "logged_at": time.strftime("%Y-%m-%d %H:%M", time.gmtime()) + " UTC",
    }
    DB.update("candidates", {"feedback": fb, "status": "Feedback in" if decision == "Comment only" else decision}, "id=eq." + cid)
    return jsonify(ok=True)


@app.get("/api/feedback")
def api_feedback_summary():
    bad = require_setup()
    if bad:
        return bad
    rows, counts = [], {"Advance": 0, "Hold": 0, "Reject": 0}
    for c in DB.select("candidates", "id,filename,name,feedback", "&feedback=not.is.null&order=added_at.asc"):
        fb = c["feedback"]
        rows.append({"id": c["id"], "name": c.get("name") or c["filename"], "decision": fb.get("decision"),
                     "comment": fb.get("comment", ""), "logged_at": fb.get("logged_at", "")})
        if fb.get("decision") in counts:
            counts[fb["decision"]] += 1
    return jsonify(counts=counts, rows=rows)


@app.post("/api/clear")
def api_clear():
    """Delete every candidate and resume file (keeps the job description and requirements)."""
    bad = require_setup()
    if bad:
        return bad
    paths = [c["storage_path"] for c in DB.select("candidates", "storage_path") if c.get("storage_path")]
    if paths:
        DB.delete_files(paths)
    DB.delete("candidates", "id=neq.__none__")
    return jsonify(ok=True)
