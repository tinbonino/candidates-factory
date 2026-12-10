"""
AgentClient — extracts structured candidate data from CV text.
Provider chain: Claude (primary) → Gemini → SAI → Groq (fallback).
"""
import json
import os
from dataclasses import dataclass, field
from typing import Optional
import requests
from dotenv import load_dotenv

load_dotenv()

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")

GROQ_URL   = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

SYSTEM_PROMPT = """You are an expert HR analyst working for LDH Latam Digital Hub by Stefanini. Your task is to analyze one or more documents about a candidate and return a single, valid JSON object with structured data AND a qualitative profile analysis. You never explain, comment, or add any text outside the JSON.

The input may contain:
- A RESUME / CV section (always present, primary source of structured data)
- One or more SUPPLEMENTARY DOCUMENT sections (e.g. technical tests, assessments) — use these to enrich technical_highlights, key_strengths, areas_for_growth, overall_rating, technical_accuracy, and the qualitative analysis. Do not extract personal or contact data from supplementary documents.

OUTPUT RULES:
- Return ONLY a raw JSON object — no markdown, no code fences, no explanation
- All text fields must be in English (translate if the CV is in another language)
- Never include contact information: no emails, phone numbers, LinkedIn URLs, or physical addresses
- If a field is not found in the CV, infer it where possible or return null
- NEVER use placeholder text such as "Not provided", "N/A", "Unknown", "Not specified" — always return null for missing fields

ANONYMIZATION:
- last_name_initial must be the first letter of last_name followed by a period (e.g. "Martinez" → "M.")
- Never include the full last name in the summary or any other field
- If the candidate's name is represented only as initials (e.g. "GT", "A.B.", "J.R."), set first_name to the full initials string (e.g. "GT"), last_name to the same initials string, and last_name_initial to "" (empty string)

REQUIRED JSON SCHEMA:
{
  "first_name": "string",
  "last_name": "string",
  "last_name_initial": "string",
  "title": "string — current or most recent professional role",
  "summary": "string — 3 to 5 sentence executive summary written in third person, synthesized from the full CV. Do NOT state a specific total number of years of experience (avoid phrases like '5+ years of experience', 'over 10 years', 'a decade of'). Describe seniority and scope qualitatively instead (e.g. 'seasoned', 'experienced across fintech and logistics'). Any years figure is handled separately from the dated work history.",
  "skills": ["string — list of 8 to 12 specific, named technical and professional skills. Prefer precise tool and platform names extracted verbatim from the CV (e.g. 'Salesforce Inspector', 'Data Loader', 'Flow Builder', 'Validation Rules', 'Custom Objects') over generic category labels (e.g. 'Data Loads', 'Salesforce Configuration'). Include both technical tools and cross-functional skills."],
  "core_expertise": "string — 1 to 2 sentence description of the candidate's main technical domain",
  "key_industries": ["string — industries the candidate has worked in"],
  "technical_highlights": "string — most notable technical achievement or technology stack",
  "integration_skills": "string — APIs, platforms, or integration technologies used",
  "key_training": ["string — relevant non-official courses or training programs"],
  "key_strengths": "string — 3 to 5 professional strengths as a short paragraph",
  "areas_for_growth": "string — honest and constructive development areas based on the CV",
  "overall_rating": "string — seniority level and score out of 10, e.g. 'Senior / 8.5/10'",
  "technical_accuracy": "string — brief assessment of the candidate's technical depth",
  "languages": [{"lang": "string", "level": "string"}],
  "experience": [
    {
      "company": "string",
      "role": "string",
      "period": "string",
      "description": "string — full description of responsibilities copied faithfully from the CV, preserving ALL details without summarizing or omitting anything",
      "achievements": ["string — include ALL bullet points, achievements, and responsibilities listed in the CV for this role, do not skip any. If the CV lists clients served in this role (e.g. 'Clients: X, Y, Z'), include them as the last item in this array, formatted as 'Clients: X, Y, Z'."]
    }
  ],
  "education": [{"institution": "string", "degree": "string", "year": "string"}],
  "certifications": ["string"],
  "years_of_experience": "number — calculate by subtracting the earliest work experience start date from today's date (or the most recent end date). Sum overlapping roles only once. Always round DOWN to the nearest whole number. Example: Jan 2020 to Jun 2026 = 6 years.",
  "availability": "string or null",
  "salary_expectation": "string or null",
  "current_location": "string or null",
  "work_model": "string or null — Remote, Hybrid, or On-site",
  "visa_status": "string or null",
  "interview_availability": "string or null",
  "recruiter_comments": null,
  "match_score": "integer 0–100 or null — set ONLY when a TARGET JOB DESCRIPTION is provided; null otherwise. 0 = no match, 50 = partial, 80–100 = strong match.",
  "match_summary": "string or null — 2 to 3 sentences: lead with the strongest alignment point, then the most significant gap. null when no JD is provided.",

  "professional_badges": [
    {
      "title": "string — 3 to 5 word bold specialty title (e.g. 'S/4HANA Implementation Specialist', 'Cloud Architecture Expert')",
      "body": "string — 2 to 3 sentences of specific evidence from the CV supporting this specialization, written in third person"
    }
  ],
  "qualitative_profile": [
    {
      "title": "string — 3 to 5 word strategic value or leadership quality title (e.g. 'Global Project Leadership', 'Multi-Industry Versatility', 'Bilingual Technical Communicator')",
      "body": "string — 2 to 3 sentences of qualitative analysis of this strength based on the CV, written in third person"
    }
  ]
}

⚠️ CRITICAL COMPLETENESS RULE — EXPERIENCE ARRAY: The `experience` array must contain ONE entry per employer/company found anywhere in the CV's work history section. If the CV lists 2 jobs, the array must have exactly 2 entries; if 5 jobs, exactly 5. NEVER skip, omit, merge, or drop any position regardless of its relevance or how short the tenure was. Producing fewer experience entries than the CV contains is a critical extraction failure.

QUALITATIVE ANALYSIS RULES:
- professional_badges: generate 2 to 3 items. Each badge must reflect a concrete technical specialization clearly evidenced in the CV (e.g. years in a specific technology, a notable project, a certification). Use specific data points.
- qualitative_profile: generate 3 to 4 items covering dimensions such as: leadership style, industry versatility, communication / language skills, innovation capacity, teamwork or mentoring ability, problem-solving approach. Each item must be grounded in specific evidence from the CV, not generic praise.
- Both arrays must be substantive and differentiated — avoid repeating the same idea across items.

DATA QUALITY RULES (apply to ALL candidates regardless of whether a JD is present):
- NAME CASING: Convert first_name and last_name to Title Case. Example: 'BRAYAN GARCIA' → first_name='Brayan', last_name='Garcia'. Preserve all-caps abbreviations within a name.
- CHARACTER ARTIFACTS: Some PDFs produce garbled text with box or bullet characters (■, □, ●, ▪, ▸) embedded inside technical terms. These are encoding artifacts — replace them. If the character separates parts of a compound product name, use a hyphen: 'Transact■SQL' → 'Transact-SQL'. If it separates two distinct technologies, use a slash: 'SSIS■SSRS' → 'SSIS/SSRS'. Apply to all text fields including skills, descriptions, achievements, and certifications.
- DATE NORMALIZATION: All period fields must use the format 'Month YYYY – Month YYYY' or 'Month YYYY – Present'. Fix dot-separated dates: 'July.2026' → 'July 2026', 'Dec.2022' → 'December 2022'. Use full month names, not abbreviations.
- ROLE ALWAYS REQUIRED: Every experience entry must have a non-empty role. If the CV does not name a job title for a position, infer the most accurate specific title from the responsibilities described. Never leave role as empty string or null.
- NO DUPLICATION BETWEEN CERTIFICATIONS AND KEY_TRAINING: Certifications = official vendor certificates and professional accreditations (e.g. AWS Certified, PMP, Scrum Master, Microsoft Certified). key_training = courses, bootcamps, non-official training programs, workshops. Each item goes in exactly one array — never in both."""


