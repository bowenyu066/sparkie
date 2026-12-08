"""Workspace-scoped in-memory event bus.

One meeting workspace broadcasts the same event stream to every connected client —
the Zoom panel and a browser workspace are just two subscribers. Persistence lives
in WorkspaceStore; this is the realtime fan-out layer.
"""
import asyncio


class EventBus:
    def __init__(self, queue_limit=256):
        self.queue_limit = queue_limit
        self.subscribers = {}
        self.sequences = {}

    def subscribe(self, workspace_id):
        # One slot beyond the limit is reserved for the notice that the subscription was dropped.
        queue = asyncio.Queue(maxsize=self.queue_limit + 1)
        self.subscribers.setdefault(workspace_id, set()).add(queue)
        return queue

    def unsubscribe(self, workspace_id, queue):
        subscribers = self.subscribers.get(workspace_id)
        if subscribers:
            subscribers.discard(queue)
            if not subscribers:
                del self.subscribers[workspace_id]

    def publish(self, workspace_id, event):
        event = {"workspace_id": workspace_id,
                 "seq": self.sequences.get(workspace_id, 0) + 1, **event}
        self.sequences[workspace_id] = event["seq"]
        for queue in list(self.subscribers.get(workspace_id, ())):
            if queue.qsize() < self.queue_limit:
                queue.put_nowait(event)
            else:
                # A client that cannot keep up loses its subscription rather than blocking the
                # meeting loop, and is told so after the events it already has, so it can reconnect.
                queue.put_nowait({'workspace_id': workspace_id, 'type': 'subscription.dropped'})
                self.unsubscribe(workspace_id, queue)
        return event

    def subscriber_count(self, workspace_id):
        return len(self.subscribers.get(workspace_id, ()))
