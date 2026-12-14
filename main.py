import os
import base64
import tempfile
import zipfile
import io
import requests as _requests
from typing import List, Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dataclasses import asdict
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(title="Candidates Factory API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Auth ──────────────────────────────────────────────────────────────────────
APP_PASSWORD   = os.getenv("APP_PASSWORD", "")
PA_WEBHOOK_URL = os.getenv("POWER_AUTOMATE_WEBHOOK_URL", "")
_bearer        = HTTPBearer(auto_error=False)

async def _require_auth(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
):
    if not APP_PASSWORD:
        return
    if not creds or creds.credentials != APP_PASSWORD:
        raise HTTPException(status_code=401, detail="Unauthorized")


# ── Shared constants ───────────────────────────────────────────────────────────
CV_CHAR_LIMIT  = 100_000
DOC_CHAR_LIMIT = 30_000
JD_CHAR_LIMIT  = 20_000


# ── Pipeline helpers ──────────────────────────────────────────────────────────

class _PipelineError(Exception):
    def __init__(self, stage: str, detail: str):
        super().__init__(detail)
        self.stage  = stage
        self.detail = detail


def _run_pipeline(
    file_bytes_list: list,          # [(bytes, filename), ...]; first is CV
    jd_text: Optional[str],
    vacancy_folder: Optional[str],
    pa_timeout: int = 20,
) -> dict:
    """
    Core pipeline: text extraction → agent → PDF generation → SharePoint upload.
    Returns {"candidate": CandidateData, "pdfs": dict[str, bytes], "sp_status": dict}.
    Raises _PipelineError on recoverable failures.
    """
    from modules.pdf_extractor import extract_text_from_bytes

    sections = []
    for i, (file_bytes, filename) in enumerate(file_bytes_list):
        limit = CV_CHAR_LIMIT if i == 0 else DOC_CHAR_LIMIT
        label = "RESUME / CV" if i == 0 else f"SUPPLEMENTARY DOCUMENT: {filename}"
        try:
            text = extract_text_from_bytes(file_bytes)
        except Exception as e:
            raise _PipelineError("extract", f"PDF extraction failed for '{filename}': {e}")
        if not text or len(text.strip()) < 20:
            raise _PipelineError("extract", f"Could not extract readable text from '{filename}'.")
        if len(text) > limit:
            text = text[:limit] + "\n\n[... document truncated ...]"
        print(f"[pipeline] file={filename} chars={len(text)}")
        sections.append(f"=== {label} ===\n{text}")

    combined_text = "\n\n".join(sections)

    try:
        from modules.agent_client import AgentClient
        candidate = AgentClient().extract_candidate_data(combined_text, jd_text)
        print(f"[pipeline] name={candidate.display_name!r} exp={len(candidate.experience)} yoe={candidate.years_of_experience}")
    except Exception as e:
        raise _PipelineError("agent", f"Agent extraction failed: {e}")

    try:
        from modules.generators import infographic, submission_form, branded_resume
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = {
                "infographic":     os.path.join(tmpdir, "infographic.pdf"),
                "submission_form": os.path.join(tmpdir, "submission_form.pdf"),
                "resume_branded":  os.path.join(tmpdir, "resume_branded.pdf"),
            }
            infographic.generate(candidate, paths["infographic"])
            submission_form.generate(candidate, paths["submission_form"])
            branded_resume.generate(candidate, paths["resume_branded"])
            pdfs = {k: open(v, "rb").read() for k, v in paths.items()}
    except Exception as e:
        import traceback
        raise _PipelineError("pdf", f"PDF generation failed: {e}\n{traceback.format_exc()[-800:]}")

    sp_status = _trigger_power_automate(candidate.display_name, vacancy_folder, pdfs, timeout=pa_timeout)

    return {"candidate": candidate, "pdfs": pdfs, "sp_status": sp_status}


def _trigger_power_automate(
    candidate_name: str,
    vacancy_folder: Optional[str],
    pdfs: dict,
    timeout: int = 20,
) -> dict:
    """POST candidate PDFs to the Power Automate HTTP trigger. Returns status dict."""
    if not PA_WEBHOOK_URL:
        return {"status": "skipped", "reason": "POWER_AUTOMATE_WEBHOOK_URL not configured"}
    if not vacancy_folder or not vacancy_folder.strip():
        return {"status": "skipped", "reason": "No vacancy folder provided"}

    folder = vacancy_folder.strip("/")
    if not folder.startswith("Vacancy Files/"):
        folder = f"Vacancy Files/{folder}"

    payload = {
        "candidate_name":  candidate_name,
        "vacancy_folder":  folder,
        "sharepoint_site": "https://stefaninilatam.sharepoint.com/sites/LDHTalentTeam",
        "files": {k: base64.b64encode(v).decode() for k, v in pdfs.items()},
    }

    try:
        resp = _requests.post(PA_WEBHOOK_URL, json=payload, timeout=timeout)
        resp.raise_for_status()
        return {"status": "uploaded", "folder": f"{folder}/Candidates Files/{candidate_name}"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def index():
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(html_path):
        return FileResponse(html_path, media_type="text/html")
    return HTMLResponse("<h1>index.html not found</h1>", status_code=404)


@app.post("/api/auth")
def auth(creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer)):
    """Validate APP_PASSWORD and return ok/unauthorized."""
    if not APP_PASSWORD:
        return {"ok": True}
    if not creds or creds.credentials != APP_PASSWORD:
        raise HTTPException(status_code=401, detail="Contraseña incorrecta")
    return {"ok": True}


@app.post("/api/extract")
async def extract_cv(
    files: List[UploadFile] = File(...),
    jd: Optional[UploadFile] = File(None),
):
    """
    Receives one or more PDFs (resume + optional technical tests) and an
    optional Job Description PDF. Returns structured candidate data as JSON.
    """
    from modules.pdf_extractor import extract_text_from_bytes

    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")

    sections = []
    for i, upload in enumerate(files):
        if not upload.filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"Only PDF files are accepted. Got: {upload.filename}")
        pdf_bytes = await upload.read()
        if not pdf_bytes:
            raise HTTPException(status_code=400, detail=f"File '{upload.filename}' is empty.")
        try:
            text = extract_text_from_bytes(pdf_bytes)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"PDF extraction failed for '{upload.filename}': {e}")
        if not text or len(text.strip()) < 20:
            raise HTTPException(status_code=422, detail=f"Could not extract readable text from '{upload.filename}'.")
        limit = CV_CHAR_LIMIT if i == 0 else DOC_CHAR_LIMIT
        if len(text) > limit:
            text = text[:limit] + "\n\n[... document truncated for processing ...]"
        label = "RESUME / CV" if i == 0 else f"SUPPLEMENTARY DOCUMENT: {upload.filename}"
        print(f"[extract] file={upload.filename} chars={len(text)}")
        sections.append(f"=== {label} ===\n{text}")

    combined_text = "\n\n".join(sections)

    jd_text = None
    if jd is not None and jd.filename:
        if not jd.filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"Job Description must be a PDF. Got: {jd.filename}")
        jd_bytes = await jd.read()
        if jd_bytes:
            try:
                jd_text = extract_text_from_bytes(jd_bytes)
            except Exception as e:
                raise HTTPException(status_code=422, detail=f"JD extraction failed for '{jd.filename}': {e}")
            if jd_text and len(jd_text.strip()) >= 20:
                jd_text = jd_text[:JD_CHAR_LIMIT]
            else:
                jd_text = None

    try:
        from modules.agent_client import AgentClient
        candidate = AgentClient().extract_candidate_data(combined_text, jd_text)
        print(f"[extract] result name={candidate.display_name!r} exp_count={len(candidate.experience)} yoe={candidate.years_of_experience}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Agent extraction failed: {e}")

    try:
        return JSONResponse(asdict(candidate))
    except Exception as e:
        import traceback
        raise HTTPException(status_code=500, detail=f"Response serialization failed: {e}\n{traceback.format_exc()[-1500:]}")


