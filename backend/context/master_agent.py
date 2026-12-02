"""
Context Master Agent — Phase 1: Cultural Context.
Orchestrates location resolution, context packaging, Cultural Context Agent execution,
quality evaluation, bounded retries (MAX_ATTEMPTS = 3), and card transformation.
"""
import json
import logging
import re
import uuid
from typing import Dict, Any, List, Optional, Tuple
from sqlalchemy.orm import Session

from db import Project, Source, Card, ProgramItem, ProgramQuestion, SiteAnalysisCache, utc_now
from llm.provider import get_llm_generator, get_deepseek_client
from context.models import ContextRun, ContextCard, ContextSource, ContextCardImage
from context.prompts.context_master import CONTEXT_MASTER_SYSTEM_PROMPT
from context.registry import get_knowledge_set, is_knowledge_set_enabled
from context.agents.cultural_context import CulturalContextAgent

logger = logging.getLogger(__name__)

MAX_RESEARCH_ATTEMPTS = 3


class ContextMasterAgent:
    """
    Context Master Agent (Qwen orchestration + DeepSeek evaluation fallback).
    Enforces Phase 1 scope (Cultural Context only) and hard 3-attempt limit.
    """

    def __init__(self, db: Session, cancel_checker=None):
        self.db = db
        self.cancel_checker = cancel_checker or (lambda: False)

    def _check_cancelled(self):
        if self.cancel_checker():
            raise RuntimeError("Context generation cancelled by user")

    @staticmethod
    def _chunk_text(text: str, chunk_size: int = 12000, overlap: int = 400) -> List[str]:
        """Split long document text into overlapping chunks so zero characters are skipped."""
        cleaned = (text or "").strip()
        if not cleaned:
            return []
        if len(cleaned) <= chunk_size:
            return [cleaned]
        chunks: List[str] = []
        start = 0
        step = max(1, chunk_size - overlap)
        while start < len(cleaned):
            chunks.append(cleaned[start : start + chunk_size])
            if start + chunk_size >= len(cleaned):
                break
            start += step
        return chunks

    def _distill_large_document_chunks(self, file_name: str, origin: str, raw_text: str) -> str:
        """Read every chunk of an oversized (>80k total) document so no section is dropped."""
        chunks = self._chunk_text(raw_text, chunk_size=12000, overlap=400)
        if len(chunks) <= 1:
            return raw_text

        distilled_parts: List[str] = []
        try:
            ds = get_deepseek_client()
            for idx, chunk in enumerate(chunks, start=1):
                res = ds.chat(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Extract ALL factual, location, user, cultural, material, brief, and constraint details "
                                "from this document chunk faithfully without inventing or omitting any specifics."
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"File: {file_name} (origin={origin}, chunk {idx}/{len(chunks)})\n\n{chunk}",
                        },
                    ],
                    temperature=0.1,
                    max_tokens=1500,
                    thinking=False,
                )
                summary = (res.get("content") or "").strip()
                distilled_parts.append(f"[Chunk {idx}/{len(chunks)}] {summary or chunk[:2000]}")
            return "\n\n".join(distilled_parts)
        except Exception as exc:
            logger.warning(f"Chunked distillation fallback for {file_name}: {exc}")
            # Preserve head/middle/tail coverage across all chunks if LLM distillation fails
            per_chunk = max(800, 12000 // len(chunks))
            return "\n\n".join(
                f"[Chunk {idx}/{len(chunks)}] {c[:per_chunk]}" for idx, c in enumerate(chunks, start=1)
            )

    def resolve_location(
        self,
        project: Project,
        sources: List[Source],
        cards: List[Card],
        architect_local_knowledge: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], str]:
        """
        Consolidate project location from Project record, OSM SiteAnalysisCache,
        Brief cards, Sources, and Architect notes. Never assumes project name = location.
        """
        osm_cache = (
            self.db.query(SiteAnalysisCache)
            .filter(SiteAnalysisCache.project_id == project.id)
            .order_by(SiteAnalysisCache.fetched_at.desc())
            .first()
        )

        image_exts = {"jpg", "jpeg", "png", "webp", "gif"}
        doc_location_excerpts = []
        for s in sources:
            if (s.file_type or "").lower() in image_exts or not s.extracted_text:
                continue
            txt = s.extracted_text.strip()
            chunks = self._chunk_text(txt, chunk_size=8000, overlap=300)
            for idx, ch in enumerate(chunks, start=1):
                if len(chunks) == 1 or any(
                    k in ch.lower()
                    for k in ("location", "site", "city", "address", "district", "region", "plot", "maps.app", "google.com/maps", "http", "lat", "lon")
                ):
                    doc_location_excerpts.append({
                        "file_name": s.file_name,
                        "chunk": f"{idx}/{len(chunks)}",
                        "excerpt": ch,
                    })

        brief_loc_cards = [
            {"title": c.title, "content": c.content[:600]}
            for c in cards[:100]
            if any(k in (c.title + " " + c.content).lower() for k in ("location", "site", "city", "address", "district", "region", "plot"))
        ][:15]

        # If raw document clues are large, map-reduce them in <=12,000-char batches so Qwen (16k ctx) never overflows
        if sum(len(d["excerpt"]) for d in doc_location_excerpts) > 12000:
            extracted_clues: List[str] = []
            batch: List[Dict[str, Any]] = []
            batch_chars = 0
            qwen = get_llm_generator()

            def _flush_batch(items: List[Dict[str, Any]]):
                if not items:
                    return
                b_prompt = (
                    "Extract ONLY location clues (cities, addresses, coordinates, Google Maps links, site names, contradictions) "
                    "from these document excerpts as concise bullet lines. Do not omit any location clue.\n\n"
                    + json.dumps(items, default=str)
                )
                try:
                    b_res = qwen.run(b_prompt, max_tokens=600, temperature=0.1)
                    txt_out = (b_res["replies"][0] or "").strip()
                    if txt_out:
                        extracted_clues.append(txt_out[:2500])
                except Exception as b_exc:
                    logger.warning(f"Location clue batch extraction warning: {b_exc}")

            for item in doc_location_excerpts:
                item_len = len(item["excerpt"])
                if batch and batch_chars + item_len > 12000:
                    _flush_batch(batch)
                    batch = []
                    batch_chars = 0
                batch.append({"file_name": item["file_name"], "chunk": item["chunk"], "excerpt": item["excerpt"][:12000]})
                batch_chars += item_len
            _flush_batch(batch)
            doc_clues_for_prompt: Any = extracted_clues
        else:
            doc_clues_for_prompt = doc_location_excerpts

        auto_coords = None
        if not osm_cache:
            candidate_url = next(
                (
                    val.strip()
                    for val in (project.site_url or "", project.location or "")
                    if isinstance(val, str) and val.strip().lower().startswith(("http://", "https://"))
                ),
                None,
            )
            if candidate_url:
                try:
                    from services.osm_site_analysis import OSMSiteAnalysisService
                    geo = OSMSiteAnalysisService().geocode_location(candidate_url)
                    if geo and len(geo) >= 2:
                        auto_coords = {"lat": geo[0], "lon": geo[1]}
                except Exception as geo_exc:
                    logger.warning(f"Auto-geocode fallback in resolve_location failed: {geo_exc}")

        location_clues = {
            "project_location_field": project.location,
            "site_url": project.site_url,
            "project_description": project.description,
            "osm_coordinates": (
                {"lat": osm_cache.latitude, "lon": osm_cache.longitude}
                if osm_cache
                else auto_coords
            ),
            "brief_location_cards": brief_loc_cards,
            "raw_document_location_clues": doc_clues_for_prompt,
            "architect_local_knowledge": architect_local_knowledge or "",
        }

        # Deterministic baseline in case LLM call fails
        raw_loc = (project.location or "").strip()
        is_explicit_text_loc = bool(raw_loc and not raw_loc.lower().startswith(("http://", "https://")))
        fallback_confidence = "CONFIRMED" if (is_explicit_text_loc or osm_cache or auto_coords) else "INSUFFICIENT"
        fallback_record = {
            "site_name": project.name,
            "address": raw_loc or None,
            "locality": None,
            "city": raw_loc if is_explicit_text_loc else None,
            "district_or_region": None,
            "state": None,
            "country": None,
            "coordinates": (
                {"lat": osm_cache.latitude, "lon": osm_cache.longitude}
                if osm_cache
                else auto_coords
            ),
            "location_description": raw_loc or "Location not explicitly specified in project metadata.",
            "confidence_status": fallback_confidence,
            "supporting_sources": ["Project metadata"] + (["OpenStreetMap SiteAnalysisCache"] if osm_cache else (["Auto-geocoded site URL"] if auto_coords else [])),
            "unresolved_location_questions": [] if (is_explicit_text_loc or auto_coords) else ["Confirm exact city, locality, and site address with the architect."],
        }

        prompt = f"""Resolve the actual project location from the DATA below.
Do NOT assume the project name identifies the site location.
Never fabricate coordinates, addresses, or locality names.
IMPORTANT (BUG-028): If project_location_field contains an explicit non-URL city, region, or address provided by the architect (e.g. "Hyderabad, India"), or if osm_coordinates are present, treat the location as CONFIRMED or PARTIALLY_CONFIRMED unless another source names a different specific city. Generic competition wording (e.g. "choose any urban site") in the brief does NOT invalidate an explicit location entered in project_location_field.
Return ONLY valid JSON:
{{
  "site_name": "string or null",
  "address": "string or null",
  "locality": "string or null",
  "city": "string or null",
  "district_or_region": "string or null",
  "state": "string or null",
  "country": "string or null",
  "coordinates": {{"lat": "...", "lon": "..."}} or null,
  "location_description": "concise summary",
  "confidence_status": "CONFIRMED | PARTIALLY_CONFIRMED | AMBIGUOUS | INSUFFICIENT",
  "supporting_sources": ["list of inputs confirming location"],
  "unresolved_location_questions": ["list of any contradictions or missing details"]
}}

LOCATION CLUES (DATA):
{json.dumps(location_clues, indent=2, default=str)}
"""
        try:
            qwen = get_llm_generator()
            res = qwen.run(f"{CONTEXT_MASTER_SYSTEM_PROMPT}\n\n{prompt}", max_tokens=1200, temperature=0.1)
            raw = (res["replies"][0] or "").strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                parsed = json.loads(match.group(0))
                conf = parsed.get("confidence_status") or fallback_confidence
                return parsed, conf
        except Exception as exc:
            logger.warning(f"Qwen location resolution fell back to deterministic record: {exc}")

        return fallback_record, fallback_confidence

    def build_project_package(
        self,
        project: Project,
        resolved_location: Dict[str, Any],
        location_confidence: str,
        architect_local_knowledge: Optional[str] = None,
        uploaded_images: Optional[List[Dict[str, Any]]] = None,
        focus_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Consolidate relevant Brief, Program, Sources, and Architect notes for Agent 1."""
        cards = (
            self.db.query(Card)
            .filter(Card.project_id == project.id, Card.status != "rejected")
            .order_by(Card.created_at.desc())
            .limit(200)
            .all()
        )
        program_items = (
            self.db.query(ProgramItem)
            .filter(ProgramItem.project_id == project.id)
            .limit(200)
            .all()
        )
        program_questions = (
            self.db.query(ProgramQuestion)
            .filter(ProgramQuestion.project_id == project.id, ProgramQuestion.status == "ANSWERED")
            .limit(100)
            .all()
        )
        all_sources = (
            self.db.query(Source)
            .filter(Source.project_id == project.id)
            .limit(100)
            .all()
        )
        image_exts = {"jpg", "jpeg", "png", "webp", "gif"}
        captioned_image_names = {
            (s.file_name or "").lower(): s.description.strip()
            for s in all_sources
            if (s.file_type or "").lower() in image_exts and (s.description or "").strip()
        }

        doc_sources = [
            s for s in all_sources
            if (s.file_type or "").lower() not in image_exts and s.extracted_text
        ]

        brief_context = []
        for c in cards:
            src_doc = (c.source_document or "").strip()
            src_lower = src_doc.lower()
            # Never pass raw uncaptioned Brief image-vision extractions as factual context
            if any(src_lower.endswith(f".{ext}") for ext in image_exts) and src_lower not in captioned_image_names:
                continue
            origin = "CLIENT_MESSAGE" if "client" in src_lower else "BRIEF_DOCUMENT"
            brief_context.append({
                "origin": origin,
                "type": c.card_type,
                "source_document": src_doc or None,
                "title": c.title,
                "content": c.content[:500],
            })

        packaged_images = []
        for s in all_sources:
            if (s.file_type or "").lower() in image_exts:
                cap = (s.description or "").strip() or None
                packaged_images.append({
                    "file_name": s.file_name,
                    "caption": cap,
                    "caption_status": "CAPTIONED" if cap else "Caption requested",
                })
        for img in (uploaded_images or []):
            cap = (img.get("caption") or "").strip() or None
            packaged_images.append({
                "file_name": img.get("file_name") or img.get("image_url"),
                "caption": cap,
                "caption_status": "CAPTIONED" if cap else "Caption requested",
            })

        # Pass 100% of raw document text when total <= 80,000 chars; otherwise distill every chunk so zero data is lost
        total_raw_chars = sum(len((s.extracted_text or "").strip()) for s in doc_sources)
        packaged_docs = []
        for s in doc_sources:
            raw_text = (s.extracted_text or "").strip()
            origin = "CLIENT_MESSAGE" if "client" in (s.file_name or "").lower() else "PROJECT_DOCUMENT"
            if total_raw_chars <= 80000:
                packaged_docs.append({
                    "origin": origin,
                    "file_name": s.file_name,
                    "coverage": "full",
                    "content": raw_text,
                })
            else:
                distilled = self._distill_large_document_chunks(s.file_name, origin, raw_text)
                packaged_docs.append({
                    "origin": origin,
                    "file_name": s.file_name,
                    "coverage": "chunked_full_distillation",
                    "content": distilled,
                })

        return {
            "PROJECT": {
                "project_name": project.name,
                "project_type": project.project_type,
                "project_description": project.description or "",
                "client": project.client or "",
            },
            "LOCATION": {
                "resolved_location": resolved_location,
                "location_confidence": location_confidence,
            },
            "BRIEF_CONTEXT": brief_context,
            "PROGRAM_CONTEXT": {
                "items": [
                    {"name": p.name, "type": p.type, "requirement": (p.requirement or "")[:300]}
                    for p in program_items
                ],
                "answered_questions": [
                    {"question": q.question, "answer": q.answer}
                    for q in program_questions
                ],
            },
            "ARCHITECT_LOCAL_KNOWLEDGE": {
                "notes": architect_local_knowledge or "",
                "focus_notes": focus_notes or "",
            },
            "UPLOADED_DOCUMENTS": packaged_docs,
            "UPLOADED_IMAGES": packaged_images,
            "EXISTING_CARDS": [
                {
                    "id": ec.id,
                    "aspect_key": ec.sub_aspect_key,
                    "title": ec.title,
                    "register": ec.research_register,
                    "is_architect_created": ec.run_id is None,
                    "is_architect_edited": (
                        ec.run_id is None
                        or "architect_edited" in (ec.tags or [])
                        or bool(ec.architect_notes)
                    ),
                }
                for ec in self.db.query(ContextCard)
                .filter(
                    ContextCard.project_id == project.id,
                    ContextCard.knowledge_set_id == "cultural_context",
                    ContextCard.is_deleted == False,
                )
                .limit(60)
                .all()
            ],
        }

    def evaluate_research(
        self,
        agent_output: Dict[str, Any],
        resolved_location: Dict[str, Any],
        project_type: str,
        architect_local_knowledge: Optional[str] = None,
    ) -> Tuple[str, List[str], str]:
        """
        Evaluate dynamic Cultural Context cards (one idea per card, 8 aspect lenses).
        Returns (decision: ACCEPTED|ACCEPTED_WITH_GAPS|RETRY, issues: list, targeted_feedback: str).
        """
        cards_out = agent_output.get("cards") or []

        issues: List[str] = []
        if not cards_out:
            issues.append("No Cultural Context cards were produced.")

        seen_titles = set()
        opened_urls = set()
        for t in (agent_output.get("research_trace") or []):
            if t.get("tool_name") == "deepseek_read_url" and t.get("success"):
                if t.get("retrieved_url"):
                    opened_urls.add(str(t["retrieved_url"]).strip())
                if t.get("requested_url"):
                    opened_urls.add(str(t["requested_url"]).strip())

        conf_rank = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}
        forbidden_rx = re.compile(
            r"\b(should|must|need to|ought to|has to|recommended|best|ideal|optimal|appropriate|inappropriate|respectful|authentic|locals prefer)\b",
            re.IGNORECASE,
        )
        seo_reject_rx = re.compile(
            r"(tripadvisor\.|lonelyplanet\.|culturetrip\.|holidify\.|thrillophilia\.|viator\.|getyourguide\.)",
            re.IGNORECASE,
        )
        plan_ids = {
            str(q.get("id")).strip()
            for q in (agent_output.get("research_plan") or [])
            if isinstance(q, dict) and q.get("id")
        }

        for idx, c in enumerate(cards_out):
            title = (c.get("title") or "").strip()
            content = (c.get("content") or "").strip()
            reg = (c.get("research_register") or "DOCUMENTED").upper()
            if not title or not content:
                issues.append("One or more cards have an empty title or content.")
            if len(title.split()) > 5:
                issues.append(f"Card title exceeds 5 words: '{title}'")
            if len(content.split()) > 75:
                issues.append(f"Card '{title}' exceeds 70-word body limit ({len(content.split())} words).")
            if idx == 0 and "documented" not in content.lower():
                issues.append("First card must state the place's documentation level (well/partly/thinly documented).")

            rq = str(c.get("research_question") or "").strip()
            if plan_ids and rq and rq not in plan_ids:
                issues.append(f"R15.6 violation: card '{title}' references unknown research_question '{rq}'.")

            if reg == "DOCUMENTED":
                srcs = [s for s in (c.get("sources") or []) if isinstance(s, dict)]
                urls = [str(s.get("url") or "").strip() for s in srcs if str(s.get("url") or "").strip().startswith("http")]
                if not urls:
                    issues.append(f"DOCUMENTED card '{title}' lacks a source URL.")
                elif opened_urls and not any(u in opened_urls for u in urls):
                    issues.append(f"DOCUMENTED card '{title}' cites a URL not opened via deepseek_read_url.")
                if any(seo_reject_rx.search(u) for u in urls):
                    issues.append(f"R7.10 violation: DOCUMENTED card '{title}' cites SEO/aggregator source.")
                lanes = [s.get("lane") for s in srcs if s.get("lane") is not None]
                if lanes and all(l == 5 for l in lanes):
                    issues.append(f"R4.8 violation: DOCUMENTED card '{title}' cannot rely solely on Lane 5 sources.")
                if lanes and all(l == 3 for l in lanes):
                    distinct_urls = {u.lower() for u in urls}
                    if len(distinct_urls) < 2:
                        issues.append(f"R7.4 violation: DOCUMENTED card '{title}' with only Lane 3 sources requires >= 2 independent sources.")

            # Rulebook v3 checks (R11.4, R11.8, R11.11, R12.1, R12.2, R12.7, R12.9)
            inf = c.get("inference")
            if isinstance(inf, dict) and inf:
                if reg == "UNKNOWN":
                    issues.append(f"R11.11 violation: UNKNOWN card '{title}' must not carry an inference.")
                c_conf = conf_rank.get((c.get("confidence") or "MEDIUM").upper(), 2)
                i_conf = conf_rank.get((inf.get("confidence") or "MEDIUM").upper(), 2)
                if i_conf > c_conf:
                    issues.append(f"R11.8 violation: inference confidence exceeds finding confidence on '{title}'.")

                has_evidence = bool((inf.get("evidence") or "").strip())
                has_meaning = bool((c.get("cultural_meaning") or inf.get("cultural_meaning") or "").strip())
                has_interp = bool((inf.get("interpretation") or "").strip())
                dbear = (inf.get("design_bearing") or "").strip()
                has_limits = bool((inf.get("rests_on") or "").strip() and (inf.get("would_change_if") or "").strip())
                if not (has_evidence and has_meaning and has_interp and dbear and has_limits):
                    issues.append(f"R11.4 violation: inference on '{title}' must include all 5 links (evidence, cultural_meaning, interpretation, design_bearing, rests_on/would_change_if).")

                if dbear and not dbear.endswith("?"):
                    issues.append(f"R12.7 violation: design_bearing on '{title}' must end with '?'.")

                stances = [st for st in (inf.get("stances") or []) if isinstance(st, dict)]
                if stances:
                    if len(stances) < 2:
                        issues.append(f"R12.1 violation: '{title}' must provide at least 2 stances when stances are present.")
                    if all(str(st.get("kind") or "").strip().lower() == "continue" for st in stances):
                        issues.append(f"R12.2 violation: '{title}' stances cannot all be 'Continue'.")

                text_to_scan = " ".join([
                    inf.get("interpretation") or "",
                    dbear,
                    " ".join(
                        f"{st.get('description', '')} {st.get('engages_with', '')} {st.get('sets_aside', '')}"
                        for st in stances
                    ),
                ])
                if forbidden_rx.search(text_to_scan):
                    issues.append(f"R12.9 violation: forbidden prescriptive wording in inference/stances on '{title}'.")
            bears_on = (c.get("bears_on") or "").strip()
            if bears_on and forbidden_rx.search(bears_on):
                issues.append(f"R12.9 violation: forbidden prescriptive wording in bears_on on '{title}'.")

            norm_t = title.lower()
            if norm_t in seen_titles:
                issues.append(f"Duplicate card title detected: '{title}'")
            seen_titles.add(norm_t)

        if issues:
            feedback = "Fix structural defects while preserving valid findings: " + "; ".join(issues[:8])
            return "RETRY", issues, feedback

        # DeepSeek / LLM quality gate for location specificity, project awareness, and register honesty
        eval_prompt = f"""Evaluate this dynamic set of Cultural Context cards against REFLECT Context Master criteria:
1. Relevant to resolved location ({json.dumps(resolved_location)}) and connected to project type ({project_type}).
2. One idea per card (<= 5 word title, <= 70 words body), no duplicate cards, ZERO design prescriptions/instructions.
3. Distinguishes DOCUMENTED facts, PATTERN inferences, and UNKNOWNs.
4. Client messages attributed as "The client noted..." (NEVER as architect knowledge). Architect notes attributed as "You noted that..." if provided: "{(architect_local_knowledge or '')[:400]}".
5. No visual interpretation of uncaptioned images.

Return ONLY valid JSON:
{{
  "decision": "ACCEPTED | ACCEPTED_WITH_GAPS | RETRY",
  "issues": ["specific material defects only if RETRY, else empty"],
  "targeted_feedback": "specific instructions on what to fix if RETRY, else empty string"
}}

CARDS OUTPUT ({len(cards_out)} cards):
{json.dumps(cards_out, indent=2, default=str)[:14000]}
"""
        try:
            ds = get_deepseek_client()
            res = ds.chat(
                messages=[
                    {"role": "system", "content": CONTEXT_MASTER_SYSTEM_PROMPT},
                    {"role": "user", "content": eval_prompt},
                ],
                temperature=0.1,
                max_tokens=1500,
                thinking=False,
                response_format={"type": "json_object"},
            )
            match = re.search(r"\{.*\}", res["content"], re.DOTALL)
            if match:
                parsed = json.loads(match.group(0))
                decision = parsed.get("decision", "ACCEPTED")
                if decision not in ("ACCEPTED", "ACCEPTED_WITH_GAPS", "RETRY"):
                    decision = "ACCEPTED"
                return decision, parsed.get("issues") or [], parsed.get("targeted_feedback") or ""
        except Exception as exc:
            logger.warning(f"Evaluator check fell back to structural acceptance: {exc}")

        return "ACCEPTED", [], ""

    def run_cultural_context_generation(
        self,
        project_id: str,
        architect_local_knowledge: Optional[str] = None,
        uploaded_images: Optional[List[Dict[str, Any]]] = None,
        focus_notes: Optional[str] = None,
        progress_cb=None,
    ) -> ContextRun:
        """
        Execute Phase 1 Cultural Context generation with hard MAX_RESEARCH_ATTEMPTS = 3.
        """
        if not is_knowledge_set_enabled("cultural_context"):
            raise RuntimeError("Cultural Context knowledge set is disabled.")

        project = self.db.query(Project).filter(Project.id == project_id).first()
        if not project:
            raise ValueError(f"Project {project_id} not found.")

        self._check_cancelled()
        if progress_cb:
            progress_cb("Resolving project location and consolidating context...", 0)

        sources = self.db.query(Source).filter(Source.project_id == project_id).all()
        cards = self.db.query(Card).filter(Card.project_id == project_id).all()
        resolved_location, loc_confidence = self.resolve_location(
            project, sources, cards, architect_local_knowledge
        )

        if loc_confidence in ("AMBIGUOUS", "INSUFFICIENT"):
            unresolved = resolved_location.get("unresolved_location_questions") or [
                "Conflicting or insufficient location details were found across project inputs."
            ]
            run = ContextRun(
                id=str(uuid.uuid4()),
                project_id=project_id,
                knowledge_set_id="cultural_context",
                status="needs_location_confirmation",
                resolved_location=resolved_location,
                location_confidence=loc_confidence,
                project_context_summary={
                    "project_name": project.name,
                    "project_type": project.project_type,
                },
                attempt_count=0,
                retry_history=[],
                evaluation_result="NEEDS_LOCATION_CONFIRMATION",
                evaluation_issues=unresolved,
                limitations=unresolved,
                local_verification_requirements=["Confirm the exact project city, locality, and site coordinates before running Cultural Context research."],
            )
            self.db.add(run)
            self.db.flush()

            prior_cards = (
                self.db.query(ContextCard)
                .filter(
                    ContextCard.project_id == project_id,
                    ContextCard.knowledge_set_id == "cultural_context",
                    ContextCard.is_deleted == False,
                )
                .all()
            )
            next_version = max([c.version for c in prior_cards], default=0) + 1
            for pc in prior_cards:
                pc.is_deleted = True

            clarification_card = ContextCard(
                id=str(uuid.uuid4()),
                project_id=project_id,
                run_id=run.id,
                knowledge_set_id="cultural_context",
                knowledge_set_name="Cultural Context",
                sub_aspect_key="place_identity",
                display_order=1,
                title="Confirm project site location",
                content=(
                    f"Location is {loc_confidence.lower()}. "
                    + " ".join(str(q) for q in unresolved[:3])
                    + " Confirm the exact site location above before generating Cultural Context cards."
                )[:500],
                research_register="UNKNOWN",
                confidence="LOW",
                version=next_version,
                architect_notes=[],
                tags=["site"],
                is_deleted=False,
            )
            self.db.add(clarification_card)
            self.db.commit()
            return run

        research_package = self.build_project_package(
            project=project,
            resolved_location=resolved_location,
            location_confidence=loc_confidence,
            architect_local_knowledge=architect_local_knowledge,
            uploaded_images=uploaded_images,
            focus_notes=focus_notes,
        )

        run = ContextRun(
            id=str(uuid.uuid4()),
            project_id=project_id,
            knowledge_set_id="cultural_context",
            status="running",
            resolved_location=resolved_location,
            location_confidence=loc_confidence,
            project_context_summary=research_package.get("PROJECT"),
            attempt_count=0,
            retry_history=[],
        )
        self.db.add(run)
        self.db.commit()

        agent = CulturalContextAgent()
        retry_feedback = ""
        retry_history: List[Dict[str, Any]] = []
        best_output: Optional[Dict[str, Any]] = None
        final_decision = "ACCEPTED"
        final_issues: List[str] = []

        for attempt in range(1, MAX_RESEARCH_ATTEMPTS + 1):
            self._check_cancelled()
            run.attempt_count = attempt
            self.db.commit()

            if progress_cb:
                progress_cb(
                    f"Cultural Context Agent researching (attempt {attempt}/{MAX_RESEARCH_ATTEMPTS})...",
                    attempt,
                )

            output = agent.run_initial_research(research_package, retry_feedback=retry_feedback)
            best_output = output

            self._check_cancelled()
            if progress_cb:
                progress_cb(f"Context Master evaluating research (attempt {attempt})...", attempt)

            decision, issues, feedback = self.evaluate_research(
                output, resolved_location, project.project_type, architect_local_knowledge
            )
            retry_history.append({
                "attempt": attempt,
                "decision": decision,
                "issues": issues,
            })

            final_decision = decision
            final_issues = issues

            if decision in ("ACCEPTED", "ACCEPTED_WITH_GAPS") or attempt == MAX_RESEARCH_ATTEMPTS:
                if attempt == MAX_RESEARCH_ATTEMPTS and decision == "RETRY":
                    final_decision = "ACCEPTED_WITH_GAPS"
                break

            retry_feedback = feedback or "; ".join(issues)

        # Preserve architect-created manual cards (run_id is None) and architect-edited AI cards (R14.10)
        prior_cards = (
            self.db.query(ContextCard)
            .filter(
                ContextCard.project_id == project_id,
                ContextCard.knowledge_set_id == "cultural_context",
                ContextCard.is_deleted == False,
            )
            .all()
        )
        next_version = max([c.version for c in prior_cards], default=0) + 1
        preserved_titles = set()
        for pc in prior_cards:
            is_architect_preserved = (
                pc.run_id is None
                or "architect_edited" in (pc.tags or [])
                or bool(pc.architect_notes)
            )
            if is_architect_preserved:
                preserved_titles.add((pc.title or "").strip().lower())
            else:
                pc.is_deleted = True

        ks_meta = get_knowledge_set("cultural_context")
        valid_lenses = {l["key"] for l in (ks_meta.get("aspect_lenses") or [])}
        generated_cards = (best_output or {}).get("cards") or []

        seen_titles = set(preserved_titles)
        unknown_question_types: Dict[str, str] = {}
        card_insights: Dict[str, Any] = {}
        inference_questions: List[Dict[str, str]] = []
        for idx, item in enumerate(generated_cards, start=1):
            title = (item.get("title") or "").strip()
            content = (item.get("content") or "").strip()
            if not title or not content:
                continue
            if title.lower() in seen_titles:
                continue
            seen_titles.add(title.lower())

            ll_meta = item.get("learn_locally") if isinstance(item.get("learn_locally"), dict) else {}
            if ll_meta.get("question_type"):
                unknown_question_types[title] = str(ll_meta["question_type"]).strip().lower()

            inf_obj = item.get("inference") if isinstance(item.get("inference"), dict) else None
            if inf_obj and isinstance(inf_obj.get("question_created"), dict):
                q_created = inf_obj["question_created"]
                if q_created.get("text"):
                    inference_questions.append({
                        "title": title,
                        "type": str(q_created.get("type") or "Team").strip(),
                        "text": str(q_created["text"]).strip(),
                    })

            card_insights[title] = {
                "card_type": item.get("card_type"),
                "relevance": item.get("relevance"),
                "discovery_score": item.get("discovery_score"),
                "research_question": item.get("research_question"),
                "cultural_meaning": item.get("cultural_meaning"),
                "inference": inf_obj,
                "bears_on": item.get("bears_on"),
                "divergence": item.get("divergence"),
                "sources_meta": [
                    {
                        "url": s.get("url"),
                        "lane": s.get("lane"),
                        "language": s.get("language"),
                        "origin": s.get("origin"),
                        "locator": s.get("locator"),
                        "period_discussed": s.get("period_discussed"),
                        "claim_supported": s.get("claim_supported") or s.get("supported_claim"),
                    }
                    for s in (item.get("sources") or []) if isinstance(s, dict)
                ],
            }

            aspect_key = (item.get("aspect_key") or "place_identity").strip()
            if aspect_key not in valid_lenses:
                aspect_key = "place_identity"

            card = ContextCard(
                id=str(uuid.uuid4()),
                project_id=project_id,
                run_id=run.id,
                knowledge_set_id="cultural_context",
                knowledge_set_name="Cultural Context",
                sub_aspect_key=aspect_key,
                display_order=idx,
                title=title,
                content=content,
                research_register=item.get("research_register") or "DOCUMENTED",
                confidence=item.get("confidence") or "MEDIUM",
                version=next_version,
                architect_notes=[],
                tags=[item["scale"]] if item.get("scale") else [],
                is_deleted=False,
            )
            self.db.add(card)
            self.db.flush()

            for src in item.get("sources") or []:
                self.db.add(
                    ContextSource(
                        id=str(uuid.uuid4()),
                        card_id=card.id,
                        title=src.get("title") or "Source",
                        author_or_org=src.get("author_or_org"),
                        url=src.get("url"),
                        published_date=src.get("published_date"),
                        source_type=src.get("source_type"),
                        supported_claim=src.get("supported_claim"),
                    )
                )

            for img in item.get("validated_images") or []:
                self.db.add(
                    ContextCardImage(
                        id=str(uuid.uuid4()),
                        card_id=card.id,
                        image_url=img["image_url"],
                        source_page_url=img.get("source_page_url"),
                        source_title=img.get("source_title"),
                        image_caption=img.get("image_caption"),
                        image_type=img.get("image_type") or "architectural_reference",
                        relevance_reason=img.get("relevance_reason"),
                        license=img.get("license") or "unknown",
                        verified=bool(img.get("verified")),
                        is_architect_upload=False,
                    )
                )

        run.status = "completed" if final_decision == "ACCEPTED" else "accepted_with_gaps"
        run.evaluation_result = final_decision
        run.evaluation_issues = final_issues
        run.retry_history = retry_history
        run.project_context_summary = {
            **(run.project_context_summary or {}),
            "documentation_level": (best_output or {}).get("documentation_level") or "PARTLY_DOCUMENTED",
            "note_on_place": (best_output or {}).get("note_on_place") or "",
            "conflicts": (best_output or {}).get("conflicts") or [],
            "image_notes": (best_output or {}).get("image_notes") or [],
            "superseded": (best_output or {}).get("superseded") or [],
            "research_plan": (best_output or {}).get("research_plan") or [],
            "vocabulary": (best_output or {}).get("vocabulary") or [],
            "perspective_coverage": (best_output or {}).get("perspective_coverage") or {},
            "coverage_limits": (best_output or {}).get("coverage_limits") or {},
            "precedents": (best_output or {}).get("precedents") or [],
            "reading_path": (best_output or {}).get("reading_path") or [],
            "research_ledger": (best_output or {}).get("research_ledger") or [],
            "card_insights": card_insights,
        }
        run.limitations = (best_output or {}).get("limitations") or []
        run.local_verification_requirements = (best_output or {}).get("local_verification_requirements") or []

        # Sync UNKNOWN ("Learn Locally") cards & Rulebook v3 inference.question_created into Questions tab
        existing_open_questions = {
            (q.question or "").strip()
            for q in self.db.query(ProgramQuestion)
            .filter(ProgramQuestion.project_id == project_id, ProgramQuestion.status == "OPEN")
            .all()
        }
        new_cards = (
            self.db.query(ContextCard)
            .filter(ContextCard.run_id == run.id, ContextCard.research_register == "UNKNOWN", ContextCard.is_deleted == False)
            .all()
        )
        for uc in new_cards:
            q_kind = "Site Visit" if unknown_question_types.get(uc.title) == "site_visit" else "Team Research"
            q_text = f"[Cultural Context · {q_kind} · {uc.title}] {uc.content}"
            if q_text not in existing_open_questions:
                self.db.add(
                    ProgramQuestion(
                        id=str(uuid.uuid4()),
                        project_id=project_id,
                        program_item_id=None,
                        question=q_text,
                        reason=f"Auto-synced from Cultural Context Learn Locally card ({q_kind})",
                        status="OPEN",
                    )
                )
                existing_open_questions.add(q_text)

        for iq in inference_questions:
            q_kind = "Site Visit" if "site" in iq["type"].lower() else "Team Research"
            q_text = f"[Cultural Context · {q_kind} · {iq['title']}] {iq['text']}"
            if q_text not in existing_open_questions:
                self.db.add(
                    ProgramQuestion(
                        id=str(uuid.uuid4()),
                        project_id=project_id,
                        program_item_id=None,
                        question=q_text,
                        reason=f"Auto-synced from Cultural Context Rulebook v3 inference ({q_kind})",
                        status="OPEN",
                    )
                )
                existing_open_questions.add(q_text)

        self.db.commit()
        return run

    def confirm_location(self, project_id: str, confirmed_location: str) -> Project:
        """Explicitly confirm project location after an AMBIGUOUS/INSUFFICIENT pause."""
        project = self.db.query(Project).filter(Project.id == project_id).first()
        if not project:
            raise ValueError(f"Project {project_id} not found.")
        cleaned = (confirmed_location or "").strip()
        if not cleaned:
            raise ValueError("Confirmed location cannot be empty.")
        project.location = cleaned
        self.db.commit()
        self.db.refresh(project)
        return project

    def run_card_modification(
        self,
        project_id: str,
        card_id: str,
        instruction: str,
        architect_local_knowledge: Optional[str] = None,
        progress_cb=None,
    ) -> ContextCard:
        """
        MODE B — Targeted single-card modification with max 3 attempts.
        Preserves original card untouched if all attempts fail.
        """
        card = (
            self.db.query(ContextCard)
            .filter(ContextCard.id == card_id, ContextCard.project_id == project_id, ContextCard.is_deleted == False)
            .first()
        )
        if not card:
            raise ValueError("Context card not found.")

        project = self.db.query(Project).filter(Project.id == project_id).first()
        latest_run = (
            self.db.query(ContextRun)
            .filter(ContextRun.project_id == project_id, ContextRun.knowledge_set_id == card.knowledge_set_id)
            .order_by(ContextRun.created_at.desc())
            .first()
        )

        mod_package = {
            "PROJECT": {
                "project_name": project.name if project else "",
                "project_type": project.project_type if project else "",
                "project_description": project.description if project else "",
            },
            "LOCATION": {
                "resolved_location": latest_run.resolved_location if latest_run else {"location": project.location if project else ""},
                "location_confidence": latest_run.location_confidence if latest_run else "PARTIALLY_CONFIRMED",
            },
            "CARD": {
                "id": card.id,
                "knowledge_set": card.knowledge_set_id,
                "title": card.title,
                "existing_content": card.content,
                "existing_sources": [
                    {"title": s.title, "url": s.url, "author_or_org": s.author_or_org}
                    for s in card.sources
                ],
            },
            "ARCHITECT_INSTRUCTION": instruction,
            "ARCHITECT_LOCAL_KNOWLEDGE": architect_local_knowledge or "",
        }

        agent = CulturalContextAgent()
        retry_feedback = ""
        accepted_mod: Optional[Dict[str, Any]] = None

        for attempt in range(1, MAX_RESEARCH_ATTEMPTS + 1):
            self._check_cancelled()
            if progress_cb:
                progress_cb(f"Modifying card '{card.title}' (attempt {attempt}/{MAX_RESEARCH_ATTEMPTS})...", attempt)

            result = agent.run_card_modification(mod_package, retry_feedback=retry_feedback)
            updated_text = (result.get("updated_content") or "").strip()
            if updated_text:
                accepted_mod = result
                break
            retry_feedback = "Returned empty updated_content. Provide complete updated card prose."

        if not accepted_mod:
            raise RuntimeError("Card modification failed after 3 attempts; original card preserved.")

        old_ctx_content = card.content or ""
        card.content = accepted_mod["updated_content"].strip()
        if accepted_mod.get("updated_title"):
            card.title = str(accepted_mod["updated_title"]).strip()
        elif card.title:
            old_years = re.findall(r"\b(1[0-9]{3}|20[0-9]{2})\b", old_ctx_content)
            new_years = re.findall(r"\b(1[0-9]{3}|20[0-9]{2})\b", card.content)
            removed_years = [y for y in old_years if y not in new_years]
            added_years = [y for y in new_years if y not in old_years]
            if len(removed_years) == 1 and len(added_years) == 1 and removed_years[0] in card.title:
                card.title = card.title.replace(removed_years[0], added_years[0])
        card.research_register = accepted_mod.get("research_register") or card.research_register
        card.confidence = accepted_mod.get("confidence") or card.confidence
        card.version = (card.version or 1) + 1
        existing_tags = list(card.tags or [])
        if "architect_edited" not in existing_tags:
            existing_tags.append("architect_edited")
        card.tags = existing_tags

        if accepted_mod.get("updated_sources"):
            self.db.query(ContextSource).filter(ContextSource.card_id == card.id).delete()
            for src in accepted_mod["updated_sources"]:
                self.db.add(
                    ContextSource(
                        id=str(uuid.uuid4()),
                        card_id=card.id,
                        title=src.get("title") or "Source",
                        author_or_org=src.get("author_or_org"),
                        url=src.get("url"),
                        published_date=src.get("published_date"),
                        source_type=src.get("source_type"),
                        supported_claim=src.get("supported_claim"),
                    )
                )

        self.db.commit()
        self.db.refresh(card)
        return card

    def confirm_card_splits(
        self,
        project_id: str,
        parent_card_id: str,
        selected_cards: List[Dict[str, Any]],
        create_mode: str = "separate",
        priority: Optional[str] = None,
        note: Optional[str] = None,
    ) -> List[ContextCard]:
        """
        Manual Split Confirm (Zero AI):
        - create_mode='separate': creates one new card per selected point.
        - create_mode='combined': combines all selected points into ONE new card.
        Preserves the original parent card intact and prevents duplicate titles.
        """
        parent = (
            self.db.query(ContextCard)
            .filter(ContextCard.id == parent_card_id, ContextCard.project_id == project_id, ContextCard.is_deleted == False)
            .first()
        )
        if not parent:
            raise ValueError("Parent context card not found.")

        existing_cards = (
            self.db.query(ContextCard)
            .filter(
                ContextCard.project_id == project_id,
                ContextCard.knowledge_set_id == parent.knowledge_set_id,
                ContextCard.is_deleted == False,
            )
            .all()
        )
        existing_titles = {c.title.strip().lower() for c in existing_cards}
        max_order = max([c.display_order for c in existing_cards], default=0)

        clean_priority = priority.strip().lower() if isinstance(priority, str) and priority.strip().lower() in ("high", "medium", "low") else None
        initial_notes = (
            [{"id": str(uuid.uuid4()), "text": note.strip(), "created_at": utc_now().isoformat()}]
            if note and note.strip()
            else []
        )

        items_to_create = list(selected_cards)
        if create_mode == "combined" and len(items_to_create) > 1:
            combined_content = " ".join((it.get("content") or "").strip() for it in items_to_create if (it.get("content") or "").strip())
            first_title = (items_to_create[0].get("title") or "").strip()
            combined_title = f"{parent.title} — Extracted Selection"
            if combined_title.lower() in existing_titles and first_title:
                combined_title = f"{first_title} (+{len(items_to_create) - 1} points)"
            items_to_create = [{
                "title": combined_title,
                "content": combined_content,
                "aspect_key": parent.sub_aspect_key,
                "research_register": parent.research_register,
                "confidence": parent.confidence,
            }]

        created: List[ContextCard] = []
        for idx, item in enumerate(items_to_create, start=1):
            content = (item.get("content") or "").strip()
            if not content:
                continue
            raw_title = (item.get("title") or "").strip()
            if not raw_title:
                words = content.split()[:7]
                raw_title = " ".join(words).rstrip(".,;:") + ("..." if len(content.split()) > 7 else "")
            title = raw_title
            if title.lower() in existing_titles:
                title = f"{raw_title} ({max_order + idx})"
            existing_titles.add(title.lower())

            new_card = ContextCard(
                id=str(uuid.uuid4()),
                project_id=project_id,
                run_id=parent.run_id,
                knowledge_set_id=parent.knowledge_set_id,
                knowledge_set_name=parent.knowledge_set_name,
                sub_aspect_key=item.get("aspect_key") or parent.sub_aspect_key,
                display_order=max_order + idx,
                title=title,
                content=content,
                research_register=item.get("research_register") or parent.research_register,
                confidence=item.get("confidence") or parent.confidence,
                version=1,
                priority=clean_priority,
                architect_notes=list(initial_notes),
                tags=list(parent.tags or []),
                is_deleted=False,
            )
            self.db.add(new_card)
            self.db.flush()

            sources_to_copy = item.get("sources") or [
                {
                    "title": s.title,
                    "author_or_org": s.author_or_org,
                    "url": s.url,
                    "published_date": s.published_date,
                    "source_type": s.source_type,
                    "supported_claim": s.supported_claim,
                }
                for s in (parent.sources or [])
            ]
            for src in sources_to_copy:
                self.db.add(
                    ContextSource(
                        id=str(uuid.uuid4()),
                        card_id=new_card.id,
                        title=src.get("title") or "Source",
                        author_or_org=src.get("author_or_org"),
                        url=src.get("url"),
                        published_date=src.get("published_date"),
                        source_type=src.get("source_type"),
                        supported_claim=src.get("supported_claim"),
                    )
                )
            created.append(new_card)

        self.db.commit()
        for c in created:
            self.db.refresh(c)
        return created
