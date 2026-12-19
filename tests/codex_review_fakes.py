"""Synthetic native request graphs for captured Codex review repair tests."""

from auto_coder.codex_wham_client import WhamTurn


def completed_request(task, prompt, *, baseline=None, suffix="B", created_at=2):
    """Expose the native user input and its unique assistant response."""
    request_id = f"{task}~user_{suffix}"
    return [
        WhamTurn(id=request_id, role="user", status="completed", created_at=str(created_at), raw_data={"parent": baseline or f"{task}~assttrn_A", "input_items": [{"type": "message", "role": "user", "content": [{"content_type": "text", "text": prompt}]}]}),
        WhamTurn(id=f"{task}~assttrn_{suffix}", role="assistant", status="completed", created_at=str(created_at + 1), raw_data={"parent": request_id}),
    ]