@app.post("/api/process")
async def process_cv(
    files: List[UploadFile] = File(...),
    jd: Optional[UploadFile] = File(None),
    vacancy_folder: Optional[str] = Form(None),
    _auth=Depends(_require_auth),
):
    """
    Full pipeline: extract → generate PDFs → (optional) upload to SharePoint via
    Power Automate.  Returns JSON with candidate name, SP status, and base64 ZIP.
    """
    from modules.pdf_extractor import extract_text_from_bytes

    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")

    file_bytes_list = []
    for upload in files:
        pdf_bytes = await upload.read()
        if not pdf_bytes:
            raise HTTPException(status_code=400, detail=f"File '{upload.filename}' is empty.")
        file_bytes_list.append((pdf_bytes, upload.filename))

    jd_text = None
    if jd is not None and jd.filename:
        jd_bytes = await jd.read()
        if jd_bytes:
            try:
                jd_text = extract_text_from_bytes(jd_bytes)
                if jd_text and len(jd_text.strip()) >= 20:
                    jd_text = jd_text[:JD_CHAR_LIMIT]
                else:
                    jd_text = None
            except Exception:
                jd_text = None

    try:
        result = _run_pipeline(file_bytes_list, jd_text, vacancy_folder)
    except _PipelineError as e:
        raise HTTPException(status_code=502, detail=e.detail)

    candidate  = result["candidate"]
    pdfs       = result["pdfs"]
    sp_status  = result["sp_status"]

    safe = candidate.display_name.replace(" ", "_").replace(".", "")
    buf  = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"infographic_{safe}.pdf",     pdfs["infographic"])
        zf.writestr(f"submission_form_{safe}.pdf",  pdfs["submission_form"])
        zf.writestr(f"Stefanini_resume_{safe}.pdf", pdfs["resume_branded"])
    buf.seek(0)

    return JSONResponse({
        "candidate_name":  candidate.display_name,
        "candidate_title": candidate.title or "",
        "match_score":     candidate.match_score,
        "match_summary":   candidate.match_summary,
        "sharepoint":      sp_status,
        "zip_b64":         base64.b64encode(buf.getvalue()).decode(),
        "files": {
            "infographic":     base64.b64encode(pdfs["infographic"]).decode(),
            "submission_form": base64.b64encode(pdfs["submission_form"]).decode(),
            "resume_branded":  base64.b64encode(pdfs["resume_branded"]).decode(),
        },
    })


