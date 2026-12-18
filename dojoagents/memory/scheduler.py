"""Optional single-user, event-driven scheduler. Canonical turns are the durable queue."""

import anyio

from dojoagents.logging import LOGGER
from .admin import PersonalMemory
from .jobs import ScopedWorker, scope_for
from .interfaces import SkillContext


class LocalScheduler:
    def __init__(self, worker: ScopedWorker, principal):
        if not isinstance(worker, ScopedWorker):
            raise ValueError("only the local worker can be scheduled")
        self.worker = worker
        self.principal = principal
        self._wake = anyio.Event()
        self._sessions = set()
        self._sweep = True

    def notify_skill(self, context):
        if context.actor == self.principal.user_id and context.tenant == self.principal.tenant_id and not context.project:
            self._wake.set()

    def owns(self, principal, project):
        return principal == self.principal and not project

    def notify(self, principal, session_id, project):
        if not self.owns(principal, project):
            return False
        if len(self._sessions) >= 128:
            self._sweep = True
        elif not self._sweep:
            self._sessions.add(session_id)
        self._wake.set()
        return True

    async def run(self, *, task_status=anyio.TASK_STATUS_IGNORED):
        if self.worker.scheduler is not None:
            raise RuntimeError("memory scheduler already running")
        self.worker.scheduler = self
        try:
            task_status.started()
            retries = 0
            while True:
                sweep, sessions = self._sweep, self._sessions
                self._sweep, self._sessions, self._wake = False, set(), anyio.Event()
                try:
                    if sweep:
                        await PersonalMemory(self.worker, self.principal).consume(scheduled=True)
                    else:
                        for session in sessions:
                            await self.worker.sync_pending(self.principal, session)
                    state = await self.worker.store.snapshot(scope_for(self.principal))
                    jobs = await self.worker.store.pending(state, self.worker.namespace)
                    retry = any(self.worker.config.extract or job.action == "REFERENCE_SAVED_ASSET" for job in jobs)
                    skills = self.worker.skill_jobs
                    if skills:
                        ctx = SkillContext(self.principal.tenant_id, self.principal.user_id, self.worker.policy.harness_id)
                        if sweep:
                            await skills.plan(self.worker, self.principal)
                        await skills.consume(ctx)
                        retry = retry or bool(await skills.store.pending_jobs(ctx))
                except Exception:
                    LOGGER.exception("Memory reconciliation failed")
                    retry = True
                if retry and retries < 3:
                    with anyio.move_on_after(2**retries) as timeout:
                        await self._wake.wait()
                    retries += 1
                    self._sweep = self._sweep or timeout.cancel_called
                else:
                    retries = 0
                    await self._wake.wait()
        finally:
            self.worker.scheduler = None
