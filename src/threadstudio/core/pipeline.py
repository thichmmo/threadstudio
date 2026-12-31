"""Stage-Pipelined Multi-Threaded Batch Orchestrator for Threads Studio Pro."""
from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import copy
import json
import logging
from pathlib import Path
import shutil
import threading
import time
from typing import Any

from fluent_blue.compatibility.qt import QObject, QtCore

from ..ai.text_normalizer import normalize_segments_batch
from ..render.card_renderer import render_cards_for_job
from ..render.ffmpeg_compositor import compose_final_video
from ..render.mesale_renderer import build_mesale_cta_segment
from ..scrapers.threads_scraper import parse_manual_script, scrape_threads_url
from ..tts.router import TTSRouter
from .config import AppSettings
from .models import JobStage, LayoutConfig, VideoJob
from .platform_utils import atomic_write_text

Signal = getattr(QtCore, "pyqtSignal", None) or getattr(QtCore, "Signal")
logger = logging.getLogger("threadstudio")


class _DynamicSemaphore:
    """Resizable concurrency limiter backed by threading.Condition.

    Allows live limit updates without replacing the semaphore object or doubling
    active concurrency while workers are already inside a critical section.
    """

    def __init__(self, limit: int = 1) -> None:
        self._cond = threading.Condition()
        self._limit = max(1, int(limit))
        self._in_use = 0

    @property
    def limit(self) -> int:
        with self._cond:
            return self._limit

    def set_limit(self, new_limit: int) -> None:
        with self._cond:
            self._limit = max(1, int(new_limit))
            self._cond.notify_all()

    def acquire(self, cancel_event: threading.Event | None = None) -> bool:
        with self._cond:
            while self._in_use >= self._limit:
                if cancel_event is not None and cancel_event.is_set():
                    return False
                self._cond.wait(timeout=0.25 if cancel_event is not None else None)
            if cancel_event is not None and cancel_event.is_set():
                return False
            self._in_use += 1
            return True

    def release(self) -> None:
        with self._cond:
            if self._in_use > 0:
                self._in_use -= 1
            self._cond.notify_all()

    @contextmanager
    def slot(self, cancel_event: threading.Event | None = None) -> Iterator[None]:
        if not self.acquire(cancel_event=cancel_event):
            raise InterruptedError("Task cancelled")
        try:
            yield
        finally:
            self.release()

    def __enter__(self) -> _DynamicSemaphore:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class BatchPipelineManager(QObject):
    """Coordinates concurrent multi-stage video jobs without blocking the Qt main thread."""

    job_changed = Signal(str)           # job_id
    review_ready = Signal(str)          # job_id
    job_finished = Signal(str, str)     # job_id, mp4_path
    counts_changed = Signal()

    def __init__(self, settings: AppSettings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.jobs: dict[str, VideoJob] = {}
        self.job_order: list[str] = []
        self._cancelled: set[str] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._shutting_down: bool = False
        self._lock = threading.RLock()

        # Separate ingest & render pools prevent head-of-line starvation when approving renders
        self._ingest_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ts-ingest")
        self._render_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ts-render")

        self._scrape_sem = _DynamicSemaphore(max(1, int(self.settings.max_scrape_workers)))
        self._ai_sem = _DynamicSemaphore(max(1, int(self.settings.max_ai_workers)))
        self._tts_sem = _DynamicSemaphore(max(1, min(2, int(self.settings.max_tts_workers))))
        self._render_sem = _DynamicSemaphore(max(1, int(self.settings.max_render_workers)))
        self._rebuild_semaphores()
        self._sweep_stale_work_dirs()

    def _sweep_stale_work_dirs(self, max_age_hours: float = 12.0) -> None:
        """Remove abandoned per-job scratch folders left behind by previous crashed runs."""
        try:
            work_root = self.settings.user_data_dir() / "_job_work"
            if not work_root.is_dir():
                return
            cutoff = time.time() - (max_age_hours * 3600.0)
            for entry in work_root.iterdir():
                if not entry.is_dir() or not entry.name.startswith("job-"):
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        shutil.rmtree(entry, ignore_errors=True)
                except OSError:
                    pass
        except Exception as exc:
            logger.debug("Bỏ qua lỗi dọn thư mục tạm _job_work: %s", exc)

    @staticmethod
    def _cleanup_work_dir(work_dir: Path | str | None) -> None:
        """Safely delete a per-job scratch directory inside `_job_work`."""
        if not work_dir:
            return
        try:
            p = Path(work_dir)
            if p.is_dir() and p.name.startswith("job-") and p.parent.name == "_job_work":
                shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass

    def _rebuild_semaphores(self) -> None:
        with self._lock:
            self._scrape_sem.set_limit(max(1, int(self.settings.max_scrape_workers)))
            self._ai_sem.set_limit(max(1, int(self.settings.max_ai_workers)))
            self._tts_sem.set_limit(max(1, min(2, int(self.settings.max_tts_workers))))
            self._render_sem.set_limit(max(1, int(self.settings.max_render_workers)))

    def _emit_safe(self, signal: Any, *args: Any) -> None:
        with self._lock:
            if self._shutting_down:
                return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass

    def _is_cancelled(self, job_id: str, cancel_ev: threading.Event | None = None) -> bool:
        if cancel_ev is not None and cancel_ev.is_set():
            return True
        with self._lock:
            if self._shutting_down or job_id in self._cancelled:
                return True
            ev = self._cancel_events.get(job_id)
            return bool(ev is not None and ev.is_set())

    def _snapshot_settings(self) -> dict[str, Any]:
        with self._lock:
            return {
                "gemini_api_key": str(self.settings.gemini_api_key or ""),
                "gemini_model": str(self.settings.gemini_model or "gemini-2.5-flash"),
                "prefer_nvenc": bool(self.settings.prefer_nvenc),
                "capcut_device_json": str(self.settings.capcut_device_json or ""),
                "vieneu_endpoint": str(self.settings.vieneu_endpoint or ""),
                "vieneu_clone_ref_audio": str(self.settings.vieneu_clone_ref_audio or ""),
                "vieneu_clone_ref_text": str(self.settings.vieneu_clone_ref_text or ""),
                "output_root": self.settings.resolved_output_root(),
                "user_data_dir": self.settings.user_data_dir(),
                "max_tts_workers": max(1, int(self.settings.max_tts_workers)),
            }

    @staticmethod
    def _sync_mesale_cta_segment(job: VideoJob) -> None:
        cta_segs = [s for s in job.segments if s.seg_id == "cta_mesale"]
        if not job.layout.mesale_cta_outro_enabled:
            for seg in cta_segs:
                seg.enabled = False
        elif not cta_segs:
            job.segments.append(build_mesale_cta_segment())

    def is_job_mutable(self, job_id: str) -> bool:
        """Return True iff the job is safe to edit in the Inspector without racing workers."""
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return False
            return job.stage in (
                JobStage.AWAITING_REVIEW.value,
                JobStage.FAILED.value,
                JobStage.QUEUED.value,
            )

    def enqueue_jobs(self, jobs: list[VideoJob]) -> None:
        enqueued_ids: list[str] = []
        with self._lock:
            if self._shutting_down:
                return
            for job in jobs:
                self.jobs[job.job_id] = job
                if job.job_id not in self.job_order:
                    self.job_order.append(job.job_id)
                self._cancelled.discard(job.job_id)
                self._cancel_events[job.job_id] = threading.Event()
                enqueued_ids.append(job.job_id)

        self._emit_safe(self.counts_changed)
        for jid in enqueued_ids:
            self._emit_safe(self.job_changed, jid)
            try:
                self._ingest_executor.submit(self._run_phase_ingest, jid)
            except RuntimeError:
                break

    def approve_and_render(self, job_id: str) -> bool:
        run_ingest = False
        with self._lock:
            if self._shutting_down:
                return False
            job = self.jobs.get(job_id)
            if not job:
                return False
            if job.stage not in (
                JobStage.AWAITING_REVIEW.value,
                JobStage.FAILED.value,
                JobStage.CANCELLED.value,
            ):
                return False

            prev_stage = job.stage
            self._cancelled.discard(job_id)
            # Install a fresh Event so any stale cancelled worker holding an older Event stays stopped
            self._cancel_events[job_id] = threading.Event()
            job.error_message = ""

            if prev_stage in (JobStage.FAILED.value, JobStage.CANCELLED.value) and not job.segments:
                run_ingest = True
                job.stage = JobStage.QUEUED.value
                job.progress_pct = 0.0
                job.status_detail = "Đang thử lại khâu lấy dữ liệu..."
            else:
                self._sync_mesale_cta_segment(job)
                job.stage = JobStage.SYNTHESIZING.value
                job.progress_pct = 50.0
                job.status_detail = (
                    "Đã duyệt — đang xếp hàng tạo giọng đọc..."
                    if prev_stage == JobStage.AWAITING_REVIEW.value
                    else "Đang thử lại khâu tạo giọng & ghép MP4..."
                )

        try:
            if run_ingest:
                self._ingest_executor.submit(self._run_phase_ingest, job_id)
            else:
                self._render_executor.submit(self._run_phase_render, job_id)
        except RuntimeError:
            return False

        self._emit_safe(self.job_changed, job_id)
        self._emit_safe(self.counts_changed)
        return True

    def approve_all_waiting(self, layout_override: LayoutConfig | None = None) -> int:
        with self._lock:
            waiting = [
                jid
                for jid in self.job_order
                if jid in self.jobs and self.jobs[jid].stage == JobStage.AWAITING_REVIEW.value
            ]

        approved = 0
        for jid in waiting:
            if layout_override is not None:
                with self._lock:
                    job = self.jobs.get(jid)
                    if not job or job.stage != JobStage.AWAITING_REVIEW.value:
                        continue
                    job.layout = copy.deepcopy(layout_override)
            if self.approve_and_render(jid):
                approved += 1
        return approved

    def cancel_job(self, job_id: str) -> None:
        changed = False
        with self._lock:
            self._cancelled.add(job_id)
            ev = self._cancel_events.get(job_id)
            if ev is None:
                ev = threading.Event()
                self._cancel_events[job_id] = ev
            ev.set()

            job = self.jobs.get(job_id)
            if job and job.stage not in (
                JobStage.COMPLETED.value,
                JobStage.FAILED.value,
                JobStage.CANCELLED.value,
            ):
                job.stage = JobStage.CANCELLED.value
                job.status_detail = "Đã dừng theo yêu cầu"
                changed = True

        if changed:
            self._emit_safe(self.job_changed, job_id)
            self._emit_safe(self.counts_changed)

    def cancel_all_active(self) -> None:
        with self._lock:
            targets = [
                jid
                for jid, job in self.jobs.items()
                if job.stage not in (JobStage.COMPLETED.value, JobStage.FAILED.value, JobStage.CANCELLED.value)
            ]
        for jid in targets:
            self.cancel_job(jid)

    def shutdown(self, wait: bool = False) -> None:
        """Stop all active work, silence future Qt signals, and shut down worker pools."""
        with self._lock:
            self._shutting_down = True
            for ev in self._cancel_events.values():
                ev.set()
        self.cancel_all_active()
        self._ingest_executor.shutdown(wait=wait, cancel_futures=True)
        self._render_executor.shutdown(wait=wait, cancel_futures=True)

    def active_count(self) -> int:
        active_stages = {
            JobStage.QUEUED.value,
            JobStage.SCRAPING.value,
            JobStage.NORMALIZING.value,
            JobStage.SYNTHESIZING.value,
            JobStage.RENDERING.value,
        }
        with self._lock:
            return sum(1 for j in self.jobs.values() if j.stage in active_stages)

    def review_count(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs.values() if j.stage == JobStage.AWAITING_REVIEW.value)

    # ---- Worker Phases ----

    def _mark_cancelled_if_current(self, job_id: str, cancel_ev: threading.Event | None) -> None:
        changed = False
        work_dir_to_clean: str = ""
        with self._lock:
            if self._cancel_events.get(job_id) is not cancel_ev:
                return
            job = self.jobs.get(job_id)
            if job and job.stage != JobStage.COMPLETED.value:
                work_dir_to_clean = job.output_dir
                if job.stage != JobStage.CANCELLED.value:
                    job.stage = JobStage.CANCELLED.value
                    job.status_detail = "Đã dừng theo yêu cầu"
                    changed = True
        self._cleanup_work_dir(work_dir_to_clean)
        if changed:
            self._emit_safe(self.job_changed, job_id)
            self._emit_safe(self.counts_changed)

    def _run_phase_ingest(self, job_id: str) -> None:
        with self._lock:
            job = self.jobs.get(job_id)
            cancel_ev = self._cancel_events.get(job_id)
            if not job or self._is_cancelled(job_id, cancel_ev):
                return
            snap = self._snapshot_settings()

        try:
            work_root = snap["user_data_dir"] / "_job_work"
            work_dir = job.ensure_work_dir(work_root)

            # Stage 1: Scrape or parse manual script
            with self._scrape_sem.slot(cancel_ev):
                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")
                with self._lock:
                    job.stage = JobStage.SCRAPING.value
                    job.progress_pct = 12.0
                    job.status_detail = "Đang lấy bài & bình luận..."
                self._emit_safe(self.job_changed, job_id)
                self._emit_safe(self.counts_changed)

                if job.manual_script.strip():
                    logger.info("[Job #%s] Đang phân tích kịch bản nhập tay...", job_id)
                    slug, segments = parse_manual_script(job.manual_script)
                else:
                    logger.info("[Job #%s] Đang cào Threads: %s", job_id, job.source_url)
                    slug, segments = scrape_threads_url(
                        job.source_url,
                        profile_dir=snap["user_data_dir"] / "threads_profile",
                        media_cache_dir=work_dir / "media-cache",
                        comment_mode=job.comment_mode,
                        max_comments=job.max_comments,
                        target_duration_sec=job.target_duration_sec,
                        voice_speed=job.voice_speed,
                        cta_reserve_sec=8.2 if job.layout.mesale_cta_outro_enabled else 0.0,
                    )

                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")

                if job.layout.mesale_cta_outro_enabled and not any(s.seg_id == "cta_mesale" for s in segments):
                    segments.append(build_mesale_cta_segment())

                with self._lock:
                    job.title_slug = slug
                    job.segments = segments
                atomic_write_text(
                    work_dir / "content.json",
                    json.dumps([s.to_dict() for s in segments], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                logger.info("[Job #%s] Thu thập xong %d đoạn (%s).", job_id, len(segments), slug)

            # Stage 2: Teencode & Vision OCR normalization + initial card preview render
            with self._ai_sem.slot(cancel_ev):
                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")
                with self._lock:
                    job.stage = JobStage.NORMALIZING.value
                    job.progress_pct = 35.0
                    job.status_detail = "Đang bung từ viết tắt & dựng thẻ mẫu..."
                self._emit_safe(self.job_changed, job_id)

                uses_vieneu = any(v.startswith("vieneu:") for v in job.selected_voices)
                trans_map = normalize_segments_batch(
                    job.segments,
                    gemini_api_key=snap["gemini_api_key"],
                    gemini_model=snap["gemini_model"],
                    include_emotion_cues=uses_vieneu,
                )
                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")

                atomic_write_text(
                    work_dir / "translation.json",
                    json.dumps(trans_map, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

                router = self._make_tts_router(snap)
                router.assign_voices(job.segments, job.selected_voices, job.voice_assign_mode)
                render_cards_for_job(job.segments, job.layout, work_dir / "cards")
                logger.info("[Job #%s] Đã chuẩn hóa lời đọc & tạo %d thẻ xem trước.", job_id, len(job.segments))

            if self._is_cancelled(job_id, cancel_ev):
                raise InterruptedError("Task cancelled")

            if job.require_review:
                with self._lock:
                    if self._is_cancelled(job_id, cancel_ev):
                        raise InterruptedError("Task cancelled")
                    job.stage = JobStage.AWAITING_REVIEW.value
                    job.progress_pct = 45.0
                    job.status_detail = f"Chờ duyệt ({len(job.enabled_segments)} đoạn)"
                logger.info("[Job #%s] Chờ bạn duyệt nội dung trước khi xuất MP4.", job_id)
                self._emit_safe(self.job_changed, job_id)
                self._emit_safe(self.counts_changed)
                self._emit_safe(self.review_ready, job_id)
            else:
                with self._lock:
                    if self._is_cancelled(job_id, cancel_ev) or self._shutting_down:
                        raise InterruptedError("Task cancelled")
                    self._sync_mesale_cta_segment(job)
                    job.stage = JobStage.SYNTHESIZING.value
                    job.progress_pct = 50.0
                    job.status_detail = "Đang xếp hàng tạo giọng đọc..."
                self._emit_safe(self.job_changed, job_id)
                self._emit_safe(self.counts_changed)
                try:
                    self._render_executor.submit(self._run_phase_render, job_id)
                except RuntimeError:
                    return

        except InterruptedError:
            logger.info("[Job #%s] Đã dừng khâu chuẩn bị theo yêu cầu.", job_id)
            self._mark_cancelled_if_current(job_id, cancel_ev)
        except Exception as exc:
            if self._is_cancelled(job_id, cancel_ev):
                logger.info("[Job #%s] Đã dừng khâu chuẩn bị theo yêu cầu.", job_id)
                self._mark_cancelled_if_current(job_id, cancel_ev)
                return
            logger.exception("[Job #%s] Lỗi khâu chuẩn bị: %s", job_id, exc)
            with self._lock:
                if self._cancel_events.get(job_id) is cancel_ev and not self._is_cancelled(job_id, cancel_ev):
                    job.stage = JobStage.FAILED.value
                    job.error_message = str(exc)
                    job.status_detail = f"Lỗi: {exc}"
            self._emit_safe(self.job_changed, job_id)
            self._emit_safe(self.counts_changed)

    def _run_phase_render(self, job_id: str) -> None:
        with self._lock:
            job = self.jobs.get(job_id)
            cancel_ev = self._cancel_events.get(job_id)
            if not job or self._is_cancelled(job_id, cancel_ev):
                return
            snap = self._snapshot_settings()

        try:
            work_root = snap["user_data_dir"] / "_job_work"
            work_dir = job.ensure_work_dir(work_root)
            atomic_write_text(
                work_dir / "content-reviewed.json",
                json.dumps([s.to_dict() for s in job.segments], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            atomic_write_text(
                work_dir / "translation-reviewed.json",
                json.dumps({s.seg_id: s.spoken_text for s in job.segments}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            # Stage 3: Final card render + multi-voice TTS synthesis
            with self._tts_sem.slot(cancel_ev):
                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")
                with self._lock:
                    job.stage = JobStage.SYNTHESIZING.value
                    job.progress_pct = 55.0
                    job.status_detail = "Đang tạo giọng đọc AI đa luồng..."
                self._emit_safe(self.job_changed, job_id)
                self._emit_safe(self.counts_changed)

                router = self._make_tts_router(snap)
                router.assign_voices(job.segments, job.selected_voices, job.voice_assign_mode)
                render_cards_for_job(job.segments, job.layout, work_dir / "styled-cards")

                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")

                tts_slots = max(1, min(2, snap["max_tts_workers"]))
                per_job_tts_workers = max(1, snap["max_tts_workers"] // tts_slots)

                def _on_tts_progress(done_n: int, total_n: int) -> None:
                    with self._lock:
                        if self._is_cancelled(job_id, cancel_ev):
                            return
                        pct = 55.0 + (done_n / max(1, total_n)) * 25.0
                        job.progress_pct = round(pct, 1)
                        job.status_detail = f"Đang tạo giọng đọc AI ({done_n}/{total_n} đoạn)..."
                    self._emit_safe(self.job_changed, job_id)
                    self._emit_safe(self.counts_changed)

                total_dur = router.synthesize_segments_parallel(
                    job.segments,
                    work_dir / "audio",
                    speed=job.voice_speed,
                    max_workers=per_job_tts_workers,
                    cancel_event=cancel_ev,
                    on_progress=_on_tts_progress,
                )
                logger.info(
                    "[Job #%s] Hoàn tất TTS %d đoạn (tổng %.1fs).",
                    job_id,
                    len(job.enabled_segments),
                    total_dur,
                )

            # Stage 4: FFmpeg GPU/CPU Video Composition (only flat <slug>.mp4 lands in output_root)
            with self._render_sem.slot(cancel_ev):
                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")
                with self._lock:
                    job.stage = JobStage.RENDERING.value
                    job.progress_pct = 84.0
                    job.status_detail = "Đang ghép video 1080x1920 & trộn âm thanh..."
                self._emit_safe(self.job_changed, job_id)

                final_mp4 = compose_final_video(
                    job,
                    work_dir,
                    prefer_nvenc=snap["prefer_nvenc"],
                    cancel_event=cancel_ev,
                    final_mp4_dir=snap["output_root"],
                )

            if not final_mp4.is_file():
                raise RuntimeError(f"Không tìm thấy tệp MP4 đầu ra sau khi ghép: {final_mp4}")

            # Guard against late cancellation right before marking COMPLETED
            with self._lock:
                if self._is_cancelled(job_id, cancel_ev):
                    raise InterruptedError("Task cancelled")
                job.stage = JobStage.COMPLETED.value
                job.progress_pct = 100.0
                job.output_mp4 = str(final_mp4)
                job.status_detail = f"Hoàn tất ({job.total_duration_sec:.1f}s) → {final_mp4.name}"

            self._cleanup_work_dir(work_dir)
            logger.info("[Job #%s] Xuất video thành công: %s", job_id, final_mp4)
            self._emit_safe(self.job_changed, job_id)
            self._emit_safe(self.counts_changed)
            self._emit_safe(self.job_finished, job_id, str(final_mp4))

        except InterruptedError:
            logger.info("[Job #%s] Đã dừng khâu xuất video theo yêu cầu.", job_id)
            self._mark_cancelled_if_current(job_id, cancel_ev)
        except Exception as exc:
            if self._is_cancelled(job_id, cancel_ev):
                logger.info("[Job #%s] Đã dừng khâu xuất video theo yêu cầu.", job_id)
                self._mark_cancelled_if_current(job_id, cancel_ev)
                return
            logger.exception("[Job #%s] Lỗi khâu xuất video: %s", job_id, exc)
            with self._lock:
                if self._cancel_events.get(job_id) is cancel_ev and not self._is_cancelled(job_id, cancel_ev):
                    job.stage = JobStage.FAILED.value
                    job.error_message = str(exc)
                    job.status_detail = f"Lỗi: {exc}"
            self._emit_safe(self.job_changed, job_id)
            self._emit_safe(self.counts_changed)

    def _make_tts_router(self, snap: dict[str, Any] | None = None) -> TTSRouter:
        s = snap if snap is not None else self._snapshot_settings()
        return TTSRouter(
            capcut_device_json=s["capcut_device_json"],
            vieneu_endpoint=s["vieneu_endpoint"],
            vieneu_clone_ref_audio=s["vieneu_clone_ref_audio"],
            vieneu_clone_ref_text=s["vieneu_clone_ref_text"],
        )
