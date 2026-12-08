"""Durable transcript and bounded, asynchronous background jobs."""
import asyncio
import contextlib
from dataclasses import asdict
import json
from pathlib import Path
import time
from uuid import uuid4

from .task_workers import CodexTaskWorker, DevinTaskWorker, configured_task_worker
from .providers import ProviderError

# Failures the room should hear explained, since only the owner can fix them.
_LOGIN_NOTE = ("The background worker's {cli} sign-in on this computer has expired, so it could not start. Say "
               "that the owner needs to sign the worker in again ({command}); do not offer to retry until then.")
FAILURE_NOTES = {
    'claude_login_expired': _LOGIN_NOTE.format(cli='Claude', command='claude auth login'),
    'codex_login_expired': _LOGIN_NOTE.format(cli='Codex', command='codex login'),
    'codex_usage_limit': "The background worker has reached its Codex usage limit, so it could not do this. Say so briefly.",
    'claude_unavailable': 'The Claude command-line tool is not installed on this computer.',
    'codex_unavailable': 'The Codex command-line tool is not installed on this computer.',
}
from .task_artifacts import materialize_result
from .task_scope import obsolete_references, refers_to_job

MAX_INTERIM_CHARS = 600
MAX_INTERIM_REPORTS = 6


class TranscriptLedger:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.records = []
        self.seen = set()

    def append(self, record):
        record = asdict(record) if not isinstance(record, dict) else dict(record)
        identifier = record.get('event_id')
        if identifier and identifier in self.seen:
            return
        if identifier:
            self.seen.add(identifier)
        with (self.directory / 'transcript.jsonl').open('a') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        self.records.append(record)

    def snapshot(self):
        # JSON round trip: each task owns an immutable, complete snapshot.
        return json.loads(json.dumps(self.records))


