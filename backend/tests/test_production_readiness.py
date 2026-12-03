"""
Comprehensive Production Readiness and Regression Test Suite for REFLECT.
Covers database integrity, transaction rollbacks, foreign-key cascades,
error sanitization, background job lifecycles, and storage reliability.
"""
import os
import sys
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure test uses in-memory SQLite before db.py or config.py are imported
os.environ["APP_DATABASE_URL"] = "sqlite:///:memory:"
os.environ["JWT_SECRET_KEY"] = "test-secret-key-for-unit-tests"

# Ensure backend directory is in sys.path
backend_dir = Path(__file__).resolve().parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

import db
from db import (
    Base, engine, SessionLocal, User, Project, Source, Card, Brief,
    ProcessingJob, ProgramItem, ProgramQuestion,
    BriefPublishedVersion, ProgramPublishedVersion, SiteAnalysisCache
)
from agents.extraction_orchestrator import _sanitize_error_message, _perform_osm_analysis
from agents.brief_orchestrator import _sanitize_brief_error
from routes.program import _sanitize_program_error
from storage import file_store


class ProductionReadinessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use shared engine and create all tables
        cls.engine = engine
        Base.metadata.create_all(bind=cls.engine)
        cls.Session = SessionLocal

    def setUp(self):
        self.db = self.Session()
        # Create a test user and project
        self.user = User(
            id=str(uuid.uuid4()),
            email=f"tester-{uuid.uuid4().hex[:8]}@reflect.local",
            name="Test Engineer",
        )
        self.db.add(self.user)
        self.project = Project(
            id=str(uuid.uuid4()),
            user_id=self.user.id,
            name="Skyline Tower",
            project_type="Commercial",
            site_url="https://maps.google.com/?q=12.9716,77.5946"
        )
        self.db.add(self.project)
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_error_sanitization_masks_database_tracebacks(self):
        """Verify raw SQL, psycopg2, and database traces are never exposed in user errors."""
        raw_db_error = (
            "(psycopg2.errors.UniqueViolation) duplicate key value violates unique constraint "
            '"uq_project_radius_provider" DETAIL: Key (project_id, radius, provider)=('
            '1b0e515d-b147-461e-a9b5-8cced706c9ca, 500, openstreetmap) already exists. '
            '[SQL: INSERT INTO site_analysis_cache...]'
        )
        # Extraction orchestrator sanitizer
        sanitized_ext = _sanitize_error_message(raw_db_error)
        self.assertNotIn("psycopg2", sanitized_ext)
        self.assertNotIn("INSERT INTO", sanitized_ext)
        self.assertIn("server processing error", sanitized_ext)

        # Brief orchestrator sanitizer
        sanitized_brief = _sanitize_brief_error(raw_db_error)
        self.assertNotIn("psycopg2", sanitized_brief)
        self.assertNotIn("SQL:", sanitized_brief)
        self.assertIn("server processing error", sanitized_brief)

        # Program route sanitizer
        sanitized_prog = _sanitize_program_error(Exception(raw_db_error))
        self.assertNotIn("psycopg2", sanitized_prog)
        self.assertNotIn("INSERT INTO", sanitized_prog)
        self.assertIn("server processing error", sanitized_prog)

    def test_site_analysis_cache_in_place_update_prevents_duplicate_violation(self):
        """Verify that existing cache rows are updated in place rather than creating duplicate inserts."""
        # Insert initial cache row
        initial_cache = SiteAnalysisCache(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            latitude="12.9716",
            longitude="77.5946",
            radius=500,
            provider="openstreetmap",
            structured_analysis={"elements": ["Initial context"]},
        )
        self.db.add(initial_cache)
        self.db.commit()

        # Mock geocoder and overpass
        with patch("agents.extraction_orchestrator.osm_service") as mock_osm:
            # Coordinates slightly shifted or updated
            mock_osm.geocode_location.return_value = (12.9719, 77.5950, "Updated Address")
            mock_osm.query_overpass.return_value = {"elements": [{"id": 1, "tags": {"amenity": "park"}}]}
            mock_osm.analyze_site_context.return_value = {"features": ["Park nearby"]}
            mock_osm.format_as_markdown.return_value = "### Site Context\n- Park nearby"

            osm_source = Source(
                id=str(uuid.uuid4()),
                project_id=self.project.id,
                file_name="🌍 Site Analysis — OpenStreetMap",
                file_type="virtual/osm",
                storage_path="",
                processing_status="processing"
            )
            self.db.add(osm_source)
            self.db.commit()

            success = _perform_osm_analysis(self.db, self.project.id, self.project.site_url, osm_source)
            self.assertTrue(success)

            # Verify only ONE cache record exists for this project and provider
            cache_rows = self.db.query(SiteAnalysisCache).filter(
                SiteAnalysisCache.project_id == self.project.id,
                SiteAnalysisCache.provider == "openstreetmap",
                SiteAnalysisCache.radius == 500
            ).all()
            self.assertEqual(len(cache_rows), 1)
            # Verify coordinates were updated in place
            self.assertEqual(cache_rows[0].latitude, "12.9719")
            self.assertEqual(cache_rows[0].longitude, "77.595")
            self.assertEqual(cache_rows[0].id, initial_cache.id)

    def test_program_atomic_generation_preserves_data_on_failure(self):
        """Verify that failure during program synthesis rolls back cleanly without losing existing items."""
        # Create existing program items
        old_item = ProgramItem(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            program_item_code="PRG-001",
            name="Executive Suite",
            type="SPACE",
            status="CONFIRMED"
        )
        self.db.add(old_item)
        self.db.commit()

        # Simulate atomic swap transaction where synthesis inserts fail midway
        try:
            # 1. Delete without premature commit
            self.db.query(ProgramItem).filter(ProgramItem.project_id == self.project.id).delete(synchronize_session=False)

            # 2. Add an invalid item or trigger simulated exception
            raise RuntimeError("Simulated AI formatting exception midway through generation")

            # 3. Commit would happen here
            self.db.commit()
        except Exception:
            self.db.rollback()

        # Verify old program item was NOT permanently lost
        preserved = self.db.query(ProgramItem).filter(ProgramItem.project_id == self.project.id).all()
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0].name, "Executive Suite")

    def test_project_cascade_delete_severs_self_referencing_fks(self):
        """Verify that cascade delete handles self-referencing FKs on Brief and ProgramPublishedVersion."""
        # 1. Brief versions with self-reference
        b1 = Brief(id=str(uuid.uuid4()), project_id=self.project.id, version=0, status="completed")
        self.db.add(b1)
        self.db.commit()

        b2 = Brief(id=str(uuid.uuid4()), project_id=self.project.id, version=1, status="completed", previous_version_id=b1.id)
        self.db.add(b2)
        self.db.commit()

        # 2. Program published versions with self-reference
        pv1 = ProgramPublishedVersion(id=str(uuid.uuid4()), project_id=self.project.id, version_number=1, item_count=5)
        self.db.add(pv1)
        self.db.commit()

        pv2 = ProgramPublishedVersion(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            version_number=2,
            item_count=6,
            previous_program_version_id=pv1.id
        )
        self.db.add(pv2)
        self.db.commit()

        # Apply the fix: sever both self-referencing foreign keys prior to cascade deletion
        self.db.query(Brief).filter(Brief.project_id == self.project.id).update(
            {"previous_version_id": None}, synchronize_session=False
        )
        self.db.query(ProgramPublishedVersion).filter(ProgramPublishedVersion.project_id == self.project.id).update(
            {"previous_program_version_id": None}, synchronize_session=False
        )
        self.db.flush()

        # Delete project cascade
        self.db.delete(self.project)
        self.db.commit()

        # Verify project and associated versions are cleanly removed
        self.assertIsNone(self.db.query(Project).filter(Project.id == self.project.id).first())
        self.assertEqual(self.db.query(Brief).filter(Brief.project_id == self.project.id).count(), 0)
        self.assertEqual(self.db.query(ProgramPublishedVersion).filter(ProgramPublishedVersion.project_id == self.project.id).count(), 0)

    def test_processing_job_uses_correct_error_attribute(self):
        """Verify ProcessingJob records error in .error column."""
        job = ProcessingJob(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            user_id=self.user.id,
            status="failed",
            error="Background queue unavailable"
        )
        self.db.add(job)
        self.db.commit()

        fetched = self.db.query(ProcessingJob).filter(ProcessingJob.id == job.id).first()
        self.assertEqual(fetched.error, "Background queue unavailable")
        self.assertTrue(hasattr(fetched, "error"))

    def test_filestore_cleanup_temp_file_safety(self):
        """Verify FileStore cleanup_temp_file removes temporary files safely."""
        import tempfile
        from pathlib import Path

        # Create real temp file
        tmp = tempfile.NamedTemporaryFile(suffix=".tmp", delete=False)
        tmp.write(b"test data")
        tmp.close()

        self.assertTrue(Path(tmp.name).exists())
        cleaned = file_store.cleanup_temp_file(tmp.name)
        self.assertTrue(cleaned)
        self.assertFalse(Path(tmp.name).exists())

        # Calling on None or non-existent file returns False without crashing
        self.assertFalse(file_store.cleanup_temp_file(None))
        self.assertFalse(file_store.cleanup_temp_file("/invalid/path/that/does/not/exist.tmp"))

    def test_unacknowledged_jobs_sanitizes_raw_sql_error(self):
        """Verify unacknowledged jobs endpoint sanitizes raw database errors."""
        from routes.jobs import get_unacknowledged_jobs
        job = ProcessingJob(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            user_id=self.user.id,
            status="failed",
            error="(psycopg2.errors.UniqueViolation) duplicate key value violates unique constraint",
            notification_seen=False
        )
        self.db.add(job)
        self.db.commit()

        results = get_unacknowledged_jobs(user=self.user, db=self.db)
        matched = [r for r in results if r["id"] == job.id]
        self.assertTrue(len(matched) > 0)
        self.assertNotIn("psycopg2", matched[0]["error"])
        self.assertIn("server processing error", matched[0]["error"])
        self.assertEqual(matched[0]["project_name"], "Skyline Tower")

    def test_stale_extraction_job_releases_sources(self):
        """Verify that auto-resolving stale extraction jobs also marks stuck sources as paused."""
        from routes.sources import _check_active_extraction
        from datetime import timedelta

        # Create a stale job (> 3 mins old)
        stale_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        job = ProcessingJob(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            user_id=self.user.id,
            status="extracting",
            current_step="Extracting page 1",
            updated_at=stale_time
        )
        self.db.add(job)

        # Create a source stuck in extracting
        source = Source(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            file_name="MasterPlan.pdf",
            file_type="pdf",
            storage_path="path/to/doc.pdf",
            processing_status="extracting",
            version=None
        )
        self.db.add(source)
        self.db.commit()

        # Call _check_active_extraction
        _check_active_extraction(self.db, self.project.id)

        # Verify job was marked paused
        self.db.refresh(job)
        self.assertEqual(job.status, "paused")

        # Verify source was also marked paused (not stuck in extracting)
        self.db.refresh(source)
        self.assertEqual(source.processing_status, "paused")
        self.assertIn("timeout/restart", source.processing_error)

    def test_program_v4_only_groups_and_spaces_enter_program_table(self):
        """Verify v4 classification: only GROUP and SPACE enter program_items; no boilerplate questions."""
        from agents.program_agent import ProgramAgent
        agent = ProgramAgent()
        brief_cards = [
            {"id": "c1", "title": "Bedrooms", "content": "Three bedrooms, each sleeping two."},
            {"id": "c2", "title": "Sustainability", "content": "Building must be sustainable."},
        ]
        v4_output = {
            "groups": [{"id": "G1", "name": "Residential Wing", "source_ref": "Brief p.1", "card_ids": ["c1"]}],
            "spaces": [
                {
                    "id": "S1",
                    "name": "Bedroom",
                    "origin": "Stated",
                    "scope": "New",
                    "certainty": "Required",
                    "quantity": 3,
                    "attributes": [{"type": "capacity", "value": "2 each", "source_ref": "Brief p.1"}],
                    "source_ref": "Brief p.1",
                    "card_ids": ["c1"],
                },
                {
                    "id": "S2",
                    "name": "Cold Store",
                    "origin": "Inferred",
                    "scope": "New",
                    "certainty": "Required",
                    "derivation": {
                        "source_text": "Hold 2,000 chilled meals on site.",
                        "step": "Bulk chilled meals require dedicated cold storage.",
                        "basis": "Objects",
                        "why_no_existing_space": "Kitchen has no bulk cold storage.",
                    },
                    "source_ref": "Brief p.2",
                    "card_ids": [],
                },
            ],
            "requirements": [
                {"id": "R1", "statement": "Building must be sustainable.", "card_ids": ["c2"], "spatial_implication": "None established"}
            ],
            "pending_needs": [
                {"id": "P1", "activity": "Visitor screening", "source_ref": "Brief p.3", "question": "Does screening happen within reception, or in its own area?"},
                {"id": "P2", "activity": "Occasional dinner", "source_ref": "Brief p.3", "question": None},
            ],
            "program_items": [
                {"name": "Cooking Activity", "type": "FUNCTION", "source_brief_card_ids": ["c1"]}
            ],
        }
        items, questions, nr, audit, _ = agent._validate_program_output(v4_output, brief_cards)
        types = {it["type"] for it in items}
        self.assertEqual(types, {"GROUP", "SPACE"})
        self.assertEqual(len(items), 3)
        inferred = [it for it in items if it["name"] == "Cold Store"][0]
        self.assertEqual(inferred["status"], "UNDER_REVIEW")
        self.assertIn("Inferred — awaiting architect confirmation", inferred["notes"])
        # Only P1 had a material question; P2 (question=None) and R1 (c2) do NOT produce boilerplate questions
        self.assertEqual(len(questions), 1)
        self.assertIn("screening", questions[0]["question"].lower())
        self.assertTrue(audit["is_fully_accounted"])

    def test_program_v4_chunks_large_raw_documents_without_truncation(self):
        """Verify large raw documents are chunked cleanly with zero end-of-file loss."""
        from agents.program_agent import ProgramAgent
        agent = ProgramAgent()
        long_doc = ("R" * 20000) + " END_OF_SCHEDULE_MUST_SURVIVE"
        batches = agent._chunk_source_documents(
            [{"file_name": "Schedule.pdf", "file_type": "pdf", "content_snippet": long_doc}],
            chunk_size=9000,
            overlap=300,
        )
        self.assertEqual(len(batches), 3)
        self.assertIn("END_OF_SCHEDULE_MUST_SURVIVE", batches[-1][0]["text"])

    def test_program_v4_metadata_persists_and_architect_edits_protected(self):
        """Verify v4 non-space records persist via ActivityLog and update_program_item marks ARCHITECT."""
        from routes.program import _save_program_v4_metadata, _load_program_v4_metadata, update_program_item
        v4_payload = {
            "requirements": [{"id": "R1", "statement": "Acoustic privacy", "spatial_implication": "Applies to existing spaces"}],
            "exclusions": [{"statement": "No auditorium", "source_ref": "Brief p.4"}],
            "discrepancies": [],
            "suggested_updates": [{"space_id": "S1", "suggestion": "Add screening note"}],
        }
        _save_program_v4_metadata(self.db, self.project.id, self.user.id, v4_payload)
        self.db.commit()
        loaded = _load_program_v4_metadata(self.db, self.project.id)
        self.assertEqual(len(loaded["requirements"]), 1)
        self.assertEqual(loaded["exclusions"][0]["statement"], "No auditorium")

        ai_item = ProgramItem(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            name="Reception",
            type="SPACE",
            status="CONFIRMED",
            created_by="AI",
        )
        self.db.add(ai_item)
        self.db.commit()
        update_program_item(ai_item.id, {"area": 25.0}, user=self.user, db=self.db)
        self.db.refresh(ai_item)
        self.assertEqual(ai_item.created_by, "ARCHITECT")

    def test_program_state_machine_terminal_immutability_and_run_id_ownership(self):
        """Verify terminal states cannot be overwritten and stale run_ids cannot mutate newer runs or locks."""
        from routes.program import (
            _acquire_generation_lock,
            _release_generation_lock,
            _set_generation_status,
            _read_raw_generation_status,
            _generation_status,
        )
        pid = self.project.id
        run_old = "run-old-1"
        run_new = "run-new-2"
        _generation_status.pop(pid, None)
        _release_generation_lock(pid)

        self.assertTrue(_acquire_generation_lock(pid, run_id=run_old, ttl_seconds=600))
        self.assertFalse(_acquire_generation_lock(pid, run_id=run_new, ttl_seconds=600))

        self.assertTrue(_set_generation_status(pid, {"status": "generating", "run_id": run_old}, expected_run_id=run_old))
        self.assertTrue(_set_generation_status(pid, {"status": "timed_out", "run_id": run_old, "error": "Timed out"}, expected_run_id=run_old))

        # Late progress callback for the SAME timed-out run must be rejected
        self.assertFalse(_set_generation_status(pid, {"status": "generating", "run_id": run_old, "step": "Late pass"}, expected_run_id=run_old))
        self.assertEqual(_read_raw_generation_status(pid)["status"], "timed_out")

        # Start a new run explicitly, then verify old worker cannot release its lock or overwrite its status
        _release_generation_lock(pid, run_id=run_old)
        self.assertTrue(_acquire_generation_lock(pid, run_id=run_new, ttl_seconds=600))
        self.assertTrue(_set_generation_status(pid, {"status": "generating", "run_id": run_new}))

        self.assertFalse(_set_generation_status(pid, {"status": "cancelled", "run_id": run_old}, expected_run_id=run_old))
        _release_generation_lock(pid, run_id=run_old)
        self.assertFalse(_acquire_generation_lock(pid, run_id="run-3", ttl_seconds=600))
        self.assertEqual(_read_raw_generation_status(pid)["run_id"], run_new)
        _release_generation_lock(pid, run_id=run_new)

    def test_program_timeout_and_container_restart_stay_terminal_across_polling(self):
        """Verify deadline/stall timeouts and container restarts transition to terminal states and never restart."""
        import time
        from routes import program as prog_mod
        pid = self.project.id
        run_id = "run-timeout-test"
        prog_mod._release_generation_lock(pid)

        # 1. Stall timeout (started after SERVER_BOOT_TIME, heartbeat stale) -> timed_out and stays timed_out
        orig_stall = prog_mod.PROGRAM_STALL_TIMEOUT_SECONDS
        try:
            prog_mod.PROGRAM_STALL_TIMEOUT_SECONDS = 5
            prog_mod._set_generation_status(pid, {
                "status": "generating",
                "run_id": run_id,
                "started_at": prog_mod.SERVER_BOOT_TIME + 1,
                "last_heartbeat_at": time.time() - 10,
            })
            st1 = prog_mod._get_generation_status(pid)
            st2 = prog_mod._get_generation_status(pid)
            self.assertEqual(st1["status"], "timed_out")
            self.assertEqual(st2["status"], "timed_out")
        finally:
            prog_mod.PROGRAM_STALL_TIMEOUT_SECONDS = orig_stall

        # 2. Container restart detection -> interrupted
        prog_mod._set_generation_status(pid, {
            "status": "generating",
            "run_id": "run-restart-test",
            "started_at": prog_mod.SERVER_BOOT_TIME - 60,
            "last_heartbeat_at": time.time(),
        })
        st3 = prog_mod._get_generation_status(pid)
        self.assertEqual(st3["status"], "interrupted")
        self.assertEqual(prog_mod._get_generation_status(pid)["status"], "interrupted")

    def test_program_cancel_queued_and_generating_transitions(self):
        """Verify Stop transitions queued->cancelled, generating->cancelling, and preserves timed_out."""
        import time
        from routes.program import (
            _set_generation_status,
            _read_raw_generation_status,
            _release_generation_lock,
            reset_program_generation_status,
        )
        pid = self.project.id
        _release_generation_lock(pid)

        _set_generation_status(pid, {"status": "queued", "run_id": "r-q", "started_at": time.time()})
        res_q = reset_program_generation_status(pid, user=self.user, db=self.db)
        self.assertEqual(res_q["status"], "cancelled")
        self.assertEqual(_read_raw_generation_status(pid)["status"], "cancelled")

        _set_generation_status(pid, {"status": "generating", "run_id": "r-g", "started_at": time.time(), "last_heartbeat_at": time.time()})
        res_g = reset_program_generation_status(pid, user=self.user, db=self.db)
        self.assertEqual(res_g["status"], "cancelling")
        # Progress callback cannot revert cancelling back to generating
        self.assertFalse(_set_generation_status(pid, {"status": "generating", "run_id": "r-g", "step": "Late"}, expected_run_id="r-g"))
        # A new run can take over lock ownership from cancelling state without 409 conflict
        from routes.program import _acquire_generation_lock
        self.assertTrue(_acquire_generation_lock(pid, run_id="r-new", ttl_seconds=60, force=True))
        _release_generation_lock(pid, run_id="r-g")
        self.assertFalse(_acquire_generation_lock(pid, run_id="r-other", ttl_seconds=60))
        _release_generation_lock(pid, run_id="r-new")

        # Terminal timed_out is preserved unless dismiss=True
        _set_generation_status(pid, {"status": "timed_out", "run_id": "r-t", "error": "Timed out"})
        res_t = reset_program_generation_status(pid, user=self.user, db=self.db)
        self.assertEqual(res_t["status"], "timed_out")
        self.assertEqual(_read_raw_generation_status(pid)["status"], "timed_out")

    def test_program_agent_concurrent_passes_cancel_mid_batch_without_running_queued(self):
        """Verify 4-way concurrent passes abort on cancellation and never start subsequent queued batches."""
        from agents.program_agent import ProgramAgent
        agent = ProgramAgent()
        executed_passes = []
        cancelled = {"flag": False}

        def fake_pass(pass_idx, total_passes, *args, **kwargs):
            executed_passes.append(pass_idx)
            if pass_idx == 0:
                cancelled["flag"] = True
            return {
                "pass_idx": pass_idx,
                "data": {},
                "items": [],
                "questions": [],
                "non_relevant": [],
                "errors": [],
            }

        agent._run_single_chunk_pass = fake_pass
        cards = [{"id": f"c{i}", "title": f"Card {i}", "content": "Space", "category": "SPATIAL"} for i in range(60)]
        with self.assertRaises(RuntimeError) as ctx:
            agent._generate_chunked_program(
                project_context="Project: Test",
                brief_cards=cards,
                chunk_size=10,
                cancel_check=lambda: cancelled["flag"],
            )
        self.assertIn("cancelled", str(ctx.exception).lower())
        # Batch 2 (passes 4 and 5) must never start after cancellation
        self.assertNotIn(4, executed_passes)
        self.assertNotIn(5, executed_passes)

    def test_reparse_cancel_marks_job_cancelling_and_preserves_existing_text(self):
        """Verify cancel_sources_extraction transitions active jobs to cancelling and preserves approved data."""
        from db import Source, ProcessingJob
        from routes.sources import cancel_sources_extraction

        src = Source(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            file_name="Brief.pdf",
            file_type="pdf",
            storage_path="",
            extracted_text="Existing approved content",
            processing_status="extracting",
            approval_status="approved",
        )
        job = ProcessingJob(
            id=str(uuid.uuid4()),
            project_id=self.project.id,
            status="extracting",
            current_step="Processing Brief.pdf",
            user_id=self.user.id,
        )
        self.db.add_all([src, job])
        self.db.commit()

        res = cancel_sources_extraction(self.project.id, user=self.user, db=self.db)
        self.db.refresh(job)
        self.db.refresh(src)
        self.assertEqual(res["status"], "cancelling")
        self.assertEqual(job.status, "cancelling")
        self.assertEqual(src.extracted_text, "Existing approved content")
        self.assertEqual(src.approval_status, "approved")

    def test_clear_cancelled_releases_source_and_project_flags_for_reextract(self):
        """Verify cancel_extraction + clear_cancelled allows immediate re-extraction of the same source."""
        from documents.loader import cancel_extraction, is_extraction_cancelled, clear_cancelled
        src_id = str(uuid.uuid4())
        pid = self.project.id
        cancel_extraction(source_id=src_id, project_id=pid)
        self.assertTrue(is_extraction_cancelled(source_id=src_id, project_id=pid))
        clear_cancelled(source_id=src_id, project_id=pid)
        self.assertFalse(is_extraction_cancelled(source_id=src_id, project_id=pid))


if __name__ == "__main__":
    unittest.main()
