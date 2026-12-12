"""CLI provider adapters for Realtime background tasks."""
import os
from .devin_acp import DevinTaskWorker
from .codex_worker import DEFAULT_CODEX_EFFORT, DEFAULT_CODEX_MODEL, CodexTaskWorker


def _parallel():
    # No limit by default; SPARKIE_TASK_CONCURRENCY sets one if wanted.
    raw = os.getenv('SPARKIE_TASK_CONCURRENCY')
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError('SPARKIE_TASK_CONCURRENCY must be a positive whole number, or unset for no limit')
    return int(raw)


class DisabledWorker:
    backend = model = 'off'

    async def run(self, request, snapshot):
        raise RuntimeError('Background tools are disabled on this server.')


def configured_task_worker():
    # Codex by default: GPT 6.2 Sol at medium reasoning.
    backend = os.getenv('SPARKIE_TASK_BACKEND') or 'codex'
    if backend == 'off':
        return DisabledWorker()
    if backend == 'claude':
        from .claude_worker import DEFAULT_TASK_EFFORT, DEFAULT_TASK_MODEL, ClaudeTaskWorker
        return ClaudeTaskWorker(model=os.getenv('CLAUDE_MODEL') or DEFAULT_TASK_MODEL,
                                effort=os.getenv('CLAUDE_EFFORT') or DEFAULT_TASK_EFFORT,
                                max_parallel=_parallel())
    if backend == 'codex':
        return CodexTaskWorker(model=os.getenv('CODEX_MODEL') or DEFAULT_CODEX_MODEL,
                               effort=os.getenv('CODEX_REASONING_EFFORT') or DEFAULT_CODEX_EFFORT,
                               max_parallel=_parallel())
    if backend == 'devin':
        return DevinTaskWorker(model=os.getenv('DEVIN_MODEL') or 'swe-1-6-fast')
    raise ValueError('SPARKIE_TASK_BACKEND must be off, claude, codex or devin')
