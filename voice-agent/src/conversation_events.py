"""Log recognized speech, tool lifecycles and timing without storing audio."""

import time

from session_trace import trace


def observe(session):
    started = time.monotonic()
    calls = {}

    @session.on("conversation_item_added")
    def message(event):
        item = event.item
        if item.type != "message" or item.role not in ("user", "assistant"):
            return
        timings = {key + "_ms": round(value * 1000)
                   for key, value in item.metrics.items()
                   if key in ("e2e_latency", "transcription_delay", "started_speaking_at",
                              "stopped_speaking_at", "playback_latency") and value is not None}
        trace("transcript", role=item.role, text=item.text_content, message_id=item.id,
              interrupted=item.interrupted, **timings)

    @session.on("user_state_changed")
    def user(event):
        # Final transcript events can arrive after the reply has already begun.
        # State changes are diagnostic markers, not speech boundaries.
        trace("user_state", state=event.new_state)

    @session.on("agent_state_changed")
    def agent(event):
        trace("agent_state", state=event.new_state)

    @session.on("tool_execution_updated")
    def tool(event):
        update = event.update
        if update.type == "tool_call_started":
            call = update.function_call
            calls[call.call_id] = (call.name, time.monotonic())
            trace("tool_start", name=call.name, call_id=call.call_id, arguments=call.arguments)
        elif update.type == "tool_call_ended":
            name, begin = calls.pop(update.call_id, (None, None))
            trace("tool_end", name=name, call_id=update.call_id, status=update.status,
                  duration_ms=round((time.monotonic() - begin) * 1000) if begin else None,
                  result=(update.message or "")[:1500])

    @session.on("error")
    def error(event):
        trace("agent_error", error_type=type(event.error).__name__, detail=str(event.error)[:500])

    @session.on("close")
    def close(event):
        trace("agent_closed", reason=event.reason, duration_ms=round((time.monotonic() - started) * 1000))


def observe_duplex(duplex):
    """Measure gaps on GPT Live's shared audio timeline even for overlapping turns."""
    user_end = None
    assistant_end = None

    @duplex.on("delegation_created")
    def delegation(event):
        trace("delegation", delegation_id=event.id, source=event.source, mode=event.mode)

    @duplex.on("openai_server_event_received")
    def timing(event):
        nonlocal user_end, assistant_end
        kind = event.get("type")
        if kind == "session.started":
            user_end = assistant_end = None
        elif kind == "session.input_transcript.delta":
            user_end = event.get("end_ms")
        elif kind == "session.output_transcript.delta":
            start = event.get("start_ms")
            if start is not None and (assistant_end is None or start - assistant_end > 500):
                trace("model_voice_onset", start_ms=start, last_user_end_ms=user_end,
                      model_speech_gap_ms=start - user_end if user_end is not None else None)
                user_end = None
            assistant_end = event.get("end_ms")