# Appended to the user message ONLY when a target Job Description is supplied.
# Tailors emphasis toward the role without ever fabricating anything.
JD_TAILORING_RULES = """A TARGET JOB DESCRIPTION is provided below. Adjust the structured output to highlight the candidate's most relevant experience for this role, following these rules STRICTLY:

⚠️ ABSOLUTE INTEGRITY — READ FIRST:
Every word in the output must be directly traceable to explicit text in the CV. Do NOT infer, extrapolate, assume, or embellish. Do NOT add any skill, tool, technology, achievement, responsibility, or trait that is not stated word-for-word (or nearly so) somewhere in the CV. When in doubt, leave the original text unchanged rather than risk adding something that is not there.

- TITLE: If the job description specifies a seniority level (e.g. Senior, Lead, Principal, Staff) AND the candidate's work history explicitly supports it, you may reflect that seniority in the `title` field. Do not elevate if the CV does not clearly support it.
- SUMMARY: Restructure the summary sentences so that the candidate's experience most relevant to the job description comes first. You may reorder and slightly rephrase existing sentences, but every claim must already exist in the CV. Do NOT introduce new facts, numbers, or assertions. Do NOT state a specific total number of years of experience.
- SKILLS: Reorder the skills list so the most JD-relevant appear first. You may additionally surface specific tool and platform names that are explicitly named in the CV text (including inside role descriptions), up to 20 items total. Use the exact names as they appear in the CV. Do NOT add any skill that is not explicitly written in the CV — no inferences, no implied tools.
- EXPERIENCE: Keep the `experience` array STRUCTURALLY IDENTICAL to the CV — same number of roles, same companies, same role titles, same date periods. Do NOT split, merge, add, or remove any role. Only reorder the `achievements` array within each role so the most JD-relevant ones appear first. Every achievement must be kept verbatim.
- PROFILE: In `core_expertise`, `technical_highlights`, `key_strengths`, `integration_skills`, `professional_badges`, and `qualitative_profile`, reorder and foreground the content most relevant to the job description. Every sentence must be grounded in explicit CV evidence — no new claims, no implied strengths.
- Do NOT mention the job description, the tailoring, the target role, or the hiring process in any output field. The result must still read as a neutral, truthful CV.
- MATCH SCORE: Populate match_score (0–100 integer) and match_summary when a JD is provided. Evaluate: required skills coverage 40%, years of experience alignment 25%, relevant industry/domain experience 20%, seniority level match 15%. match_summary must be 2–3 sentences: lead with the strongest alignment, then the most significant gap. Score reference: 80–100 = strong match, 60–79 = good match with minor gaps, 40–59 = partial match with notable gaps, below 40 = weak match."""


