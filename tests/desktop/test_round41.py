"""Codex round 41 — content posting on the PC (plan-audit-gaps-41.md)."""

from __future__ import annotations

from typing import Any

from test_content_desk import _clip, setup  # noqa: F401 — ``setup`` is the fixture


def test_41_06_a_clip_whose_upload_is_unclear_is_never_planned_again(setup: Any) -> None:  # noqa: F811
    s = setup
    clip_id = _clip(s)
    clip = s.desk.clip(clip_id)
    channel = next(iter(s.desk.settings.channels.values()))
    post = s.desk.posts.plan(
        channel=channel, artifact=clip_id, artifact_sha=clip.sha256, title="Titel", caption="Text",
        trigger="noah:1", due_at=s.clock(),
    )  # fmt: skip
    s.desk.posts.mark(
        post.id, "failed", expect=("planned",), error="Upload unklar, nicht prüfbar — bitte prüfen"
    )
    assert clip_id in s.desk._busy_clips()
    s.desk.posts.mark(post.id, "failed", expect=("failed",), error="YouTube lehnt die Datei ab")
    assert clip_id not in s.desk._busy_clips()  # a clear refusal frees the clip again