# ── /api/process-json — Power Automate custom connector ───────────────────────

class _ExtraFile(BaseModel):
    filename: str
    b64: str

class _ProcessJsonRequest(BaseModel):
    resume_b64: str
    resume_filename: str = "resume.pdf"
    extra_files: List[_ExtraFile] = []
    jd_b64: Optional[str] = None
    jd_filename: Optional[str] = None
    vacancy_folder: Optional[str] = None
    candidate_name_hint: Optional[str] = None
    include_files: bool = False


def _decode_jd(jd_b64: str, jd_filename: str) -> Optional[str]:
    """Decode and extract text from a base64-encoded JD (PDF or DOCX).
    Returns None silently on any failure — JD is optional."""
    try:
        jd_bytes = base64.b64decode(jd_b64)
    except Exception:
        return None
    if not jd_bytes:
        return None

    text = None
    if jd_filename.lower().endswith(".docx"):
        try:
            import docx as _docx
            doc  = _docx.Document(io.BytesIO(jd_bytes))
            text = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
            print(f"[process-json] JD DOCX extracted chars={len(text)}")
        except Exception as e:
            print(f"[process-json] DOCX extraction failed ({e}) — continuing without JD")
            return None
    else:
        try:
            from modules.pdf_extractor import extract_text_from_bytes
            text = extract_text_from_bytes(jd_bytes)
            print(f"[process-json] JD PDF extracted chars={len(text) if text else 0}")
        except Exception as e:
            print(f"[process-json] JD PDF extraction failed ({e}) — continuing without JD")
            return None

    if not text or len(text.strip()) < 20:
        return None
    return text[:JD_CHAR_LIMIT]


@app.post("/api/process-json")
async def process_json(
    body: _ProcessJsonRequest,
    _auth=Depends(_require_auth),
):
    """
    Power Automate custom connector endpoint.
    Accepts CV (and optional JD/extras) in base64 JSON, runs the full pipeline,
    and returns structured candidate data + SharePoint upload status.
    """
    # 1. Decode CV
    try:
        resume_bytes = base64.b64decode(body.resume_b64)
    except Exception:
        return JSONResponse(
            {"ok": False, "stage": "input", "detail": "resume_b64 is not valid base64."},
            status_code=400,
        )
    if not resume_bytes:
        return JSONResponse(
            {"ok": False, "stage": "input", "detail": "resume_b64 decoded to empty bytes."},
            status_code=400,
        )

    file_bytes_list = [(resume_bytes, body.resume_filename)]

    for ef in body.extra_files:
        try:
            fb = base64.b64decode(ef.b64)
            if fb:
                file_bytes_list.append((fb, ef.filename))
        except Exception:
            pass  # skip invalid extra file silently

    # 2. Decode JD (PDF or DOCX) — failure is not an error
    jd_text = None
    if body.jd_b64:
        jd_text = _decode_jd(body.jd_b64, body.jd_filename or "jd.pdf")

    # 3. Run pipeline (60 s timeout for SharePoint to give PA more headroom)
    try:
        result = _run_pipeline(file_bytes_list, jd_text, body.vacancy_folder, pa_timeout=60)
    except _PipelineError as e:
        http_status = {
            "input":   400,
            "extract": 422,
            "agent":   502,
            "pdf":     500,
        }.get(e.stage, 500)
        return JSONResponse(
            {"ok": False, "stage": e.stage, "detail": e.detail},
            status_code=http_status,
        )
    except Exception as e:
        return JSONResponse(
            {"ok": False, "stage": "unknown", "detail": str(e)},
            status_code=500,
        )

    candidate = result["candidate"]
    pdfs      = result["pdfs"]
    sp_status = result["sp_status"]
    safe      = candidate.display_name.replace(" ", "_").replace(".", "")

    response: dict = {
        "ok":            True,
        "candidate_name":  candidate.display_name,
        "candidate_title": candidate.title or "",
        "match_score":   candidate.match_score,
        "match_summary": candidate.match_summary,
        "sharepoint":    sp_status,
        "file_names": {
            "infographic":     f"infographic_{safe}.pdf",
            "submission_form": f"submission_form_{safe}.pdf",
            "resume_branded":  f"Stefanini_resume_{safe}.pdf",
        },
    }

    if body.include_files:
        response["files"] = {
            "infographic":     base64.b64encode(pdfs["infographic"]).decode(),
            "submission_form": base64.b64encode(pdfs["submission_form"]).decode(),
            "resume_branded":  base64.b64encode(pdfs["resume_branded"]).decode(),
        }

    return JSONResponse(response)