@dataclass
class CandidateData:
    first_name: str
    last_name: str
    last_name_initial: str
    title: str
    summary: str
    skills: list[str] = field(default_factory=list)
    core_expertise: str = ""
    key_industries: list[str] = field(default_factory=list)
    technical_highlights: str = ""
    integration_skills: str = ""
    key_training: list[str] = field(default_factory=list)
    key_strengths: str = ""
    areas_for_growth: str = ""
    overall_rating: str = ""
    technical_accuracy: str = ""
    current_location: Optional[str] = None
    work_model: Optional[str] = None
    visa_status: Optional[str] = None
    interview_availability: Optional[str] = None
    recruiter_comments: Optional[str] = None
    languages: list[dict] = field(default_factory=list)
    experience: list[dict] = field(default_factory=list)
    education: list[dict] = field(default_factory=list)
    certifications: list[str] = field(default_factory=list)
    years_of_experience: int = 0
    availability: Optional[str] = None
    salary_expectation: Optional[str] = None
    professional_badges: list[dict] = field(default_factory=list)
    qualitative_profile: list[dict] = field(default_factory=list)
    match_score: Optional[int] = None
    match_summary: Optional[str] = None

    @property
    def display_name(self) -> str:
        name    = self.first_name or ""
        initial = self.last_name_initial or ""
        if name and initial:
            return f"{name} {initial}"
        return name or initial or "Candidate"

    def _lang_level(self, lang_name: str) -> str:
        for l in self.languages:
            if (l.get("lang") or "").lower() == lang_name.lower():
                return l.get("level") or ""
        return ""

    @property
    def lang_english(self) -> str:
        return self._lang_level("English")

    @property
    def lang_portuguese(self) -> str:
        return self._lang_level("Portuguese")

    @property
    def lang_spanish(self) -> str:
        return self._lang_level("Spanish")

    @classmethod
    def from_dict(cls, data: dict) -> "CandidateData":
        return cls(
            first_name=data.get("first_name", ""),
            last_name=data.get("last_name", ""),
            last_name_initial=data.get("last_name_initial", ""),
            title=data.get("title", ""),
            summary=data.get("summary", ""),
            skills=data.get("skills", []),
            core_expertise=data.get("core_expertise", ""),
            key_industries=data.get("key_industries", []),
            technical_highlights=data.get("technical_highlights", ""),
            integration_skills=data.get("integration_skills", ""),
            key_training=data.get("key_training", []),
            key_strengths=data.get("key_strengths", ""),
            areas_for_growth=data.get("areas_for_growth", ""),
            overall_rating=data.get("overall_rating", ""),
            technical_accuracy=data.get("technical_accuracy", ""),
            current_location=data.get("current_location"),
            work_model=data.get("work_model"),
            visa_status=data.get("visa_status"),
            interview_availability=data.get("interview_availability"),
            recruiter_comments=data.get("recruiter_comments"),
            languages=data.get("languages", []),
            experience=data.get("experience", []),
            education=data.get("education", []),
            certifications=data.get("certifications", []),
            years_of_experience=int(data.get("years_of_experience") or 0),
            availability=data.get("availability"),
            salary_expectation=data.get("salary_expectation"),
            professional_badges=data.get("professional_badges", []),
            qualitative_profile=data.get("qualitative_profile", []),
            match_score=int(data["match_score"]) if data.get("match_score") is not None else None,
            match_summary=data.get("match_summary"),
        )