class TaskCenter:
    def __init__(self, ledger, worker, emit):
        self.ledger, self.worker, self.emit = ledger, worker, emit
        self.jobs, self.runners = {}, {}
        # A worker that runs one process per task (Claude) has no limit unless one is configured
        # (max_parallel None); persistent single-session workers (Devin) and Codex keep one at a time.
        limit = getattr(worker, 'max_parallel', 1)
        self.max_parallel = None if limit is None else max(1, int(limit))
        self.semaphore = (contextlib.nullcontext() if self.max_parallel is None
                          else asyncio.Semaphore(self.max_parallel))
        self.notifications = asyncio.Queue()
        self.notified = set()
        self.announcement_order = -1
        self.updates = {}
        self.warmup = None
        self.closing = False

    def start(self):
        if hasattr(self.worker, 'start') and self.warmup is None:
            async def prepare():
                self.emit('task_backend_starting', backend=self.worker.backend)
                try:
                    await self.worker.start()
                    self.emit('task_backend_ready', backend=self.worker.backend, model=self.worker.model,
                              agent_session_id=self.worker.session_id)
                except Exception as exc:
                    self.emit('task_backend_failed', backend=self.worker.backend, error_type=type(exc).__name__)
            self.warmup = asyncio.create_task(prepare())

    def _save(self, job, strict=False):
        """Persist all jobs and report this one. Only submit is strict: elsewhere a failed write
        must not hide a status change, and the next save rewrites every job anyway."""
        announce = job.get('announce', True)
        notice = job.get('announcement')
        if announce and job['status'] in ('completed', 'failed') and (notice is None or notice.get('interim')):
            # The final result replaces an interim report, heard or not; attempts keep counting up so
            # an offer of the interim can never confirm or defer the result.
            job['announcement'] = {'state': 'pending', 'attempt': (notice or {}).get('attempt', 0),
                                   'order': self._next_order()}
            job.pop('interim_news', None)  # it described the last report, not the result
        path = self.ledger.directory / 'tasks.json'
        temporary = path.with_suffix('.tmp')
        # Progress events rewrite this file often, and several tasks may run at once, so it holds
        # metadata only: each transcript snapshot is written once to its own file, and artifact
        # content stays in memory and on the workspace channel.
        try:
            temporary.write_text(json.dumps([self._record(j) for j in self.jobs.values()],
                                            ensure_ascii=False, indent=2))
            temporary.replace(path)
        except OSError as exc:
            if strict:
                raise
            self.emit('task_save_failed', task_id=job['task_id'], status=job['status'], error_type=type(exc).__name__)
        self.emit('background_task', **{k: v for k, v in job.items() if k != 'snapshot'})
        # Results of dispatcher-started work are not spoken from here; the dispatcher decides that.
        if announce and job['status'] in ('completed', 'failed') and job['task_id'] not in self.notified:
            self.notified.add(job['task_id'])
            self.notifications.put_nowait(self.status(job['task_id']))

    def _next_order(self):
        self.announcement_order += 1
        return self.announcement_order

    def _interim(self, job, text, news=True):
        """A running worker reported where it stands. Keep it for status questions and, for work the
        voice announces, queue it to be said; dispatcher-started work is reported by the dispatcher."""
        reports = job.setdefault('interim_reports', [])
        if reports and reports[-1]['text'] == text:
            return
        notice = job.get('announcement') or {}
        if not news and notice.get('interim') and notice.get('state') == 'pending' and job.get('interim_news'):
            return  # a report nobody has heard yet says more than "nothing new"
        reports.append({'text': text, 'at': time.time(), 'offered': False, 'news': news})
        del reports[:-MAX_INTERIM_REPORTS]
        # news False: the worker said nothing in time and the harness reports only that it still runs.
        # That never replaces what the worker last found, which stays under "interim".
        if news or not job.get('interim'):
            job['interim'] = text
        job.update(interim_news=news, interim_at=time.time())
        if job.get('announce', True):
            # This notice may replace one whose offer is still being said. If that offer carried the
            # worker's own report, an interruption must bring the report back, not just "nothing new".
            unheard = bool(notice.get('interim') and (notice.get('news') if notice.get('state') == 'offered'
                                                      else notice.get('state') == 'pending' and notice.get('unheard')))
            job['announcement'] = {'state': 'pending', 'attempt': notice.get('attempt', 0),
                                   'order': self._next_order(), 'interim': True, 'unheard': unheard and not news}

    @staticmethod
    def _withdraw_interim(job):
        for key in ('interim', 'interim_news', 'interim_at', 'interim_reports'):
            job.pop(key, None)
        if (job.get('announcement') or {}).get('interim'):
            # Preserve the attempt number so a later announcement cannot reuse it.
            job['announcement']['state'] = 'withdrawn'

    def _record(self, job):
        record = {k: v for k, v in job.items() if k not in ('snapshot', 'artifact')}
        if job.get('artifact'):
            record['artifact'] = {k: v for k, v in job['artifact'].items() if k != 'content'}
        return record

    def _write_snapshot(self, job):
        directory = self.ledger.directory / 'task-snapshots'
        directory.mkdir(exist_ok=True, mode=0o700)
        path = directory / f"{job['task_id']}-r{job.get('revision', 0)}.json"
        path.write_text(json.dumps(job['snapshot'], ensure_ascii=False))
        job['snapshot_file'] = str(path)

    def pending_announcements(self):
        def waiting(job):
            notice = job.get('announcement', {})
            # An interim report is news only while its task still runs; the result supersedes it.
            return notice.get('state') == 'pending' and (
                not notice.get('interim') or (job['status'] == 'running' and not job.get('updates_closed')))
        return [self.status(job['task_id']) for job in sorted(
            (j for j in self.jobs.values() if waiting(j)), key=lambda j: j['announcement']['order'])]

    def mark_output_origin(self, task_id):
        self.jobs[task_id]['zoom_output_origin'] = 'addressed_turn'
        self._save(self.jobs[task_id])

    def supersede_zoom_results(self, text):
        """Revise delivery eligibility as soon as a final explicit scope change arrives."""
        for reference in obsolete_references(text):
            matching = [job for job in self.jobs.values()
                        if (job.get('zoom_output_origin') == 'addressed_turn' or job.get('announce') is False)
                        and job['status'] in ('queued', 'running') and refers_to_job(reference, job)]
            if len(matching) != 1:
                continue
            job = matching[0]
            revision = job.get('revision', 0)
            if job.get('superseded_revision') != revision:
                job['superseded_revision'] = revision
                self._withdraw_interim(job)
                self._save(job)

    def offer_announcements(self, task_ids):
        offers = []
        for task_id in task_ids:
            job = self.jobs[task_id]
            notice = job['announcement']
            if notice['state'] != 'pending':
                continue
            notice.update(state='offered', attempt=notice['attempt'] + 1)
            if notice.get('interim'):
                notice['news'] = job.get('interim_news', True) is not False
            for report in job.get('interim_reports', []):
                report['offered'] = True  # the voice has it now; the result should add to it, not repeat it
            self._save(job)
            offers.append({'task_id': task_id, 'attempt': notice['attempt']})
        return offers

    def defer_announcements(self, offers):
        # Offered means context supplied, never that a listener heard the result.
        for offer in offers:
            job = self.jobs.get(offer['task_id'], {})
            notice = job.get('announcement', {})
            if notice.get('state') == 'offered' and notice['attempt'] == offer['attempt']:
                notice['state'] = 'pending'
                self._save(job)
            elif (notice.get('state') == 'pending' and notice.get('interim') and notice['attempt'] == offer['attempt']
                  and job.get('interim_news') is False and notice.get('unheard')):
                # Word that nothing is new replaced the notice while this offer was being said. The offer
                # carried the worker's own report and nobody heard it, so that report is news again.
                job['interim_news'] = True
                self._save(job)

    def confirm_announcement(self, task_id, attempt):
        job = self.jobs.get(task_id)
        notice = job.get('announcement', {}) if job else {}
        if (type(attempt) is not int or notice.get('attempt') != attempt or
                notice.get('state') not in ('offered', 'confirmed')):
            return False
        if notice['state'] != 'confirmed':
            notice['state'] = 'confirmed'
            self._save(job)
            self.emit('background_notification_confirmed', task_id=task_id, attempt=attempt,
                      basis='explicit_human_confirmation')
        return True

    def submit(self, request, artifact_title=None, access='full', announce=True, model=None, accounts=False):
        """access 'full' is the normal worker; 'research' may only read, look things up and write in its
        own task folder. announce=False keeps the result out of the voice model's automatic
        announcements. model picks this task's model on a worker that supports it (supports_model);
        other workers run their own model and the choice is only recorded. accounts=True lets a full-access
        worker use the owner's connected accounts and personal settings; otherwise it starts clean."""
        if self.closing:
            return {'error': 'task_center_closed'}
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 80):
            return {'error': 'invalid_model'}
        if access not in ('full', 'research'):
            return {'error': 'invalid_access'}
        if type(accounts) is not bool:
            return {'error': 'invalid_accounts'}
        if access == 'research' and not getattr(self.worker, 'supports_access', False):
            return {'error': 'research_access_unsupported'}
        if not isinstance(request, str) or not request.strip() or len(request) > 8000:
            return {'error': 'invalid_request'}
        if artifact_title is not None:
            if not isinstance(artifact_title, str) or not artifact_title.strip() or len(artifact_title) > 80:
                return {'error': 'invalid_artifact_title'}
            artifact_title = ' '.join(artifact_title.split())
        task_id = uuid4().hex[:12]
        snapshot = self.ledger.snapshot()
        job = {'task_id': task_id, 'request': request, 'artifact_title': artifact_title,
               'status': 'queued', 'created_at': time.time(), 'access': access, 'announce': bool(announce),
               'requested_model': model,
               # The owner's own accounts (mail, calendar, Drive...) only when asked for, and never
               # with research access, which has no integrations at all.
               'accounts': accounts and access == 'full',
               'transcript_records': len(snapshot), 'snapshot': snapshot,
               'context_note': 'All finalized transcript available at delegation; newer speech is not included. '
                               'The request also carries speech heard directly by Realtime.'}
        self.jobs[task_id] = job
        self.updates[task_id] = asyncio.Queue()
        try:
            self._write_snapshot(job)
            self._save(job, strict=True)
        except OSError:
            # Nothing runs unless it was recorded; the caller may safely try again.
            self.jobs.pop(task_id, None)
            self.updates.pop(task_id, None)
            return {'error': 'persist_failed'}
        self.runners[task_id] = asyncio.create_task(self._run(job))
        return {'task_id': task_id, 'status': 'queued', 'awaiting_background': True,
                'artifact_title': artifact_title,
                'transcript_records': len(snapshot), 'context_note': job['context_note']}

    async def _run(self, job):
        try:
            await self._run_worker(job)
        except asyncio.CancelledError:
            job['status'] = 'cancelled'
        except Exception as exc:
            if job['status'] == 'cancelled' or job.get('superseded_revision') == job.get('revision', 0):
                job['status'] = 'cancelled'
            else:
                job.update(status='failed', error_type=type(exc).__name__)
                code = exc.args[0] if isinstance(exc, ProviderError) and exc.args else None
                if isinstance(code, str) and code.isidentifier() and len(code) <= 60:
                    job['error'] = code
                    if code in FAILURE_NOTES:
                        job['note'] = FAILURE_NOTES[code]
        finally:
            job['finished_at'] = time.time()
            self._save(job)

    async def _run_worker(self, job):
        async with self.semaphore:
            revision = job.get('revision', 0)
            if job['status'] != 'queued' or job.get('superseded_revision') == revision:
                job['status'] = 'cancelled'
                return
            chosen = job.get('requested_model') if getattr(self.worker, 'supports_model', False) else None
            job.update(status='running', started_at=time.time(),
                       backend=getattr(self.worker, 'backend', 'unknown'),
                       model=chosen or getattr(self.worker, 'model', None))
            self._save(job)
            def progress(**fields):
                interim, news = fields.pop('interim', None), fields.pop('interim_news', True) is not False
                revision = job.get('revision', 0)
                current = (fields.pop('interim_revision', None) in (None, revision)
                           and job.get('superseded_revision') != revision)
                closed = job.get('updates_closed')  # read before this update: a result ends the reports
                job.update(**fields, progress_at=time.time())
                # Only a report about the request as it stands now, from a worker that has not returned.
                if isinstance(interim, str) and interim.strip() and job['status'] == 'running' and current \
                        and not closed and not job.get('updates_closed'):
                    self._interim(job, interim.strip()[:MAX_INTERIM_CHARS], news)
                self._save(job)
            extra = {'access': job.get('access', 'full')} if getattr(self.worker, 'supports_access', False) else {}
            if chosen:
                extra['model'] = chosen
            if job.get('accounts') and getattr(self.worker, 'supports_accounts', False):
                extra['accounts'] = True
            if getattr(self.worker, 'supports_updates', False):
                result = await self.worker.run_with_progress(
                    job['request'], job['snapshot'], progress, updates=self.updates[job['task_id']],
                    initial_revision=revision, **extra)
            elif hasattr(self.worker, 'run_with_progress'):
                result = await self.worker.run_with_progress(job['request'], job['snapshot'], progress, **extra)
            else:
                result = await self.worker.run(job['request'], job['snapshot'])
            job['updates_closed'] = True
            # Some adapters consume updates without emitting an applied_revision progress event.
            if self.updates[job['task_id']].empty():
                revision = job.get('revision', revision)
            revision = job.get('applied_revision', revision)
            self.emit('background_result_arrived', task_id=job['task_id'], revision=revision)
            if self._discard_stale_result(job, revision):
                return
            # Research work may write only in its own task folder, so it may publish a document only
            # from there; reading any path it names would let it push other workspace files to the meeting.
            research = job.get('access') == 'research'
            materialized = {'result': result}
            if not research or job.get('output_directory'):
                roots = {'roots': [job['output_directory']]} if research else {}
                materialized = await asyncio.to_thread(materialize_result, result,
                                                       getattr(self.worker, 'workspace', Path.cwd()), **roots)
            if not self._discard_stale_result(job, revision):
                job.update(materialized, status='completed')

    def _discard_stale_result(self, job, revision):
        if (job['status'] == 'running' and job.get('revision', 0) == revision
                and job.get('superseded_revision') != revision):
            return False
        job['status'] = 'cancelled'
        self.emit('background_result_discarded', task_id=job['task_id'], revision=revision)
        return True

    def status(self, task_id):
        job = self.jobs.get(task_id)
        if not job:
            return {'error': 'unknown_task'}
        status = {k: v for k, v in job.items() if k not in ('snapshot', 'artifact')}
        if job.get('artifact'):
            status['artifact'] = {'source_path': job['artifact']['source_path']}
        return json.loads(json.dumps(status))

    def update(self, task_id, request, accounts=False):
        job = self.jobs.get(task_id)
        if not job:
            return {'error': 'unknown_task'}
        if type(accounts) is not bool:
            return {'error': 'invalid_accounts'}
        if job.get('updates_closed'):
            return {'error': 'task_already_finishing', 'status': job['status'],
                    'note': 'The worker already returned its result. This request was not changed.'}
        running_update = (job['status'] == 'running'
                          and getattr(self.worker, 'supports_updates', False))
        if job['status'] != 'queued' and not running_update:
            return {'error': 'task_already_started', 'status': job['status'],
                    'note': 'This request was not changed. Do not claim the running action was redirected.'}
        if not isinstance(request, str) or not request.strip() or len(request) > 8000:
            return {'error': 'invalid_request'}
        # Only a worker that enforces the flag starts without the accounts; others just record it.
        gains_accounts = (accounts and not job.get('accounts') and job.get('access') == 'full'
                          and getattr(self.worker, 'supports_accounts', False))
        if gains_accounts and job['status'] != 'queued':
            # A running worker's tools are fixed at launch; it cannot gain the owner's accounts.
            return {'error': 'accounts_need_new_task', 'status': job['status'],
                    'note': "This task started without the user's accounts and cannot gain them. If they are "
                            'needed, cancel it and delegate a new task with the complete request and needs_accounts.'}
        # Stage the new revision on disk first: if that fails, neither the job nor the worker changes.
        staged = {'task_id': task_id, 'revision': job.get('revision', 0) + 1, 'snapshot': self.ledger.snapshot()}
        try:
            self._write_snapshot(staged)
        except OSError:
            return {'error': 'persist_failed'}
        job.setdefault('request_history', []).append({'request': job['request'],
                                                     'revision': job.get('revision', 0)})
        if gains_accounts:
            job['accounts'] = True  # still queued: the worker starts with them
        job.update(request=request, snapshot=staged['snapshot'], snapshot_file=staged['snapshot_file'],
                   transcript_records=len(self.ledger.records), updated_at=time.time(),
                   revision=staged['revision'])
        self._withdraw_interim(job)
        if running_update:
            self.updates[task_id].put_nowait((request, job['snapshot'], job['revision']))
            job.update(update_delivery='pending',
                       progress='Update queued for the worker; completed actions are not rolled back')
        self._save(job)
        return self.status(task_id)

    def cancel(self, task_id):
        runner = self.runners.get(task_id)
        if runner and not runner.done() and not runner.cancelling():
            runner.cancel()
            job = self.jobs[task_id]
            job.update(status='cancelled', finished_at=time.time())
            self._save(job)
        return self.status(task_id)

    async def close(self):
        self.closing = True
        if self.warmup:
            self.warmup.cancel()
        for runner in self.runners.values():
            if not runner.cancelling():
                runner.cancel()
        # The whole voice session is ending: close the persistent process now,
        # rather than waiting for a turn cancellation to consume the web shutdown grace period.
        if hasattr(self.worker, 'close'):
            await self.worker.close()
        await asyncio.gather(*self.runners.values(), return_exceptions=True)
        if self.warmup:
            await asyncio.gather(self.warmup, return_exceptions=True)
        # A runner cancelled before its first scheduling never enters its finally block.
        for job in self.jobs.values():
            if job['status'] in ('queued', 'running'):
                job.update(status='cancelled', finished_at=time.time())
                self._save(job)