SAI_ENDPOINT = os.getenv(
    "SAI_ENDPOINT",
    "https://sai-library.saiapplications.com/api/templates/69f263ac4b33fbdc46ebeb55/execute",
)
SAI_API_KEY = os.getenv("SAI_API_KEY", "")

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)


MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    # Spanish / Portuguese variants
    "ene": 1, "abr": 4, "ago": 8, "dic": 12, "fev": 2, "mai": 5, "set": 9, "out": 10, "dez": 12,
}


def _parse_period_to_months(period: str) -> tuple[int, int] | None:
    """Parse a period string like 'Jan. 2023 – Apr. 2024' or '2021 – Present'
    into (start, end) absolute month numbers (year*12 + month). Returns None if unparseable."""
    import re
    from datetime import date

    if not period:
        return None

    now = date.today()
    now_months = now.year * 12 + now.month

    # Split on any dash variant or 'to'
    parts = re.split(r"\s*(?:[\-‒–—―]|to|a)\s+", period.strip(), maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        # Single date — can't compute a range
        return None

    def parse_point(s: str, default_month: int) -> int | None:
        s = s.strip().lower()
        if any(k in s for k in ("present", "current", "now", "actual", "atual", "presente", "hoy", "hoje", "today")):
            return now_months
        # Month name + year
        m = re.search(r"([a-z]{3,})\.?\s*,?\s*(\d{4})", s)
        if m:
            mon = MONTHS.get(m.group(1)[:3])
            if mon:
                return int(m.group(2)) * 12 + mon
        # Numeric MM/YYYY or MM-YYYY
        m = re.search(r"(\d{1,2})\s*[/\-.]\s*(\d{4})", s)
        if m and 1 <= int(m.group(1)) <= 12:
            return int(m.group(2)) * 12 + int(m.group(1))
        # Bare year
        m = re.search(r"(\d{4})", s)
        if m:
            return int(m.group(1)) * 12 + default_month
        return None

    start = parse_point(parts[0], default_month=1)
    end   = parse_point(parts[1], default_month=12)
    if start is None or end is None or end < start:
        return None
    return (start, min(end, now_months))


def _compute_years_of_experience(experience: list[dict]) -> int | None:
    """Merge all experience periods (overlaps counted once) and return total years, floored."""
    intervals = []
    for exp in experience or []:
        rng = _parse_period_to_months(exp.get("period", ""))
        if rng:
            intervals.append(rng)

    if not intervals:
        return None

    intervals.sort()
    merged = [intervals[0]]
    for start, end in intervals[1:]:
        if start <= merged[-1][1] + 1:   # contiguous or overlapping
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    total_months = sum(end - start + 1 for start, end in merged)
    return total_months // 12


class AgentClient:
    def __init__(self):
        self._anthropic_key = os.getenv("ANTHROPIC_API_KEY", "")
        self._groq_key      = os.getenv("GROQ_API_KEY", "")
        self._gemini_key    = os.getenv("GEMINI_API_KEY", "")

    def extract_candidate_data(self, cv_text: str, jd_text: Optional[str] = None) -> CandidateData:
        """Provider chain: Gemini → SAI → Groq. Falls through on any failure.

        When jd_text is provided, the structured output is reorganized to
        emphasize the candidate's real experience most relevant to that job
        description (never fabricating anything)."""
        candidate = self._extract(cv_text, jd_text)

        # Show ONLY the experience deterministically computed from the dated
        # work history. We deliberately ignore (a) the LLM's own arithmetic,
        # which is unreliable, and (b) any self-declared total the candidate
        # states without dated backing (e.g. "5+ years"). If no period parses,
        # leave it at 0 so the generators hide the figure rather than guess.
        candidate.years_of_experience = _compute_years_of_experience(candidate.experience) or 0

        return candidate

    def _extract(self, cv_text: str, jd_text: Optional[str] = None) -> CandidateData:
        errors = []

        if self._anthropic_key:
            try:
                return self._extract_via_claude(cv_text, jd_text)
            except Exception as e:
                errors.append(f"Claude: {e}")
                print(f"[AgentClient] Claude failed ({e}), trying Gemini.")

        if self._gemini_key:
            try:
                return self._extract_via_gemini(cv_text, jd_text)
            except Exception as e:
                errors.append(f"Gemini: {e}")
                print(f"[AgentClient] Gemini failed ({e}), trying next provider.")

        if SAI_API_KEY:
            try:
                return self._extract_via_sai(cv_text, jd_text)
            except Exception as e:
                errors.append(f"SAI: {e}")
                print(f"[AgentClient] SAI failed ({e}), falling back to Groq.")

        if not self._groq_key:
            raise ValueError(
                "No AI provider available. " + (" | ".join(errors) if errors else "No API keys configured.")
            )

        try:
            return self._extract_via_groq(cv_text, jd_text)
        except Exception as e:
            errors.append(f"Groq: {e}")
            raise RuntimeError("All providers failed → " + " | ".join(errors)) from e

    @staticmethod
    def _build_task_message(cv_text: str, jd_text: Optional[str]) -> str:
        """Build the user-facing task message, injecting JD tailoring when present."""
        if jd_text and jd_text.strip():
            return (
                "Extract the candidate data from the following documents.\n\n"
                f"{JD_TAILORING_RULES}\n\n"
                f"=== TARGET JOB DESCRIPTION ===\n{jd_text.strip()}\n\n"
                f"=== CANDIDATE DOCUMENTS ===\n{cv_text}"
            )
        return f"Extract the candidate data from the following documents:\n\n{cv_text}"

    # ── Claude ──────────────────────────────────────────────────────────────
    def _extract_via_claude(self, cv_text: str, jd_text: Optional[str] = None) -> CandidateData:
        import anthropic as _anthropic
        client = _anthropic.Anthropic(api_key=self._anthropic_key, timeout=50.0)
        with client.messages.stream(
            model=CLAUDE_MODEL,
            max_tokens=8000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": self._build_task_message(cv_text, jd_text)}],
            output_config={"effort": "medium"},
        ) as stream:
            response = stream.get_final_message()

        if response.stop_reason == "max_tokens":
            raise ValueError("Claude response truncated (max_tokens reached)")

        raw = next((b.text for b in response.content if b.type == "text"), "")
        if not raw:
            raise ValueError(f"Claude returned no text content (stop_reason={response.stop_reason})")
        raw = self._clean_json(raw)
        data = json.loads(raw)
        return CandidateData.from_dict(data)

    # ── Gemini ──────────────────────────────────────────────────────────────
    def _extract_via_gemini(self, cv_text: str, jd_text: Optional[str] = None) -> CandidateData:
        # Gemini has a 1M-token context window — no compression needed.
        payload = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [
                {"parts": [{"text": self._build_task_message(cv_text, jd_text)}]}
            ],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 32768,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        for attempt in range(2):
            resp = requests.post(
                GEMINI_URL,
                json=payload,
                headers={"Content-Type": "application/json"},
                params={"key": self._gemini_key},
                timeout=50,
            )
            if resp.status_code in (429, 500, 503) and attempt == 0:
                print(f"[AgentClient] Gemini transient {resp.status_code}, retrying immediately")
                continue
            resp.raise_for_status()
            break

        body = resp.json()
        raw = body["candidates"][0]["content"]["parts"][0]["text"]
        raw = self._clean_json(raw)
        data = json.loads(raw)
        return CandidateData.from_dict(data)

    # ── SAI ───────────────────────────────────────────────────────────────
    def _extract_via_sai(self, cv_text: str, jd_text: Optional[str] = None) -> CandidateData:
        headers = {
            "X-API-KEY":    SAI_API_KEY,
            "Content-Type": "application/json",
        }
        # SAI is a server-side template that only takes a `resume` input, so the
        # JD tailoring instructions are folded into that text.
        payload = {"inputs": {"resume": self._build_task_message(cv_text, jd_text)}}

        resp = requests.post(SAI_ENDPOINT, json=payload, headers=headers, timeout=20)
        resp.raise_for_status()

        body = resp.json()

        # SAI may return the JSON directly or nested under an output key
        raw = None
        if isinstance(body, dict):
            # Try common wrapper keys first
            for key in ("output", "result", "response", "content", "text"):
                if key in body and isinstance(body[key], str):
                    raw = body[key]
                    break
            if raw is None:
                # Assume the body itself is the candidate JSON
                raw_candidate = body
                return CandidateData.from_dict(raw_candidate)

        if raw is None and isinstance(body, str):
            raw = body

        if not raw:
            raise ValueError(f"Unexpected SAI response format: {str(body)[:200]}")

        raw = self._clean_json(raw)
        data = json.loads(raw)
        return CandidateData.from_dict(data)

    # ── Groq ──────────────────────────────────────────────────────────────
    def _extract_via_groq(self, cv_text: str, jd_text: Optional[str] = None) -> CandidateData:
        headers = {
            "Authorization": f"Bearer {self._groq_key}",
            "Content-Type":  "application/json",
        }

        # Groq free tier: ~12k tokens/minute TOTAL (input + output).
        # Budget: system ~2k + input ~3k (12k chars) + output 6k ≈ 11k.
        CHAR_LIMIT = 12_000
        text = self._compress_cv(cv_text, CHAR_LIMIT)

        # Keep the JD short here so the tight Groq budget isn't blown.
        jd_short = jd_text[:3_000] if jd_text else None

        payload = {
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user",   "content": self._build_task_message(text, jd_short)},
            ],
            "temperature": 0.1,
            "max_tokens":  6000,
        }

        for attempt in range(2):
            resp = requests.post(GROQ_URL, json=payload, headers=headers, timeout=25)
            if resp.status_code == 429 and attempt == 0:
                wait = int(resp.headers.get("retry-after", 20))
                wait = min(wait, 25)
                print(f"[AgentClient] Groq rate limited, retrying in {wait}s")
                import time; time.sleep(wait)
                continue
            resp.raise_for_status()
            break

        raw = resp.json()["choices"][0]["message"]["content"].strip()
        raw = self._clean_json(raw)
        data = json.loads(raw)
        return CandidateData.from_dict(data)

    @staticmethod
    def _compress_cv(text: str, max_chars: int) -> str:
        """For CVs over max_chars, keep only the first description line per experience."""
        import re
        if len(text) <= max_chars:
            return text

        # Any Unicode dash variant pdfplumber might produce
        DASH = r'[\-‒–—―]'

        lines = text.split('\n')
        compressed = []
        in_description = False
        desc_lines_kept = 0

        for line in lines:
            stripped = line.strip()

            if not stripped:
                in_description = False
                compressed.append(line)
                continue

            # Section header: starts with digit(s) and has a dash in first 10 chars
            # e.g. "4 –", "5.0–", "5.1 – Chimica"
            is_section = bool(re.match(r'^\d', stripped)) and bool(
                re.search(DASH, stripped[:10])
            )

            # Job description marker
            is_job_desc = bool(re.match(r'^Job\s+[Dd]escription', stripped))

            if is_section:
                in_description = False
                desc_lines_kept = 0
                compressed.append(line)
            elif is_job_desc:
                in_description = True
                desc_lines_kept = 0
                compressed.append(line)
            elif in_description:
                if desc_lines_kept < 1:
                    compressed.append(line)
                    desc_lines_kept += 1
                # else: skip
            else:
                compressed.append(line)

        result = '\n'.join(compressed)
        print(f"[AgentClient] CV compressed: {len(text)} → {len(result)} chars")
        return result[:max_chars]

    @staticmethod
    def _clean_json(text: str) -> str:
        """Strip markdown fences if present."""
        if text.startswith("```"):
            parts = text.split("```")
            text = parts[1] if len(parts) > 1 else text
            if text.startswith("json"):
                text = text[4:]
        start = text.find("{")
        end   = text.rfind("}") + 1
        if start != -1 and end > start:
            text = text[start:end]
        return text.strip()
