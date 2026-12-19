"""The full ConvoBox loop: mic -> VAD -> STT -> Orchestrator -> backend -> TTS -> speakers.

This is the missing top of the stack: spike.py stops at the transcript
(mic front-half), and the adapters were UAT'd by injecting text into the
Orchestrator (back-half). This script is the first entrypoint that runs
the whole product loop against a real backend.

    python scripts/run_convobox.py                  # opencode on localhost:4096 (config default)
    python scripts/run_convobox.py --config convobox.yaml
    python scripts/run_convobox.py --text "run the tests"   # one utterance, no mic
    python scripts/run_convobox.py --text "..." --mute      # and no speakers

Echo handling is layered, and how much duplex you get depends on config:

1. Overlap gate (always on): utterances whose audio OVERLAPPED a playing
   response are dropped. Overlap, not "is playing right now" -- the VAD
   only emits an utterance after its trailing silence, so echo of the
   response usually arrives just AFTER playback ended (confirmed in the
   first same-room UAT), and a naive is_playing() check misses it.
2. Text-level echo filter (always on): a transcript whose tokens mostly
   match what we just spoke is treated as echo and dropped (catches echo
   that slips past the timing window through long reverb / delayed devices).
3. Signal-level AEC (opt-in via audio.echo_cancellation): a WebRTC echo
   canceller fed the playback as a far-end reference. When on, it removes
   the assistant's voice from the mic signal so full-duplex barge-in is
   safe; without it the open mic would transcribe the assistant back.

Barge-in for ordinary speech (interaction.interrupt_preset = "conversational" /
"halt" / "take-over") requires echo_cancellation on -- otherwise the
assistant's own voice would interrupt it. The safeword is the exception: a
hard stop is honored mid-playback ALWAYS, regardless of AEC, which is the
barge-in that matters for safety. See docs/DESIGN-echo-and-barge-in.md and
docs/DESIGN-barge-in.md (the two-axis preset grid).

Exit with Ctrl+C. The safeword does NOT exit the app -- it hard-stops the
backend's current work and keeps listening, per the Orchestrator contract
(spike.py exits on it because spike.py has no backend to stop).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import time
import webbrowser
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np

# Inserted (not relied on as a package import) so this file works identically
# run directly (`python scripts/run_convobox.py`) and imported as
# scripts.run_convobox (e.g. from a pytest test).
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _console import use_utf8_console

from convobox.adapters import create_backend_adapter
from convobox.adapters.base import BackendEvent, BackendEventType
from convobox.adapters.codex import _CODEX_APPROVE_MODE_ERROR
from convobox.approval import ApprovalDetector
from convobox.audio.ack_tones import SAMPLE_RATE_HZ as ACK_TONE_SAMPLE_RATE_HZ
from convobox.audio.ack_tones import generate_ack_tone, generate_working_tone
from convobox.audio.incident_capture import IncidentCapture
from convobox.audio.playback import AudioPlayer
from convobox.config import (
    detect_acp_approve_unsupported,
    detect_approval_phrase_in_hotwords,
    detect_claude_code_approval_gap,
    detect_permission_conflict,
    detect_working_dir_not_git,
    load_config,
    resolve_config_path,
    write_aec_estimate,
)
from convobox.confirmword.plausibility import implausible_approval_reason
from convobox.interrupt_presets import resolve_preset
from convobox.listening_pause import PauseListeningDetector
from convobox.orchestrator.orchestrator import Orchestrator, strip_code_for_speech
from convobox.paths import default_log_path, migrate_legacy_layout
from convobox.response_tiering import ContinueDetector
from convobox.resumeword import ResumeWordDetector
from convobox.safeword.detector import SafewordDetector
from convobox.startup import _resolve_convobox_version, startup_announcement
from convobox.stt.base import STTEngine, TranscriptResult
from convobox.stt.corrections import TranscriptCorrector
from convobox.summary import ClaudeCliSummarizer
from convobox.tts.base import TTSEngine
from convobox.tts.factory import DEFAULT_VOICES_DIR, create_tts_engine
from convobox.tui import ConversationTuiState, TuiStatus, render_conversation_frame
from convobox.tui.render import _RESET as _ANSI_RESET
from convobox.tui.render import _heartbeat_color
from convobox.web.bridge import WebEventForwarder
from convobox.web.history import HistoryDB, new_session_id
from convobox.web.stream import EventBroadcaster

log = logging.getLogger("convobox.run")

# 2026-09-04, was the bare relative string "convobox-tui.log" (resolved
# against whatever CWD `convobox` happened to be run from) -- see
# convobox.paths' own module docstring.
_TUI_LOG_FILE = str(default_log_path())

# Utterances that started up to this long after playback ended still count
# as overlapping it: room reverb plus VAD/timestamp slop.
ECHO_GRACE_S = 0.3

# Bounds for grace_s_for_last_response()'s extension: how much extra grace
# an UNDER-CANCELLING verdict earns, per dB of remaining echo headroom, and
# the hard ceiling on the total window regardless of how bad the reading
# was. NOT live-tuned -- derived from the [E8] incident log's own numbers
# (headroom commonly 8-14dB during a bad mic+speaker session, which this
# maps to roughly 0.4-0.7s of extra grace) but the exact constants need a
# real UAT pass on real hardware to confirm; see docs/UAT-checklist.md.
_GRACE_EXTENSION_PER_DB = 0.05
_MAX_GRACE_S = 1.0

# Cross-process mutex for mic mode: an arbitrary fixed localhost port held
# for the process lifetime. A socket bind (unlike a lockfile) can't go
# stale -- the OS releases it the instant the holder dies, however it dies.
SINGLE_INSTANCE_PORT = 47613


def acquire_single_instance_lock(port: int = SINGLE_INSTANCE_PORT) -> socket.socket | None:
    """Try to become THE listening instance; None means someone already is.

    Mic mode refuses to start a second logical instance (mic contention,
    split conversation -- docs/UAT-checklist.md [O1]; note the corrected
    process-counting guidance there). The port is injectable so tests can
    exercise exclusivity on a throwaway port -- the default port is
    legitimately held whenever a real ConvoBox is listening on this
    machine, which is exactly when the dev suite tends to be running.
    """
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", port))
    except OSError:
        lock.close()
        return None
    return lock

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _norm_tokens(text: str) -> set[str]:
    return {match.group(0).lower() for match in _WORD_RE.finditer(text)}


def token_overlap_ratio(transcript: str, response: str) -> float:
    """Share of transcript tokens that occur in the response text."""
    transcript_tokens = _norm_tokens(transcript)
    response_tokens = _norm_tokens(response)
    if not transcript_tokens or not response_tokens:
        return 0.0
    return len(transcript_tokens & response_tokens) / len(transcript_tokens)


def _echo_match_suffix(transcript: str, last_response: str) -> str:
    overlap = token_overlap_ratio(transcript, last_response)
    if overlap == 0.0:
        return "[echo-match: 0.00 -- does NOT match what was playing; possible real speech]"
    return f"[echo-match: {overlap:.2f} of tokens in last response]"


@dataclass
class LastSpokenResponse:
    """Shared observer state; the mic loop must only inspect the latest response."""

    text: str = ""


# Backchannels/continuers -- "mm-hmm", "yeah", "right" -- signal "I'm
# listening, keep going," the OPPOSITE of a bid for the floor (Schegloff
# 1982; Ward & Tsukahara 2000; see docs/CONVERSATION-DESIGN-REFERENCES.md).
# A speech-triggered barge-in must not fire on them (docs/DESIGN-barge-in.md,
# "Backchannel filtering"). Deliberately small and auditable, like the
# detector classes' phrase lists -- not exhaustive, covers the common
# English continuers.
_BACKCHANNEL_TOKENS: frozenset[str] = frozenset(
    {
        "mm", "mhm", "mmhmm", "uh", "huh", "uhhuh", "hmm",
        "yeah", "yep", "yup", "right", "oh", "ok", "okay",
        "sure", "wow", "really", "gotcha",
    }
)

# Short acknowledgment PHRASES -- same continuer role as _BACKCHANNEL_TOKENS
# above, but multi-word, so a single-token subset check can't catch them.
# Live-confirmed, 2026-07-20 (UAT session .aec-dumps/20260720-205724 +
# convobox-tui.log): "Okay, get it.", "Thank you very much." and similar
# short acknowledgments were each missing exactly one word from
# _BACKCHANNEL_TOKENS ("get"/"it", "thank"/"you"/"very"/"much"), so the
# whole-utterance subset check failed and interrupt_preset=conversational
# treated them as full barge-ins -- the user's own live description was
# "I'm waiting for your playback to finish, but it never does." Matched
# by EXACT token-set equality (not subset, unlike _BACKCHANNEL_TOKENS)
# specifically so adding a phrase here can't accidentally swallow real
# commands that merely happen to contain one of these words (see
# is_backchannel's docstring for why "yeah, but stop the deploy" must
# stay a real interrupt). Deliberately small and auditable, same spirit
# as _BACKCHANNEL_TOKENS -- not exhaustive.
_BACKCHANNEL_PHRASES: frozenset[frozenset[str]] = frozenset(
    frozenset(_norm_tokens(phrase))
    for phrase in (
        "get it", "got it", "ok get it", "okay get it", "ok got it", "okay got it",
        "thank you", "thanks", "thank you very much", "thanks a lot", "thanks so much",
        "no problem", "you're welcome", "sounds good", "got you", "understood",
        "makes sense", "fair enough", "good point", "noted", "will do", "roger that",
    )
)


def is_backchannel(text: str) -> bool:
    """True when `text` is made up ENTIRELY of backchannel/continuer tokens,
    or is an EXACT match (as a whole utterance) for one of the short
    acknowledgment phrases in _BACKCHANNEL_PHRASES.

    Whole-utterance classification, not phrase matching: "yeah, but stop
    the deploy" is NOT a backchannel (real content beyond the continuer),
    but "yeah" or "okay, right" alone is. Empty transcripts are not
    backchannels -- other gates already drop empty text; this only
    classifies utterances that actually said something.
    """
    tokens = _norm_tokens(text)
    if not tokens:
        return False
    if tokens.issubset(_BACKCHANNEL_TOKENS):
        return True
    return tokens in _BACKCHANNEL_PHRASES


# Below this echo-to-ambient headroom there's effectively no echo present
# to cancel -- reading attenuation as "success" here is meaningless.
AEC_MEASURABLE_ECHO_DB = 3.0


def interpret_aec_stats(attenuation_db: float | None, ceiling_db: float | None) -> str:
    """One-line verdict tag for an AEC stats line.

    Three real cases, learned the hard way in live UAT where the old
    two-way logic screamed "success" at total silence:

    - ceiling near zero: no echo reached the mic AT ALL. The usual cause
      is that no audio is reaching the room (dead/muted/misrouted output
      device) -- NOT successful cancellation. This is the case that would
      have flagged the silent-endpoint problem immediately.
    - positive ceiling, attenuation near it: genuine floor-limited
      success -- echo cancelled down to the room's own noise.
    - positive ceiling, attenuation well below it: AEC underperforming;
      real echo headroom remains (usually a wrong delay hint).
    """
    if attenuation_db is None or ceiling_db is None:
        return ""
    if ceiling_db < AEC_MEASURABLE_ECHO_DB:
        return (
            "  [NO ECHO DETECTED: barely any speaker sound is reaching the mic -- "
            "check the output device is audible; this is NOT a cancellation result]"
        )
    if attenuation_db >= ceiling_db - 2.0:
        return "  [FLOOR-LIMITED: echo cancelled down to room noise -- success]"
    return (
        f"  [UNDER-CANCELLING: ~{ceiling_db - attenuation_db:.1f}dB of echo headroom "
        "remains -- try tuning aec_delay_ms]"
    )


def grace_s_for_last_response(
    attenuation_db: float | None, ceiling_db: float | None, base_grace_s: float = ECHO_GRACE_S
) -> float:
    """How long to protect the overlap gate's window after the NEXT
    playback ends, given the AEC verdict from the response that JUST
    finished (see interpret_aec_stats -- same thresholds, so a reading
    that logs FLOOR-LIMITED here also returns base_grace_s here).

    A response that came back FLOOR-LIMITED or with no measurable echo at
    all (NO ECHO DETECTED) gives no reason to extend past the base grace
    window -- nothing suggests residual echo is likely to leak through as
    apparent "new speech" in the tail right after playback. A response
    that came back UNDER-CANCELLING means real, uncancelled echo energy
    was present; extends proportionally to the remaining headroom,
    capped at _MAX_GRACE_S so a single bad reading can't suppress
    listening for an unbounded stretch. This is a bounded, well-reasoned
    default derived directly from the [E8] incident's own log data, NOT
    a live-tuned value -- see the module-level constants' own comment.
    """
    if attenuation_db is None or ceiling_db is None or ceiling_db < AEC_MEASURABLE_ECHO_DB:
        return base_grace_s
    headroom_db = ceiling_db - attenuation_db
    if headroom_db <= 2.0:  # matches interpret_aec_stats's FLOOR-LIMITED threshold
        return base_grace_s
    return min(base_grace_s + headroom_db * _GRACE_EXTENSION_PER_DB, _MAX_GRACE_S)


# Prefixed to a barge-in utterance so the backend knows its previous
# response wasn't fully heard (we can't edit backend session history the
# way realtime APIs truncate theirs -- see docs/DESIGN-echo-and-barge-in.md,
# "the truncation problem"). Wording provisional pending barge-in UAT.
BARGE_IN_MARKER = "[User interrupted AI response] "


class BargeInMonitor:
    """Decides when sustained user speech during playback should barge in.

    Pure state machine so the decision is unit-testable: feed it the
    VAD's in_speech flag and whether audio is playing, once per mic
    chunk; it returns True exactly once per sustained-speech episode
    that crosses the threshold while a response is playing. The
    threshold is what keeps a cough or chair creak from killing a
    response (see docs/DESIGN-echo-and-barge-in.md).

    Governs Axis 1 only (docs/DESIGN-barge-in.md's two-axis grid) --
    "what happens to the assistant's CURRENT turn". ``on_current_turn``
    is one of ``interrupt_presets.OnCurrentTurn``'s three values,
    resolved by the caller from the configured preset
    (``resolve_preset(config.interaction.interrupt_preset).on_current_turn``),
    not a raw string the caller invents. Axis 2 ("what happens to the
    user's NEW words" -- drop/queue/now) is a separate concern handled
    by the main loop + ``QueuedInterjection``, not this class -- the two
    axes fire at different pipeline stages (this one at the raw-audio
    level pre-STT, the other post-STT once there's a transcript to act
    on).
    """

    def __init__(self, on_current_turn: str, min_speech_ms: int) -> None:
        self.on_current_turn = on_current_turn
        self._min_speech_ms = min_speech_ms
        self._run_ms = 0.0
        self._fired = False
        self._overlapped_playback = False

    def observe(self, in_speech: bool, playing: bool, chunk_ms: float) -> bool:
        if self.on_current_turn == "let-finish":
            return False
        if not in_speech:
            # Speech episode ended: reset for the next one.
            self._run_ms = 0.0
            self._fired = False
            self._overlapped_playback = False
            return False
        if playing:
            self._overlapped_playback = True
        elif not self._overlapped_playback:
            # Speech with nothing playing, and this episode never touched
            # playback: just talking, nothing to interrupt.
            self._run_ms = 0.0
            return False
        # Once this episode has overlapped playback at all, keep
        # accumulating sustained-speech time even after playback ends
        # naturally -- live-confirmed 2026-07-29: a real interruption
        # starting near the tail of a response (e.g. ~1s of playback
        # left) previously lost all its accumulated run the instant
        # `playing` flipped False, so the threshold was never reached and
        # the utterance was silently dropped by the overlap gate as
        # presumed echo -- no barge-in tag, no reply, nothing spoken. An
        # episode that starts mid-playback and keeps going is still a
        # real interruption of that turn even if the response happens to
        # finish a moment later.
        self._run_ms += chunk_ms
        if self._run_ms >= self._min_speech_ms and not self._fired:
            self._fired = True
            return True
        return False


class EchoTailGuard:
    """Keeps listening suppressed for the reverb/echo tail AFTER a response ends.

    Failure mode B of self-voice barge-in (docs/DESIGN-echo-and-barge-in.md):
    with a mic+speakers setup, the assistant's own speech reverberates for
    tens-to-hundreds of ms after playback stops. The fixed ``ECHO_GRACE_S``
    can't cover this robustly -- too short and the tail slips a false
    barge-in through right after the response; too long and it eats genuine
    quick replies ("yes", "go on").

    The AEC telemetry already answers the one question that matters here,
    per response: was echo actually reaching the mic, and did AEC remove
    it? We drive the tail from that:

    - No measurable echo at the mic (headset, silent endpoint) -> ``NO
      ECHO DETECTED`` -> NO extra tail. The baseline ``ECHO_GRACE_S`` in
      ``utterance_overlapped_playback`` still applies, but we don't
      over-suppress real replies.
    - Echo reached the mic but AEC cancelled it to the floor (``FLOOR-
      LIMITED``) -> residual ~0 -> again NO extra tail: there's nothing
      leaking to guard against.
    - Echo reached the mic AND AEC under-cancelled (residual remains) ->
      open a bounded tail, scaled to the measured render->capture delay
      (longer acoustic paths need longer tails), capped so a stuck tail
      can't permanently mute the mic.

    This is stage-2 of echo handling -- signal-level knowledge (we know
    what we said AND how well AEC removed it) fed into the listening gate
    -- complementing the text-level ``SpokenEchoFilter`` (stage 1).

    During playback itself the guard stays open (``is_closed()`` is False):
    the overlap gate's ``player.is_playing()`` check already drops
    in-flight speech, so the tail guard only governs the window AFTER
    playback ends. Pure state machine, same family as BargeInMonitor/
    ListeningGate, so the window logic is unit-testable without a real mic
    loop or audio device.
    """

    # Residual (ceiling - attenuation) above this many dB means AEC left
    # real echo behind -> a tail is warranted. At or below it, the echo
    # was cancelled to the room floor and the tail is unnecessary.
    UNDER_CANCEL_MARGIN_DB = 2.0
    # Tail length = max(baseline, delay_s * this factor), capped at _CAP_S.
    DELAY_FACTOR = 2.0
    CAP_S = 1.5

    def __init__(self, baseline_grace_s: float = ECHO_GRACE_S) -> None:
        self._baseline = baseline_grace_s
        self._tail_len = 0.0
        self._tail_ends_at = 0.0  # time.monotonic() scale; 0 = no tail open
        self._closed = False

    def set_echo_profile(
        self,
        attenuation_db: float | None,
        ceiling_db: float | None,
        delay_s: float,
        now: float,
    ) -> None:
        """Feed the just-ended response's AEC verdict. Call once per response end.

        Opens a tail (anchored at ``now``) only when echo actually leaked
        past AEC; otherwise leaves ``_tail_len`` at 0 so the next
        ``observe`` opens nothing extra.
        """
        if (
            attenuation_db is None
            or ceiling_db is None
            or ceiling_db < AEC_MEASURABLE_ECHO_DB
        ):
            self._tail_len = 0.0
            return
        residual = ceiling_db - attenuation_db
        if residual <= self.UNDER_CANCEL_MARGIN_DB:
            self._tail_len = 0.0
            return
        self._tail_len = min(self.CAP_S, max(self._baseline, delay_s * self.DELAY_FACTOR))
        self._tail_ends_at = now + self._tail_len

    def observe(self, playing: bool, now: float) -> bool:
        """Update and return whether the gate is closed (suppress listening).

        While playing, re-anchor the tail clock to the true playback end
        (covers streaming stalls where synthesis pauses) and stay open --
        during-playback suppression is the overlap gate's job. Once audio
        stops, the gate is closed until the tail window expires, then opens.
        """
        if playing:
            self._tail_ends_at = max(self._tail_ends_at, now + self._tail_len)
            self._closed = False
            return False
        closed = bool(self._tail_ends_at) and now < self._tail_ends_at
        self._closed = closed
        if not closed:
            self._tail_ends_at = 0.0
        return closed

    def is_closed(self) -> bool:
        return self._closed


class QueuedInterjection:
    """Axis 2's "queue" behavior (docs/DESIGN-barge-in.md's two-axis grid,
    the ``patient`` preset: let-finish + queue) -- "it finishes, then does
    your thing".

    Pure state machine, like BargeInMonitor, so the hold/flush logic is
    unit-testable without a real mic loop. A single pending slot, not a
    list: a second queued utterance while one is already pending REPLACES
    it (most-recent-wins) rather than stacking multiple deliveries for one
    flush, since ``Orchestrator.handle_transcript`` takes one transcript
    and delivering several back-to-back the instant the backend goes idle
    would make only the first a fresh turn and turn the rest into
    interjects on THAT new turn -- not the "queued and delivered once
    idle" behavior this exists to provide.
    """

    def __init__(self) -> None:
        self._pending: str | None = None

    def offer(self, text: str) -> None:
        if self._pending is not None:
            log.info(
                "queued interjection replaced by a newer one (most-recent-wins): "
                "%r -> %r",
                self._pending, text,
            )
        self._pending = text

    def flush_if_idle(self, busy: bool, playing: bool) -> str | None:
        """Call once per loop tick; returns (and clears) the pending
        utterance once the backend is fully idle (not busy AND nothing
        playing -- "finished", not just "no longer generating text" with a
        TTS tail still running), else None."""
        if self._pending is not None and not busy and not playing:
            text, self._pending = self._pending, None
            return text
        return None


class RecognitionErrorLadder:
    """Tracks consecutive no-input/no-match recognition failures and
    reports an escalation tier, per Google's Conversation Design error-
    escalation guidance (docs/CONVERSATION-DESIGN-REFERENCES.md, section 6,
    read from the real live docs pages 2026-07-14): "Users should
    experience no more than 3 No Input or No Match errors in a row, after
    which your Action should play the appropriate max error prompt and
    exit."

    "No input" = an utterance whose transcript is empty/whitespace-only --
    STT heard nothing recognizable (live-confirmed in UAT 2026-07-09: a
    VAD trigger on ambient/background audio yielded transcript=''). "No
    match" = a non-empty transcript dropped by the
    ``stt.min_language_probability`` gate -- STT heard something but
    wasn't confident what. Any utterance that clears both checks resets
    the streak to zero, regardless of what a LATER gate (overlap/echo/
    backchannel/queue) does with it -- those all imply STT already
    succeeded with confidence, a different concern from this ladder.

    Pure counter, no side effects, same family as BargeInMonitor/
    ListeningGate -- unit-testable independent of the mic loop. Currently
    surfaced as a log marker only (``[ERROR-LADDER: tier N]``); this is
    deliberately NOT wired to speak a reprompt or change any gate's
    behavior -- what to say at each tier (or whether to say anything at
    all) is a real product decision, same caution as
    ``UtteranceSegmenter.was_forced``'s log-only wiring (PR #69).
    """

    def __init__(self, max_tier: int = 3) -> None:
        if max_tier < 1:
            raise ValueError(f"max_tier must be >= 1, got {max_tier}")
        self.max_tier = max_tier
        self._consecutive = 0

    @property
    def tier(self) -> int:
        """0 = no active streak. 1..max_tier = the current streak's
        escalation tier, capped at max_tier (matching Google's "play the
        max error prompt" plateau rather than growing unbounded)."""
        return min(self._consecutive, self.max_tier)

    def observe_failure(self) -> int:
        """Call on a no-input or no-match event. Returns the new tier."""
        self._consecutive += 1
        return self.tier

    def reset(self) -> None:
        """Call on any utterance that cleared both the no-input and
        no-match checks."""
        self._consecutive = 0


class ListeningGate:
    """Tracks the paused (resume-word-only) listening state (docs/DESIGN-barge-in.md,
    "Pause/resume listening").

    Pure state machine, like BargeInMonitor, so it's unit-testable independent
    of the mic loop. Call observe() once per transcript -- the caller checks
    the safeword first, unconditionally, outside this class, because pause
    state and hard-stop are orthogonal axes (a paused session must still be
    hard-stoppable; the safeword's own check already runs regardless of
    anything this class does). observe() has no side effects beyond its own
    is_paused flag, so it's safe to call even on a transcript that ALSO
    matched the safeword -- the caller applies observe()'s state change but
    not its usual side effects (the "pause" action's own stop sequence, any
    `continue`) when a hard stop is also in play, since the hard-stop path
    already stops everything and must not be skipped (docs/field-notes/
    2026-08-12-safeword-and-pause-phrase-are-mutually-exclusive-within-one-
    utterance.md).
    """

    def __init__(self, pause_detector: PauseListeningDetector, wake_detector: ResumeWordDetector) -> None:
        self._pause_detector = pause_detector
        self._wake_detector = wake_detector
        self.is_paused = False

    def observe(self, transcript: str) -> Literal["resume", "drop", "pause", "pass"]:
        if self.is_paused:
            if self._wake_detector.check(transcript):
                self.is_paused = False
                return "resume"
            return "drop"
        if self._pause_detector.check(transcript) is not None:
            self.is_paused = True
            return "pause"
        return "pass"


class ContinuePromptGate:
    """Tracks whether ConvoBox is waiting for a continue/decline reply
    after a tiered response (docs/DESIGN-0.3.0-interaction-and-safety.md,
    Phase 2's "silence-timeout-implies-no").

    Pure state machine, like BargeInMonitor/ListeningGate, so the wait/
    timeout logic is unit-testable independent of the mic loop and real
    clocks. Two separate call sites, matching the two ways the wait can
    end: `observe_transcript()` per heard utterance while waiting (an
    explicit reply -- continue, decline, or the user just said something
    else instead of answering), and `observe_timeout()` on the same 1s
    poll tick BargeInMonitor/QueuedInterjection/the TUI status already
    share (silence -- no utterance arrived at all).
    """

    def __init__(self, detector: ContinueDetector, timeout_s: float) -> None:
        self._detector = detector
        self.timeout_s = timeout_s
        self._waiting_since: float | None = None

    @property
    def is_waiting(self) -> bool:
        return self._waiting_since is not None

    def start_waiting(self, now: float) -> None:
        self._waiting_since = now

    def observe_timeout(self, now: float) -> bool:
        """Call once per watchdog tick. Returns True exactly once, the
        tick the wait silently expires (implied decline) -- the caller
        doesn't need to do anything further; there's nothing to speak and
        nothing to forward, unlike observe_transcript()'s "pass" outcome.
        """
        if self._waiting_since is None:
            return False
        if now - self._waiting_since >= self.timeout_s:
            self._waiting_since = None
            return True
        return False

    def observe_transcript(self, transcript: str) -> Literal["continue", "decline", "pass"]:
        """Call for every utterance while is_waiting (caller checks
        is_waiting first; calling this while not waiting is a caller bug,
        not handled specially here). ANY utterance ends the wait, matched
        or not -- unlike ListeningGate's paused state, which drops
        everything until the resume word, a non-continue/decline reply here
        means the user moved on to a new topic, not that they're still
        mid-answer, so "pass" tells the caller to forward it normally
        rather than dropping it.
        """
        outcome = self._detector.check(transcript)
        self._waiting_since = None
        if outcome == "continue":
            return "continue"
        if outcome == "decline":
            return "decline"
        return "pass"


class ApprovalPromptGate:
    """Tracks whether ConvoBox is waiting for an approve/deny/explain/discuss
    reply to a pending destructive-action approval request
    (docs/DESIGN-0.3.0-interaction-and-safety.md, Phase 3).

    Pure state machine, same family as BargeInMonitor/ListeningGate/
    ContinuePromptGate -- unit-testable independent of the mic loop, real
    clocks, and (critically for this one) a real backend connection. NOT
    wired to codex.py's approval dispatch yet; this is the gate half of
    Phase 3 built ahead of that wiring, matching this session's established
    "primitive first" pacing (see ContinuePromptGate's own history).

    Deliberately shaped differently from ContinuePromptGate in three ways,
    because approvals are the high-stakes tier and continue/decline is not:

    1. `observe_timeout()` returns `"deny"` (an explicit outcome the caller
       MUST act on -- forward a decline to the pending backend request) on
       the tick it fires, not a silent `True`/nothing-to-do like
       ContinuePromptGate's. "Silence on an approval prompt must never be
       treated as consent, only as still waiting or an explicit
       timeout-implies-decline" -- the design doc's central safety
       invariant for this phase.
    2. `observe_transcript()` does NOT end the wait for "explain"/"discuss"
       -- an approval prompt must stay open and answerable across a
       clarifying exchange (confirmed live against a real codex app-server,
       see the design doc's Phase 3 section: a 20s delay plus an
       interleaved unrelated request didn't invalidate a pending approval).
       Both also reset the waiting clock (`now` is re-recorded), so an
       ongoing back-and-forth can't be cut off mid-conversation by the
       timeout that exists to catch genuine silence, not genuine
       engagement. "explain" additionally carries `pending_explanation`
       back out to the caller to speak (JP, 2026-07-23) -- the same full
       detail already shown in the TUI/log, read aloud because the
       operator explicitly asked this time; "discuss" gets no spoken reply
       (neither adapter has a live channel to actually converse on).
    3. There is no "pass" outcome. `ApprovalDetector.check()` never falls
       through to normal command routing the way `ContinueDetector` does --
       every non-empty utterance while a decision is pending is
       approve/deny/explain/discuss, by construction.
    """

    def __init__(self, detector: ApprovalDetector, timeout_s: float) -> None:
        self._detector = detector
        self.timeout_s = timeout_s
        self._waiting_since: float | None = None
        self._pending_explanation: str | None = None

    @property
    def is_waiting(self) -> bool:
        return self._waiting_since is not None

    @property
    def pending_explanation(self) -> str | None:
        """The full detail for the currently-pending request (set via
        start_waiting), spoken back on an "explain" outcome. None if no
        detail was available for this request (e.g. neither event.content
        nor event.tool_input was populated)."""
        return self._pending_explanation

    def start_waiting(self, now: float, explanation: str | None = None) -> None:
        self._waiting_since = now
        self._pending_explanation = explanation

    def cancel_wait(self) -> None:
        """Clear the wait without going through observe_transcript/
        observe_timeout -- for a decision delivered through a channel other
        than the mic (the web UI's approve/deny buttons, see
        WebApprovalBridge). Without this, the gate would still be
        `is_waiting` after the web UI resolves a request, and the mic
        loop's own observe_timeout() would eventually fire "deny" against a
        request that no longer exists -- resolve_pending_approval's
        fail-closed handling makes that harmless (it just re-logs an
        error), but it's still stale state worth clearing explicitly
        rather than relying on that safety net."""
        self._waiting_since = None

    def observe_timeout(self, now: float) -> Literal["deny"] | None:
        """Call once per watchdog tick. Returns "deny" exactly once, the
        tick the wait silently expires -- the caller must forward an
        explicit decline to the pending approval request, this is not a
        no-op like ContinuePromptGate's timeout.
        """
        if self._waiting_since is None:
            return None
        if now - self._waiting_since >= self.timeout_s:
            self._waiting_since = None
            return "deny"
        return None

    def observe_transcript(
        self, transcript: str, now: float, heard_cleanly: bool = True
    ) -> Literal["approve", "deny", "explain", "discuss", "ignored"] | None:
        """Call for every utterance while is_waiting (caller checks
        is_waiting first). "approve"/"deny" end the wait. "explain"/"discuss"
        both keep waiting and reset the clock (see class docstring, point
        2) -- "explain" additionally tells the caller to speak
        pending_explanation back, "discuss" is silent (neither adapter has
        a live channel to actually converse on, see the caller's own
        handling for why). An utterance that normalizes to nothing (pure
        noise/silence artifact) returns None and changes nothing -- still
        waiting, clock unchanged.
        """
        outcome = self._detector.check(transcript)
        if outcome == "approve":
            if not heard_cleanly:
                # The approval phrase arrived while ConvoBox's own audio was
                # playing or still echoing (or matches what it just said), so
                # it may be the speakers, not the operator. Approval is the
                # one outcome that must never rest on audio like that: the
                # request stays pending, and the wait clock is NOT reset (an
                # echo must not be able to extend the window either). Deny,
                # explain and discuss need no such check -- refusing is
                # always the safe direction.
                return "ignored"
            self._waiting_since = None
            return "approve"
        if outcome == "deny":
            self._waiting_since = None
            return "deny"
        if outcome == "explain":
            self._waiting_since = now
            return "explain"
        if outcome == "discuss":
            self._waiting_since = now
            return "discuss"
        return None


# Heartbeat color thresholds, live-validated (JP, 2026-07-14/15 headset
# UAT): a real UX gap surfaced there -- the "backend still working" line
# is the only feedback during a silent-busy stretch, but when the user is
# interacting through a backend's own chat UI (not watching this
# terminal), that feedback is effectively invisible, so a long stall
# reads as "is it broken?" rather than "still thinking." Color makes the
# SAME log line readable at a glance without tailing it: green = just
# started, yellow = grinding a while, red = long stall worth a look.
#
# _heartbeat_color itself lives in convobox.tui.render (imported below,
# not redefined here): that module's own copy used to be an intentional
# duplicate ("this package's layering stays clean" -- src/convobox must
# not depend on scripts/) before this import existed, tracked with a
# "keep both in sync if the thresholds ever change" comment. That
# constraint only ever ruled out src/convobox depending on scripts/, not
# the reverse -- scripts/ already imports plenty from src/convobox (see
# the ConversationTuiState/TuiStatus/render_conversation_frame import
# above) -- so importing the one real definition from there instead
# removes a real "two copies to keep in sync" liability rather than
# accepting it.


class WorkingIndicator:
    """Decides when to remind the user the backend is still working.

    When the backend is busy but nothing is playing -- it's thinking, or
    grinding on a long tool call (a file write, a build) -- the user gets
    zero feedback and can't tell "working" from "broken". Observed live:
    a philosophy.md append left the loop silently busy for minutes while
    the user repeatedly asked "did I break something?". This emits a
    heartbeat after an initial quiet grace, then at a steady interval,
    and resets the moment audio plays or the backend goes idle.

    Pure state machine (like BargeInMonitor) so the timing is unit
    testable without real clocks.
    """

    def __init__(self, first_notice_s: float = 6.0, repeat_s: float = 12.0) -> None:
        self._first_notice_s = first_notice_s
        self._repeat_s = repeat_s
        self._silent_busy_s = 0.0
        self._next_notice_at = first_notice_s
        # Set by _on_backend_event from a TOOL_CALL's event.tool, cleared on
        # TOOL_RESULT/TEXT and whenever observe() sees the backend go idle
        # or start playing -- unlike silent_busy_s this isn't driven purely
        # by observe()'s own timer, it's written from outside (the event
        # stream knows what's running, the poll loop doesn't). None means
        # "silently busy with no known tool call in flight" (extended
        # thinking, or a backend that doesn't report tool names), rendered
        # as a generic tag rather than a specific one -- see KNOWN-ISSUES.md's
        # "Backend can go silently busy for minutes" entry (2026-07-31),
        # which this exists to make diagnosable without needing --verbose.
        self.current_activity: str | None = None

    @property
    def silent_busy_s(self) -> float:
        """The continuous elapsed silent-busy time, updated every observe()
        call -- unlike observe()'s own return value, which is None except
        on the sparse notification ticks. For a continuously-redrawn
        consumer (the TUI's heartbeat indicator) that needs a live number
        every frame, not just at first_notice_s/repeat_s intervals."""
        return self._silent_busy_s

    def observe(self, busy: bool, playing: bool, dt_s: float) -> float | None:
        """Advance by dt_s; return elapsed silent-busy seconds when a
        heartbeat is due, else None.

        "Silent busy" = backend busy AND nothing playing. Playing audio is
        its own feedback, so it resets the timer -- the heartbeat only
        covers the feedback gap.
        """
        if not busy or playing:
            self._silent_busy_s = 0.0
            self._next_notice_at = self._first_notice_s
            self.current_activity = None
            return None
        self._silent_busy_s += dt_s
        if self._silent_busy_s >= self._next_notice_at:
            self._next_notice_at += self._repeat_s
            return self._silent_busy_s
        return None


class SpokenEchoFilter:
    """Text-level echo suppression: does a transcript match our own speech?

    ConvoBox knows exactly what its TTS just said -- an advantage no
    generic echo canceller has. If most of a transcript's words appear in
    a recently spoken response, the mic almost certainly heard US, not
    the user, no matter when the utterance landed (this backstops the
    playback-overlap window against long reverb, delayed audio devices,
    and estimate slop). Token overlap rather than exact match because STT
    garbles echo: it hears a lossy far-field copy of the response.

    Deliberately NOT applied to transcripts under MIN_TOKENS words: a
    short genuine reply like "yes" or "run it" has a decent chance of
    appearing verbatim inside a long response, and swallowing a real
    user confirmation is worse than passing a scrap of echo through.
    (Short echo scraps are mostly caught by the overlap window anyway.)
    This is stage 1 of echo handling -- signal-level cancellation (true
    barge-in) is future work.
    """

    MIN_TOKENS = 3
    OVERLAP_THRESHOLD = 0.7
    MAX_AGE_S = 30.0

    def __init__(self) -> None:
        self._spoken: deque[tuple[float, set[str]]] = deque(maxlen=8)

    def note_spoken(self, text: str, now: float | None = None) -> None:
        tokens = _norm_tokens(text)
        if tokens:
            self._spoken.append((time.monotonic() if now is None else now, tokens))

    def matches_recent(
        self, transcript: str, within_s: float, now: float | None = None
    ) -> bool:
        """Do this transcript's words match what ConvoBox said in the last
        ``within_s`` seconds? Unlike is_echo(), a short transcript counts (no
        MIN_TOKENS floor) and the window is narrow: used to refuse an
        *approve*, where wrongly refusing costs a repeat after a few seconds
        but wrongly accepting grants a tool call."""
        tokens = _norm_tokens(transcript)
        if not tokens:
            return False
        now = time.monotonic() if now is None else now
        for spoken_at, spoken_tokens in self._spoken:
            if now - spoken_at > within_s:
                continue
            if len(tokens & spoken_tokens) / len(tokens) >= self.OVERLAP_THRESHOLD:
                return True
        return False

    def is_echo(self, transcript: str, now: float | None = None) -> bool:
        tokens = _norm_tokens(transcript)
        if len(tokens) < self.MIN_TOKENS:
            return False
        now = time.monotonic() if now is None else now
        for spoken_at, spoken_tokens in self._spoken:
            if now - spoken_at > self.MAX_AGE_S:
                continue
            overlap = len(tokens & spoken_tokens) / len(tokens)
            if overlap >= self.OVERLAP_THRESHOLD:
                return True
        return False


class SpokenTextRecorder(TTSEngine):
    """Transparent TTSEngine wrapper that tells the echo filter what was said.

    Wraps the engine handed to the Orchestrator, so the text recorded is
    exactly the text spoken (post strip_code_for_speech), with no second
    integration point in the orchestrator itself.
    """

    def __init__(self, inner: TTSEngine, echo_filter: SpokenEchoFilter) -> None:
        self._inner = inner
        self._filter = echo_filter

    @property
    def sample_rate(self) -> int:
        return self._inner.sample_rate

    def synthesize_stream(self, text: str) -> AsyncIterator[np.ndarray]:
        self._filter.note_spoken(text)
        return self._inner.synthesize_stream(text)

    async def synthesize(self, text: str) -> np.ndarray:
        self._filter.note_spoken(text)
        return await self._inner.synthesize(text)

    def stop(self) -> None:
        self._inner.stop()

    def is_speaking(self) -> bool:
        return self._inner.is_speaking()


class EchoAwarePlayer(AudioPlayer):
    """AudioPlayer that remembers when its playback ends.

    The loop needs "did this utterance's audio overlap a response?", and
    AudioPlayer's own thread offers no end-of-playback hook. The end time
    is estimated up front from the sample count (playback is realtime) and
    clamped to now by stop(), which is exact for the case that matters
    (a hard stop cutting playback short).
    """

    def __init__(self, device: str | int | None = None) -> None:
        super().__init__(device)
        self.playback_ended_at = 0.0  # time.monotonic() scale; 0 = never played
        # True once the CURRENT response's audio has actually reached the
        # output device -- distinct from is_playing() (thread liveness),
        # which goes True the instant the playback thread starts, before
        # the device is even opened. docs/UAT-checklist.md [G8]:
        # BargeInMonitor firing off is_playing() alone could fire against
        # a response that produced no audible output yet, reading in the
        # log exactly like a real interruption even though nothing was
        # ever audible. Reset synchronously in play()/play_stream() below
        # (the CALLING thread), not inside AudioPlayer's own _run()/
        # _run_stream() (the playback thread), so a caller checking it
        # immediately after starting new playback never sees a stale True
        # from the previous response. Set via on_first_block_played,
        # which this class owns exclusively -- see _mark_audible.
        self.audible = False
        # A status cue (play_cue) shares the output device but is not a
        # response: it must never read as audible response audio.
        # _cue_next is the hand-off from play_cue() to play(); _cue_playing
        # is what _mark_audible consults on the playback thread.
        self._cue_next = False
        self._cue_playing = False
        self.on_first_block_played = self._mark_audible
        # Confirmed live, 2026-07-28/29: without this, `audible` stayed
        # True for the entire gap between one response finishing and the
        # next one starting (it only ever got reset at the START of the
        # next play() call) -- every utterance spoken into that gap read
        # as "the user is talking during playback" to BargeInMonitor and
        # got tagged with BARGE_IN_MARKER even though playback had long
        # since finished naturally. See AudioPlayer.on_playback_complete's
        # own docstring for the mechanism.
        self.on_playback_complete = self._mark_not_audible

    def _mark_audible(self) -> None:
        if self._cue_playing:
            return
        self.audible = True
        # Lets post-hoc tools (scripts/analyze_incident.py) locate a
        # response in a capture's timeline directly from the log instead
        # of a blind correlation search.
        log.info("playback: first audio block reached output device")

    def _mark_not_audible(self) -> None:
        self.audible = False

    def play(self, samples, sample_rate) -> None:  # type: ignore[no-untyped-def]
        # Estimate set AFTER super().play(): AudioPlayer.play() begins by
        # calling self.stop() to replace any current playback, and that
        # lands in our stop() override, which would clamp a
        # freshly-written estimate straight back down to "now".
        self.audible = False
        self._cue_playing = self._cue_next
        self._cue_next = False
        super().play(samples, sample_rate)
        if not self._cue_playing:
            self.playback_ended_at = time.monotonic() + len(samples) / sample_rate

    def play_cue(self, samples, sample_rate) -> None:  # type: ignore[no-untyped-def]
        """Play a brief status cue (e.g. the working-audio motif).

        Same device and lifecycle as play() -- stop(), hard-stop and the
        next response all replace it -- but it is NOT response audio: it
        never sets ``audible`` (BargeInMonitor would otherwise stop it, or
        with the abort preset hard-stop the backend, when the user speaks
        over it) and never advances ``playback_ended_at`` (the overlap and
        approval echo gates would otherwise drop words spoken just after
        it). Routes through self.play() so subclass/mixin output hooks
        still apply."""
        self._cue_next = True
        try:
            self.play(samples, sample_rate)
        finally:
            self._cue_next = False

    async def play_stream(self, chunks, sample_rate) -> None:  # type: ignore[no-untyped-def]
        # Streaming playback's end is a moving target: each arriving chunk
        # extends the estimate. max(estimate, now) restarts the clock after
        # a synthesis stall (playback caught up and went silent, so the
        # next chunk plays from "now", not from the stale estimate).
        self.audible = False
        self._cue_playing = False

        async def tracked():  # type: ignore[no-untyped-def]
            async for chunk in chunks:
                base = max(self.playback_ended_at, time.monotonic())
                self.playback_ended_at = base + len(chunk) / sample_rate
                yield chunk

        await super().play_stream(tracked(), sample_rate)

    def stop(self) -> None:
        super().stop()
        # If stopped mid-playback the estimate is in the future; the real
        # end is now. Never pushes the timestamp later.
        self.playback_ended_at = min(self.playback_ended_at, time.monotonic())


class MutePlayer(EchoAwarePlayer):
    """Synthesizes but never opens an output stream (--mute).

    Produces no sound, therefore no echo: playback_ended_at stays 0 and
    nothing gets dropped for overlap in --mute runs.
    """

    def play(self, samples, sample_rate) -> None:  # type: ignore[no-untyped-def]
        self._cue_next = False
        log.info("muted playback: %d samples @ %d Hz", len(samples), sample_rate)

    async def play_stream(self, chunks, sample_rate) -> None:  # type: ignore[no-untyped-def]
        first_at: float | None = None
        total = 0
        started = time.monotonic()
        async for chunk in chunks:
            if first_at is None:
                first_at = time.monotonic() - started
                log.info("muted stream: first audio chunk after %.2fs", first_at)
            total += len(chunk)
        log.info("muted stream: %d samples total @ %d Hz", total, sample_rate)

    def stop(self) -> None:
        pass

    def is_playing(self) -> bool:
        return False


def utterance_overlapped_playback(
    now: float,
    duration_s: float,
    stt_latency_ms: float,
    min_silence_ms: int,
    playback_ended_at: float,
    grace_s: float = ECHO_GRACE_S,
) -> bool:
    """Did an utterance's audio overlap the response that was playing?

    Works backwards from transcript-arrival time to when the utterance's
    audio actually began: now, minus the time STT spent transcribing,
    minus the trailing silence the VAD waited for before emitting, minus
    the utterance's own duration. If that start predates the end of
    playback (plus grace for reverb/slop), the mic was hearing the
    response for at least part of it.
    """
    capture_started_at = now - stt_latency_ms / 1000 - min_silence_ms / 1000 - duration_s
    return capture_started_at < playback_ended_at + grace_s


# How far back ConvoBox's own speech can be the source of an approval-phrase
# match. Wider than the reverb tail because speech-to-text can lag behind the
# audio (the overlap estimate is made at transcript arrival), narrower than
# SpokenEchoFilter.MAX_AGE_S (30s) so ordinary earlier speech cannot block a
# genuine approval for the whole approval window.
APPROVAL_ECHO_WINDOW_S = 8.0


def approval_heard_cleanly(
    transcript: str,
    *,
    player_is_playing: bool,
    overlapped_playback: bool,
    echo_filter: SpokenEchoFilter,
    now: float | None = None,
) -> bool:
    """May this transcript be trusted as the OPERATOR's voice, for approval?

    False when audio was playing, the utterance overlapped playback (plus the
    grace window), or its words match what ConvoBox said in the last
    APPROVAL_ECHO_WINDOW_S seconds (at any length: a one-word phrase is
    checked too). Used only to refuse an *approve*; the approval gate sits
    before the general overlap and echo gates so a prompt answer is not
    mistaken for echo, which is right for deny/explain but not for approve:
    the machine's own speaker must not be able to grant a tool call.
    """
    return not (
        player_is_playing
        or overlapped_playback
        or echo_filter.matches_recent(transcript, APPROVAL_ECHO_WINDOW_S, now)
    )


def approval_utterance_heard_cleanly(
    text: str,
    *,
    result: object,
    player: object,
    echo_filter: SpokenEchoFilter,
    min_silence_ms: int,
    grace_s: float,
    hotwords: str | None = None,
    now: float | None = None,
) -> bool:
    """The mic loop's single entry point for the audio-trust check on a
    spoken approval: derives playback overlap from the transcription result
    and the player, then applies approval_heard_cleanly -- and refuses a
    transcript that cannot be a person speaking (words faster than speech, or
    a recitation of the STT hotwords; see convobox.confirmword.plausibility).
    Approve only: the safeword path never goes through here."""
    now = time.monotonic() if now is None else now
    if implausible_approval_reason(
        text,
        result.duration_s,  # type: ignore[attr-defined]
        hotwords,
    ):
        return False
    return approval_heard_cleanly(
        text,
        player_is_playing=player.is_playing(),  # type: ignore[attr-defined]
        overlapped_playback=utterance_overlapped_playback(
            now=now,
            duration_s=result.duration_s,  # type: ignore[attr-defined]
            stt_latency_ms=result.latency_ms,  # type: ignore[attr-defined]
            min_silence_ms=min_silence_ms,
            playback_ended_at=player.playback_ended_at,  # type: ignore[attr-defined]
            grace_s=grace_s,
        ),
        echo_filter=echo_filter,
        now=now,
    )


def _resolve_device(cli_device: str | None, config_device: str | None) -> str | int | None:
    device = cli_device if cli_device is not None else config_device
    if device is None:
        return None
    resolved: str | int = int(device) if device.isdigit() else device
    return _validate_audio_device(resolved, "input")


def _validate_audio_device(
    device: str | int | None, kind: Literal["input", "output"]
) -> str | int | None:
    """Confirms `device` (already digit-converted to int if numeric)
    actually matches a currently-connected device before it ever reaches
    sounddevice.

    JP, live, 2026-09-02: a Bluetooth headset configured in convobox.yaml
    then disconnected made BOTH --tui and --web crash on startup with an
    unhandled exception -- confirmed directly (not inferred):
    `sd.InputStream(device="a name matching nothing")` raises
    `ValueError` immediately on construction, and nothing on this path
    (MicrophoneStream.start(), EchoAwarePlayer's own device= kwarg
    passed straight from config) was catching it. Falls back to None
    (system default) with a clear warning instead -- reconnect the
    device and restart to use it again, same as unplugging any other
    USB mic/speaker would require.

    Reuses audio_devices.resolve_spec() (already used by settings_tui.py
    for exactly this kind of check, already proven to fail safely rather
    than raise) instead of re-deriving the same digit-vs-name matching
    logic a second time.
    """
    if device is None:
        return None
    try:
        import audio_devices as ad
        import sounddevice as sd
    except Exception:  # noqa: BLE001 -- can't validate; behave as before this existed
        return device
    try:
        devices = ad.collect_devices(sd, kind)
        _, err = ad.resolve_spec(str(device), devices)
    except Exception:  # noqa: BLE001 -- same: don't let validation itself become a new crash
        return device
    if err is not None:
        log.warning(
            "configured audio.%s_device %r not found among currently connected "
            "devices (%s) -- falling back to the system default for this run. "
            "Reconnect it (e.g. a Bluetooth headset that's since disconnected) "
            "and restart to use it again.",
            kind, device, err,
        )
        return None
    return device


async def _working_watchdog(  # type: ignore[no-untyped-def]
    adapter, player, indicator: WorkingIndicator, orchestrator, interject_queue: QueuedInterjection,
    segmenter=None, listening_gate=None, tui_state: ConversationTuiState | None = None,
    continue_gate: ContinuePromptGate | None = None,
    approval_gate: ApprovalPromptGate | None = None,
    web_forwarder: WebEventForwarder | None = None,
    vad_max_utterance_s: float | None = None,
    working_audio_cue: str = "none",
) -> None:
    """Heartbeat: remind the user a silently-busy backend is still alive.
    Also flushes any Axis-2 ``queue``-preset interjection once the backend
    is fully idle (docs/DESIGN-barge-in.md's "patient" preset), derives
    the TUI's status label when a TUI is active, starts/expires the
    response-tiering continue-prompt wait, and surfaces VAD forced-cap
    discards (below) -- all sharing one 1s poll rather than each growing
    its own timer: unrelated jobs piggybacking on the SAME tick as the
    original heartbeat, not one job growing new responsibilities. The
    status label and continue-wait start are both poll-based rather than
    threaded through every call site in the main loop because of a real
    constraint, not laziness: transcriber.transcribe() runs inside
    asyncio.to_thread() (see the mic loop below), so THIS coroutine keeps
    ticking normally even during a slow/stuck decode -- but the mic loop
    coroutine itself is still blocked awaiting that decode (or its
    stt.transcribe_timeout_s timeout) regardless, so threading a live
    value through every call site there would still lag behind a stuck
    call the same way; polling from here, which is NOT blocked, stays the
    lower-risk mechanism either way. Live-hit 2026-08-06, before the
    to_thread offload existed: a stuck transcribe() call froze this
    watchdog too (it ran on the same event loop, no offload at the time),
    which is exactly what motivated adding the offload -- see
    docs/field-notes/2026-08-06-resume-word-hallucination-and-runaway-repetition.md.

    VAD forced-cap discards (live incident, 2026-08-05: docs/field-notes/
    2026-08-05-vad-segmenter-silent-unbounded-lockup.md): with
    ``vad.max_utterance_s`` set, ``UtteranceSegmenter`` no longer locks up
    permanently, but a run that hits the cap without ever accumulating
    ``min_speech_ms`` of confident speech (audio hovering in the VAD's
    exit-hysteresis band) is discarded with zero other observable effect
    -- no transcript, no log line, indistinguishable from genuine silence.
    Polling ``segmenter.discarded_forced_runs`` here and logging on
    increase is the same "poll a pure counter, log the delta" pattern
    already used for the heartbeat/status/continue-wait jobs above.

    Runs for the process lifetime; asyncio.run() cancels and awaits it on
    shutdown, so no explicit teardown is needed here.
    """
    # Color only for a REAL, unpiped terminal -- not just "not --tui".
    # `--tui` mode redirects logging to a FileHandler (_TUI_LOG_FILE),
    # which doesn't change the real sys.stderr fd, so isatty() alone
    # can't detect that case; checking tui_state too covers it. isatty()
    # also correctly disables color for JP's own UAT crib's own
    # `2>&1 | Tee-Object -Append uat-echo.log` pattern -- piping makes
    # stderr not a tty, so the same check that enables color on a real
    # terminal also keeps the diffable log file clean, with no separate
    # "am I being redirected" logic needed.
    use_color = tui_state is None and sys.stderr.isatty()
    if use_color:
        # Same VT-mode-enable idiom as the --tui branch below / voice_tui.py
        # / settings_tui.py -- os.system("") with a hardcoded empty-string
        # literal enables ANSI/VT100 escape processing in legacy Windows
        # console hosts; it never executes a program.
        os.system("")  # nosec B605 B607  # noqa: ASYNC221 -- no process spawned, empty-string literal only
    interval = 1.0
    was_playing = False
    last_broadcast: tuple[str | None, str | None] = (None, None)
    last_discarded_forced_runs = segmenter.discarded_forced_runs if segmenter is not None else 0
    while True:
        await asyncio.sleep(interval)
        if segmenter is not None:
            discarded_now = segmenter.discarded_forced_runs
            newly_discarded = discarded_now - last_discarded_forced_runs
            if newly_discarded > 0:
                log.warning(
                    "VAD discarded %d forced-cap run(s) (~%.0fs of audio each) with no "
                    "confident speech -- nothing was transcribed. If this repeats, "
                    "background noise may be sitting near vad.threshold; see "
                    "docs/field-notes/2026-08-05-vad-segmenter-silent-unbounded-lockup.md",
                    newly_discarded, vad_max_utterance_s or 0.0,
                )
                last_discarded_forced_runs = discarded_now
        busy, playing = adapter.is_busy(), player.is_playing()
        elapsed = indicator.observe(busy, playing, interval)
        if tui_state is not None:
            # Continuous, unlike observe()'s own sparse return value --
            # the TUI redraws every 0.1s (_tui_render_loop) and needs a
            # live number every frame, not just at first_notice_s/repeat_s.
            silently_busy = busy and not playing
            tui_state.heartbeat_elapsed_s = indicator.silent_busy_s if silently_busy else None
            tui_state.current_activity = indicator.current_activity if silently_busy else None
            # The approval banner (it shows the approval phrase) must not
            # outlive the request: the gate stops waiting on every
            # resolution path (voice, web buttons, stop/kill, timeout), so
            # it is the one place that catches them all.
            if tui_state.warning is not None and not (
                approval_gate is not None and approval_gate.is_waiting
            ):
                tui_state.warning = None
        if elapsed is not None:
            activity_tag = (
                f"[TOOL {indicator.current_activity}]" if indicator.current_activity else "[THINKING]"
            )
            color = _heartbeat_color(elapsed) if use_color else ""
            reset = _ANSI_RESET if color else ""
            log.info(
                "%sbackend still working (%.0fs, no audio yet) %s -- "
                "say the safeword to abort%s",
                color, elapsed, activity_tag, reset,
            )
            if working_audio_cue == "periodic":
                # This happens only during a silent-busy heartbeat.  The
                # shared player replaces it immediately when speech starts;
                # orchestrator hard-stop and barge-in already stop that same
                # player, so the cue adds no parallel audio lifecycle.
                player.play_cue(generate_working_tone(), ACK_TONE_SAMPLE_RATE_HZ)
        queued_text = interject_queue.flush_if_idle(busy, playing)
        if queued_text is not None:
            log.info("delivering queued interjection now that the turn is idle: %r", queued_text)
            if web_forwarder is not None:
                web_forwarder.forward_transcript(queued_text)
            try:
                await orchestrator.handle_transcript(queued_text)
            except Exception as exc:  # noqa: BLE001
                # Same defensive policy as the main loop's handle_transcript
                # call: one delivery failure must not kill the watchdog (and
                # with it, the heartbeat + all future queue flushes).
                log.error(
                    "couldn't deliver queued interjection to the backend (%s: %s)",
                    type(exc).__name__, exc,
                )
        if continue_gate is not None:
            now = time.monotonic()
            # The response JUST finished speaking (not "isn't playing" on
            # every idle tick -- that would restart the wait indefinitely).
            # Only worth a wait if there's actually something held back;
            # a response that said everything already has nothing to
            # prompt for.
            if was_playing and not playing and orchestrator.has_more_to_reveal():
                continue_gate.start_waiting(now)
                log.info(
                    "say 'continue'/'go on' within %.1fs for more, or just carry on -- "
                    "silence means done",
                    continue_gate.timeout_s,
                )
            if continue_gate.observe_timeout(now):
                log.debug("continue-prompt window expired with no reply -- assuming done")
        if approval_gate is not None and approval_gate.observe_timeout(time.monotonic()) == "deny":
            # Silence on a pending approval must never be treated as
            # consent (ApprovalPromptGate's own central invariant) -- the
            # timeout itself IS the explicit decline to forward. Routed
            # through Orchestrator's own passthrough rather than calling
            # adapter.resolve_pending_approval directly, so the main loop
            # never needs to reach into the adapter itself.
            if await orchestrator.resolve_pending_approval(False):
                log.warning(
                    "declined pending backend approval after %.1fs of silence",
                    approval_gate.timeout_s,
                )
                if web_forwarder is not None:
                    web_forwarder.forward_approval_resolved(False)
                if tui_state is not None:
                    tui_state.warning = None
            else:
                log.error(
                    "approval timeout fired but no pending backend request could be declined"
                )
        was_playing = playing
        # Computed unconditionally (not just when a TUI is active) so the
        # web UI's status indicator has the same live signal the TUI
        # always had -- broadcast below only on CHANGE, not every 1s tick,
        # to keep this a handful of small SSE frames per session rather
        # than a poll.
        waiting_hint: str | None = None
        if listening_gate is not None and listening_gate.is_paused:
            status: TuiStatus = "paused"
        elif approval_gate is not None and approval_gate.is_waiting:
            status = "waiting"
            waiting_hint = "approval needed — say your approval phrase or 'no'"
        elif continue_gate is not None and continue_gate.is_waiting:
            # A tiered response just finished speaking and we're holding
            # back more, waiting for the user to say "continue" (or just
            # carry on). This is NOT the same as idle LISTENING -- the
            # ball is in the user's court and the session is blocked on
            # their reply. Surface it as a distinct WAITING state so the
            # user can tell "are you still thinking?" from "are you
            # waiting on me?" (UAT finding during the AEC/barge-in test:
            # the old code fell through to LISTENING here).
            status = "waiting"
            waiting_hint = "say 'continue' for more"
        elif playing:
            status = "speaking"
        elif busy:
            status = "working"
        elif segmenter is not None and segmenter.in_speech:
            status = "capturing"
        else:
            status = "listening"
        if tui_state is not None:
            tui_state.status = status
            tui_state.waiting_hint = waiting_hint
        # Same current_activity the TUI's heartbeat log line already shows
        # (a tool name, or None for "thinking, no tool call yet") -- only
        # meaningful while status == "working", otherwise it's stale from
        # a previous busy stretch (WorkingIndicator.observe() only clears
        # it when busy AND not playing; "working" is the one status where
        # that's guaranteed to be current).
        detail = indicator.current_activity if status == "working" else None
        if web_forwarder is not None and (status, detail) != last_broadcast:
            web_forwarder.forward_status(status, detail)
            last_broadcast = (status, detail)


def _render_approval_explanation_verbose(
    content: str | None, tool: str | None, tool_input: str | None
) -> str:
    """Verbose explanation: technical details, raw JSON if available."""
    if content:
        return content
    if tool_input:
        return f"{tool or 'This request'} with input: {tool_input}"
    return f"No further detail is available for {tool or 'this request'}."


def _render_approval_explanation_plain(
    content: str | None, tool: str | None, tool_input: str | None
) -> str:
    """Plain language explanation: human-friendly intent extraction.

    For Codex: content is already human-readable, return as-is.
    For Claude Code: parse tool_input JSON to extract key details:
      - file operations: "create/edit file {path}"
      - commands: "run: {command}"
      - other: list the main parameters
    Falls back gracefully when data is missing.
    """
    if content:
        return content
    if tool_input:
        try:
            import json
            data = json.loads(tool_input) if isinstance(tool_input, str) else tool_input
            # Common Claude Code approval patterns
            if (tool and "write" in tool.lower()) or "path" in data or "file_path" in data:
                path = data.get("path") or data.get("file_path") or "a file"
                return f"Create or edit the file: {path}"
            if (tool and ("bash" in tool.lower() or "sh" in tool.lower() or "command" in tool.lower())) or "command" in data or "cmd" in data:
                cmd = data.get("command") or data.get("cmd") or "a command"
                return f"Run: {cmd}"
            if (tool and "str_replace" in tool.lower()) or "file_text" in data:
                file_text = data.get("file_text", "")
                return f"Edit the file: {file_text}" if file_text else "Edit a file"
            # Fallback: show the tool name and top-level keys
            keys = ", ".join(list(data.keys())[:3])
            return f"{tool or 'This request'} ({keys})" if keys else f"{tool or 'This request'}"
        except (json.JSONDecodeError, TypeError, AttributeError):
            # If JSON parsing fails, fall back to the verbose version
            return f"{tool or 'This request'} with input: {tool_input}"
    return f"No further detail is available for {tool or 'this request'}."


def _render_approval_explanation(
    content: str | None, tool: str | None, tool_input: str | None,
    explanation_mode: str = "plain"
) -> str:
    """Full detail for a pending approval, spoken back on an "explain"
    outcome (JP, 2026-07-23) -- unlike render_approval_request_for_speech's
    deliberately terse automatic announcement, this is only ever read aloud
    because the operator explicitly asked for more.

    explanation_mode: "plain" (default) or "verbose"
    - "plain": human-friendly intent extraction (tool-name + key parameters)
    - "verbose": technical details, raw JSON if available

    Cross-backend: Codex populates event.content (a full human-readable
    description, _describe_approval_request); Claude Code's hook-based
    APPROVAL_REQUEST instead carries tool/tool_input (raw JSON), so this
    falls back to rendering those when content is empty. Never returns
    empty -- always something sayable, even if genuinely no detail was
    captured for this request.
    """
    if explanation_mode == "plain":
        return _render_approval_explanation_plain(content, tool, tool_input)
    else:  # "verbose"
        return _render_approval_explanation_verbose(content, tool, tool_input)


_BANNER_DESCRIPTION_MAX_CHARS = 800


def approval_prompt_instruction(approval_phrase: str | None) -> str:
    """The on-screen instruction line for a pending approval. This is where
    the approval phrase is shown: it is deliberately never spoken."""
    if approval_phrase:
        return (
            f"Say '{approval_phrase}' to approve. Say 'no' to deny. "
            "Silence denies the request."
        )
    return "No interactive approval phrase is configured; this request will be denied."


def _on_backend_event(
    tui_state: ConversationTuiState | None,
    last_spoken_response: LastSpokenResponse,
    event: BackendEvent,
    approval_phrase: str | None = None,
    approval_gate: ApprovalPromptGate | None = None,
    approval_explanation_mode: str = "plain",
    indicator: WorkingIndicator | None = None,
) -> None:
    """Orchestrator's on_event hook (PR #55): feeds the TUI's transcript
    and full-detail panes from the real backend event stream, AND records
    the assistant's response to the UAT/echo log.

    TOOL_CALL/TOOL_RESULT only update `indicator.current_activity` (the
    heartbeat's "what's running right now" tag, KNOWN-ISSUES.md's
    2026-07-31 "silently busy for minutes" finding) -- full TOOL_CALL/
    TOOL_RESULT transcript-pane visibility is still future work, not
    dropped silently forever, just out of this pass's scope (matches the
    design doc's "deliberately minimal, built to be extended" phase-1
    mandate). `indicator` is optional (None in tests that don't care about
    the heartbeat tag) so every existing positional call site stays valid.

    full_detail accumulates WITHIN one turn (a backend can emit more than
    one agentMessage per turn -- e.g. reasoning-then-answer) and is reset
    by the caller when a new user utterance starts a fresh turn, so it
    always reflects "the current response," not a running transcript of
    the whole session (that's what the transcript pane is for).

    Logging the response text (not just the spoken form) is what makes a
    UAT session replayable: the live mic loop used to forward assistant
    TEXT straight to TTS and capture it nowhere, so the agent's replies --
    the most insightful lines for audio UAT -- were invisible in the log.
    We log the raw content AND the stripped-for-speech form so a reader can
    compare what the backend said against what was actually spoken aloud
    (e.g. catch markdown read-out bugs like Piper saying "asterisk
    asterisk"). tui_state may be None (non-TUI UAT mode), in which case we
    only log.

    APPROVAL_REQUEST starts approval_gate's wait right here, the instant
    the event arrives -- not on some later poll tick the way
    continue_gate's wait starts (that one is tied to playback finishing,
    which this isn't). Orchestrator itself does the TTS announcement (see
    its own _on_event) -- this hook's job is only the gate bookkeeping,
    same division of labor as everything else it does here (TUI/logging,
    not speech).
    """
    if event.type == BackendEventType.APPROVAL_REQUEST:
        if approval_gate is not None:
            approval_gate.start_waiting(
                time.monotonic(),
                explanation=_render_approval_explanation(
                    event.content, event.tool, event.tool_input,
                    approval_explanation_mode
                ),
            )
        # The approval phrase is NEVER spoken (see Orchestrator's
        # render_approval_request_for_speech): it is shown here instead,
        # for every backend. event.content is a verbose description only
        # Codex's adapter fills in (_describe_approval_request); Claude
        # Code's hook-based request carries its detail in tool/tool_input,
        # so the banner falls back to the tool plus its plain explanation.
        description = event.content or (
            f"Approval needed to run {event.tool or 'a tool'}.\n\n"
            + _render_approval_explanation(
                None, event.tool, event.tool_input, approval_explanation_mode
            )
        )
        # Instruction FIRST and the description capped: the TUI truncates
        # the frame from the bottom, and a long command must not push the
        # phrase (now shown only on screen) out of view.
        if len(description) > _BANNER_DESCRIPTION_MAX_CHARS:
            description = description[:_BANNER_DESCRIPTION_MAX_CHARS].rstrip() + " ... (truncated)"
        warning = approval_prompt_instruction(approval_phrase) + "\n\n" + description
        log.warning("%s", warning)
        if tui_state is not None:
            tui_state.warning = warning
            if event.content:
                tui_state.full_detail = event.content
        return
    if event.type == BackendEventType.ERROR:
        # docs/UAT-checklist.md [T6]: live-confirmed 2026-07-30 that an
        # ERROR event (e.g. Orchestrator._speak's TTS synthesis/playback
        # failure surfacing) reached the log and the web UI correctly, but
        # was silently dropped here -- this function only ever handled
        # APPROVAL_REQUEST/TEXT, so --tui showed nothing on-screen at all.
        # A "system" turn matches [U10]'s existing convention for
        # session-level events worth seeing inline (paused/resumed, forced
        # cutoff) -- an ERROR is exactly that class of thing, not a real
        # assistant reply.
        if event.content and tui_state is not None:
            tui_state.add_turn("system", f"error: {event.content}")
        return
    if event.type == BackendEventType.TOOL_CALL:
        if indicator is not None:
            indicator.current_activity = event.tool
        return
    if event.type == BackendEventType.TOOL_RESULT:
        # Tool finished -- back to "thinking" (deciding the next step) until
        # either another TOOL_CALL or the final TEXT arrives, so the
        # heartbeat tag shouldn't keep showing the just-finished tool.
        if indicator is not None:
            indicator.current_activity = None
        return
    if event.type != BackendEventType.TEXT or not event.content:
        return
    if indicator is not None:
        indicator.current_activity = None
    log.info("response: %s", event.content)
    spoken = strip_code_for_speech(event.content)
    last_spoken_response.text = spoken
    if spoken and spoken != event.content:
        log.info("response(spoken): %s", spoken)
    if tui_state is not None:
        tui_state.add_turn("assistant", event.content)
        tui_state.full_detail = (
            f"{tui_state.full_detail}\n\n{event.content}"
            if tui_state.full_detail
            else event.content
        )


def _draw_conversation_tui(tui_state: ConversationTuiState) -> None:
    cols, rows = shutil.get_terminal_size()
    lines = render_conversation_frame(tui_state, cols, rows, time.monotonic())
    frame = "\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J"
    sys.stdout.write(frame)
    sys.stdout.flush()


_TUI_SCROLL_PAGE = 10  # lines per PgUp/PgDn -- roughly one screenful at typical sizes


def _handle_tui_key(tui_state: ConversationTuiState, key: str) -> None:
    """Apply one decoded key to the conversation TUI's scroll state.

    Pure state mutation (no I/O), same split as everything else in
    convobox.tui -- render.py clamps whatever offset lands here against
    the CURRENT frame's line count, so this function never needs to know
    pane heights or how much history exists; it just nudges a counter.
    """
    if key == "TAB":
        tui_state.focus_pane = "transcript" if tui_state.focus_pane == "detail" else "detail"
        return
    attr = "transcript_scroll" if tui_state.focus_pane == "transcript" else "detail_scroll"
    if key == "HOME":
        setattr(tui_state, attr, 1_000_000)  # clamped to the real max at render time
    elif key == "END":
        setattr(tui_state, attr, 0)
    else:
        delta = {"UP": 1, "DOWN": -1, "PGUP": _TUI_SCROLL_PAGE, "PGDN": -_TUI_SCROLL_PAGE}.get(key)
        if delta is not None:
            setattr(tui_state, attr, max(0, getattr(tui_state, attr) + delta))


# Windows scan codes for the "\x00"/"\xe0"-prefixed extended keys msvcrt.getwch()
# returns (conio.h getch() table): Home=71 'G', Up=72 'H', PgUp=73 'I',
# Left=75 'K', Right=77 'M', End=79 'O', Down=80 'P', PgDn=81 'Q'. Only the
# ones the conversation TUI actually binds are mapped -- Left/Right are
# reserved (unused today) rather than silently mapped to something odd.
_WIN_EXTENDED_KEYS = {"H": "UP", "P": "DOWN", "I": "PGUP", "Q": "PGDN", "G": "HOME", "O": "END"}

# POSIX CSI final-byte / tilde-code mappings for the same key set. Arrow
# keys are a single final byte after "ESC ["; PgUp/PgDn/Home/End on most
# real terminals (xterm, gnome-terminal, iTerm2, Windows Terminal's own
# POSIX-style reporting under WSL) are "ESC [ <digits> ~" instead --
# confirmed against the VT/xterm control-sequence conventions, not
# assumed, since this is exactly the class of "looks obviously right"
# escape-sequence claim that has burned this project before (see
# docs/DESIGN-echo-and-barge-in.md's PortAudio constraint-name mistake).
_POSIX_CSI_FINAL = {"A": "UP", "B": "DOWN", "H": "HOME", "F": "END"}
_POSIX_CSI_TILDE = {"5": "PGUP", "6": "PGDN"}


def _self_signal_interrupt() -> None:
    """Deliver a real interrupt to this process, reaching the MAIN task's
    own try/finally shutdown path -- not a plain `raise KeyboardInterrupt`,
    which would only unwind whichever task happens to be running at the
    call site. Two call sites need exactly this: _read_pending_key's
    Windows Ctrl+C workaround (below -- msvcrt.getwch() reads Ctrl+C as a
    literal byte rather than letting it generate the console event
    Python's SIGINT handler would otherwise catch) and the web UI's Quit
    button (POST /api/quit, src/convobox/web/app.py) -- both run inside a
    task that is never awaited during normal operation (the TUI's render
    task; the web server's own request-handling task), so raising there
    directly would die unnoticed instead of reaching the shutdown code.
    Re-emitting a real OS-level interrupt instead reaches Python's actual
    signal handler, which delivers KeyboardInterrupt to wherever the MAIN
    task is awaiting -- exactly like an unswallowed terminal Ctrl+C.
    """
    if sys.platform == "win32":
        # pid=0, not os.getpid(): Win32's GenerateConsoleCtrlEvent (what
        # os.kill(..., CTRL_C_EVENT) calls under the hood on Windows)
        # takes a PROCESS GROUP id, not an arbitrary pid -- 0 means
        # "every process sharing this console," which reliably includes
        # us. This process's own pid only happens to equal its process
        # group id if it's the group's leader, which a python.exe
        # launched as a shell's child normally is NOT -- passing
        # os.getpid() here would silently fail to deliver the event in
        # the common case.
        os.kill(0, signal.CTRL_C_EVENT)
    else:
        # POSIX has no such process-group subtlety for SIGINT -- signaling
        # your own pid is the standard, reliable form.
        os.kill(os.getpid(), signal.SIGINT)


def _read_pending_key() -> str | None:
    """Non-blocking single-keypress read for the conversation TUI's scroll
    controls. Returns None immediately when no key is waiting -- safe to
    poll once per frame from _tui_render_loop without ever blocking the
    event loop (unlike scripts/settings_tui.py's read_key(), a BLOCKING
    read used by that script's synchronous, non-asyncio main loop; kept
    as a separate function rather than shared, since the two have
    incompatible blocking contracts).

    Assumes the terminal is already in raw/cbreak mode on POSIX for the
    whole --tui session (set once in main(), restored in its finally
    block) -- this function only polls and reads, it never changes
    terminal modes itself, so it can be called every 0.1s cheaply.
    """
    if sys.platform == "win32":
        import msvcrt

        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
        if ch == "\x03":
            # Confirmed live (JP, 2026-07-28): Ctrl+C did nothing during a
            # --tui session. Root cause traced here -- msvcrt.getwch()
            # reads Ctrl+C as a literal 0x03 byte from the raw console
            # input buffer rather than letting it generate the normal
            # Ctrl+C console event Python's default SIGINT handler would
            # otherwise turn into a KeyboardInterrupt (a well-known
            # msvcrt.getch()/getwch() gotcha on Windows -- it bypasses the
            # console's normal processed-input path).
            _self_signal_interrupt()
            return None
        if ch in ("\x00", "\xe0"):
            code = msvcrt.getwch()
            return _WIN_EXTENDED_KEYS.get(code)
        return "TAB" if ch == "\t" else None

    import select

    fd = sys.stdin.fileno()
    if not select.select([fd], [], [], 0)[0]:
        return None
    ch = sys.stdin.read(1)
    if ch == "\t":
        return "TAB"
    if ch != "\x1b":
        return None
    # Drain the rest of the escape sequence. A bare ESC keypress (no
    # follow-up bytes) times out the first select() below and is dropped
    # silently -- the conversation TUI has no ESC-bound action today.
    if not select.select([fd], [], [], 0.05)[0]:
        return None
    if sys.stdin.read(1) != "[":
        return None
    if not select.select([fd], [], [], 0.05)[0]:
        return None
    code = sys.stdin.read(1)
    if code in _POSIX_CSI_FINAL:
        return _POSIX_CSI_FINAL[code]
    if not code.isdigit():
        return None
    digits = code
    while select.select([fd], [], [], 0.05)[0]:
        nxt = sys.stdin.read(1)
        if nxt == "~":
            break
        digits += nxt
    return _POSIX_CSI_TILDE.get(digits)


async def _tui_render_loop(tui_state: ConversationTuiState) -> None:
    while True:
        key = _read_pending_key()
        if key is not None:
            _handle_tui_key(tui_state, key)
        _draw_conversation_tui(tui_state)
        await asyncio.sleep(0.1)


def _check_backend_permission_mode(backend: object, interaction: object) -> None:
    """Enforce permission_mode as the single source of truth: reject a
    conflicting command flag, reject a claude-code approval hook with
    nothing able to answer it, warn where the mode can't be enforced, log
    the effective posture. SystemExit on conflict (safety control -- fail
    closed rather than run with an ambiguous posture)."""
    conflict = detect_permission_conflict(backend)  # type: ignore[arg-type]
    if conflict is not None:
        raise SystemExit(conflict)
    approval_gap = detect_claude_code_approval_gap(backend, interaction)  # type: ignore[arg-type]
    if approval_gap is not None:
        raise SystemExit(approval_gap)
    name = getattr(backend, "name", "")
    mode = getattr(backend, "permission_mode", "plan")
    if name == "opencode" and mode != "plan":
        log.warning(
            "backend.permission_mode=%r has NO effect on opencode -- its "
            "permissions are set by wherever `opencode serve` was launched; "
            "configure them there. See docs/DESIGN-backend-sandboxing.md.",
            mode,
        )
    if name == "codex" and mode == "approve":
        # Fail here, at the same clean SystemExit layer as the claude-code
        # approval-gap check above, rather than only inside
        # CodexAdapter.__init__ (create_backend_adapter runs later) --
        # same "fail closed with a clear message" stance, just moved
        # earlier so the failure reads as a deliberate startup guard, not
        # a raw traceback from deep in adapter construction. See
        # codex.py's _CODEX_APPROVE_MODE_ERROR for the full reasoning
        # (live-verified 2026-09-02, docs/KNOWN-ISSUES.md): no codex-cli
        # approval_policy value both starts successfully AND actually
        # escalates a write to approval on the current codex-cli version.
        raise SystemExit(_CODEX_APPROVE_MODE_ERROR)
    acp_approve_error = detect_acp_approve_unsupported(backend)  # type: ignore[arg-type]
    if acp_approve_error is not None:
        # Pulled into a shared config.py function 2026-09-09 so
        # doctor.py/settings_tui.py can catch this same misconfiguration
        # too, not just this startup guard -- see that function's own
        # docstring for the gap this closes.
        raise SystemExit(acp_approve_error)
    log.info("backend permission_mode: %s (%s)", mode, name)


def _check_plan_mode_blocks_artifact_tools(backend: object) -> None:
    """Warn that the show_document/get_shown_artifact MCP tools
    (web/mcp_server.py) won't respond headless under claude-code's
    default permission_mode. Only called when the MCP server is actually
    being mounted (config.web.enabled and backend.working_dir both set --
    see the call site), so this only fires when it's actually relevant."""
    name = getattr(backend, "name", "")
    mode = getattr(backend, "permission_mode", "plan")
    if name == "claude-code" and mode == "plan":
        log.warning(
            "backend.permission_mode=plan reliably blocks the "
            "show_document/get_shown_artifact MCP tools headless -- "
            "ExitPlanMode doesn't work in --print mode. The artifact pane "
            "will still work for files the backend writes; it just won't "
            "respond to agent-initiated show/what's-showing requests. See "
            "docs/ARTIFACT-PANE-SCOPE.md.",
        )


_REPO_ROOT = Path(__file__).resolve().parent.parent


def _check_backend_working_dir(backend: object) -> None:
    """Validate backend.working_dir and warn about the dangerous cases.

    A coding-agent backend WRITES files in its working directory, so the
    default (unset -> the agent inherits ConvoBox's own cwd) can let a voice
    session silently edit ConvoBox's source. This raises on a nonexistent
    directory and warns loudly when the working dir is ConvoBox's own repo,
    is unset for a subprocess backend, or is set for opencode (no effect).
    See docs/DESIGN-backend-sandboxing.md.
    """
    name = getattr(backend, "name", "")
    working_dir = getattr(backend, "working_dir", None)
    if name == "opencode":
        if working_dir:
            log.warning(
                "backend.working_dir=%r has NO effect on the opencode backend -- "
                "opencode's directory is set by wherever `opencode serve` was "
                "launched. Start the server from your workspace instead.",
                working_dir,
            )
        return
    if working_dir is None:
        log.warning(
            "backend.working_dir is unset: the %s agent will run in ConvoBox's "
            "own directory and can modify its source. Set backend.working_dir "
            "(or pass --working-dir) to an isolated workspace. See "
            "docs/DESIGN-backend-sandboxing.md.",
            name,
        )
        return
    resolved = Path(working_dir).expanduser().resolve()
    if not resolved.is_dir():
        raise SystemExit(
            f"backend.working_dir {working_dir!r} is not an existing directory"
        )
    if resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents:
        log.warning(
            "backend.working_dir %r is inside ConvoBox's own source tree -- the "
            "agent can modify the product's code. Point it at a separate "
            "workspace.",
            str(resolved),
        )
    not_git = detect_working_dir_not_git(backend)  # type: ignore[arg-type]
    if not_git is not None:
        log.warning("%s", not_git)


async def _cancel_main_on_web_server_exit(
    web_server_task: asyncio.Task[None], main_task: asyncio.Task[None]
) -> None:
    """uvicorn.Server.serve() installs its OWN signal.signal(SIGINT/SIGTERM/
    SIGBREAK, ...) handler for as long as it's running (uvicorn.server.
    Server.capture_signals, unconditional -- no opt-out in 0.51.0), which
    REPLACES Python's default handler process-wide. Confirmed live,
    2026-07-28: with --web active, neither a real terminal Ctrl+C nor the
    web UI's own Quit button (_self_signal_interrupt's re-emitted
    CTRL_C_EVENT/SIGINT) ever reaches the mic loop -- uvicorn's handler
    intercepts the signal first, sets its own `should_exit`, and gracefully
    stops JUST the web server; the rest of the session (mic loop, backend
    adapter) runs on completely unaffected, which is what actually produced
    "quit doesn't quit, and the browser's reconnect makes it look like a
    new session started while the old one keeps going."

    This task watches for the web server ending on its own -- the only way
    that can happen before the mic loop's own `finally` deliberately calls
    _stop_web_server -- and cancels the main task in response, so a signal
    uvicorn intercepted still reaches the same shutdown path a signal
    delivered directly to the main task would have.
    """
    with contextlib.suppress(asyncio.CancelledError):
        await web_server_task
    if not main_task.done():
        main_task.cancel()


def _install_web_sigint_override(main_task: asyncio.Task[None]) -> None:
    """Directly takes ownership of SIGINT/SIGTERM/SIGBREAK away from
    uvicorn.Server.serve() (see _cancel_main_on_web_server_exit's docstring
    for why it steals them in the first place), instead of depending on
    should_exit eventually propagating through that watchdog.

    Confirmed live, 2026-07-29: with the watchdog alone, JP's real
    terminal Ctrl+C during a --tui --web session still did nothing --
    the watchdog's correctness had only been verified against directly
    setting server.should_exit=True, never against a REAL OS-level
    Ctrl+C (Windows console signal delivery is notoriously unreliable to
    reproduce in a sandboxed/automated test, confirmed while chasing this
    same bug earlier). Owning the handler directly removes that whole
    dependency chain -- verified for real this time: `signal.signal`
    always dispatches to whichever handler was registered MOST
    RECENTLY, so calling this AFTER yielding to the event loop once
    (letting uvicorn's own capture_signals() install its handler first)
    guarantees this one wins; confirmed by reading back
    signal.getsignal(SIGINT) before/after, and by using signal.
    raise_signal(SIGINT) to exercise Python's actual signal-dispatch
    machinery end-to-end (not a synthetic call), which correctly invoked
    this handler and not uvicorn's.

    The watchdog above is left in place as a harmless backup (it will
    simply never fire first now, since main_task.cancel() from here
    reaches _stop_web_server's own deliberate should_exit=True before
    the web server could ever end "on its own" again).
    """

    def _handler(signum: int, frame: object) -> None:
        _cancel_main_task(main_task)

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is not None:
            signal.signal(sig, _handler)


def _cancel_main_task(main_task: asyncio.Task[None]) -> None:
    """The web UI's Quit button deliberately does NOT reuse
    _self_signal_interrupt's OS signal round-trip: this closure and the
    route handler that calls it both already run on the SAME event loop
    as the main task, so a direct, ordinary asyncio cancellation reaches
    it deterministically -- no dependency on whether a real SIGINT/
    CTRL_C_EVENT actually gets delivered by the OS (Windows console signal
    delivery is its own can of worms -- see _read_pending_key's Ctrl+C
    comment), and no fight with uvicorn.Server.serve()'s own signal
    handler stealing SIGINT away while the web server is up (see
    _cancel_main_on_web_server_exit's docstring for that mechanism, which
    covers the OTHER way this same failure mode can appear: a real
    terminal Ctrl+C while --web is active, which has no route handler to
    call this from directly).
    """
    if not main_task.done():
        main_task.cancel()


async def _transcribe_with_timeout(
    transcriber: STTEngine, utterance: np.ndarray, timeout_s: float | None
) -> TranscriptResult | None:
    """Runs transcriber.transcribe() in a thread, with an optional cap on
    how long the mic loop will wait for it, returning None (after logging
    and invalidating the engine) if it doesn't return in time.

    Offloaded to a thread unconditionally, not just when timeout_s is
    set: a slow/stuck transcribe() call must not freeze the rest of the
    app (web UI, TUI, the heartbeat watchdog) even with no timeout
    configured -- live-hit 2026-08-06: transcribe() ran synchronously on
    the main event loop with no offload at the time, and a single stuck
    call froze EVERYTHING, including the once-a-second background
    watchdog, while mic capture (a separate thread) kept running the
    whole time -- confirmed via AEC-dump frame-count forensic cross-check.
    See docs/field-notes/2026-08-06-resume-word-hallucination-and-runaway-repetition.md.

    timeout_s=None (the default) makes wait_for behave exactly like a
    plain await -- waits indefinitely, zero behavior change from before
    this existed beyond the (strictly beneficial, no behavior change to
    the result itself) thread offload, same opt-in-tuning convention as
    STTConfig's other knobs (temperature, condition_on_previous_text).

    A real timeout can only ABANDON a stuck call, not kill it -- Python
    cannot force-terminate a native thread. transcriber.invalidate() (see
    STTEngine's own docstring) tells the engine not to trust whatever
    that abandoned call's background thread might still be doing, so the
    NEXT call gets a fresh model rather than racing the old one.
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(transcriber.transcribe, utterance), timeout=timeout_s
        )
    except TimeoutError:
        log.warning(
            "STT transcribe() did not return within %.0fs -- abandoning this "
            "utterance as unheard. If this was a genuine native-level hang "
            "(not just slow), the background thread running it may still be "
            "alive (Python cannot force-kill a native call) -- the STT model "
            "will be reloaded before the next utterance either way.",
            timeout_s,
        )
        transcriber.invalidate()
        return None


async def run(args: argparse.Namespace) -> None:
    main_task = asyncio.current_task()
    # One-time, best-effort move of anything still at the pre-2026-09-04
    # CWD-relative locations into the new user-data directory -- see
    # convobox.paths' own module docstring. Must run before
    # resolve_config_path()/load_config() below, since a legacy
    # convobox.yaml is one of the things it may relocate.
    for moved in migrate_legacy_layout():
        log.info("migrated to the new user-data directory: %s", moved)
    config_path = resolve_config_path(args.config)
    config = load_config(args.config)
    if args.permission_mode is not None:
        config.backend.permission_mode = args.permission_mode
    _check_backend_permission_mode(config.backend, config.interaction)
    hotword_phrase = detect_approval_phrase_in_hotwords(config.stt, config.interaction)
    if hotword_phrase is not None:
        log.warning("%s", hotword_phrase)
    if args.working_dir is not None:
        config.backend.working_dir = args.working_dir
    _check_backend_working_dir(config.backend)
    if args.web:
        config.web.enabled = True
    # The "show_document" MCP tool (web/mcp_server.py, docs/ARTIFACT-PANE-
    # SCOPE.md's "Agent-Initiated Artifacts" section) -- generated here,
    # BEFORE create_backend_adapter(), because config.web.port/enabled are
    # already final at this point (unlike the server's actual bound
    # SOCKET, which doesn't exist yet -- but the port is a fixed config
    # value, not OS-assigned, so the URL is known without waiting for the
    # server to actually start). None/None (mounts nothing, adds no CLI
    # flags) unless BOTH web.enabled and backend.working_dir are set --
    # matches add_mcp_routes()'s own condition: no pane to show anything
    # in without the former, nothing to fence a path against without the
    # latter. Always 127.0.0.1 for the CONNECT address regardless of
    # web.bind_address (which only controls what interface the server
    # LISTENS on) -- the backend CLI is a same-machine subprocess, so
    # loopback always reaches it even when bind_address is 0.0.0.0.
    mcp_url: str | None = None
    mcp_token: str | None = None
    if config.web.enabled and config.backend.working_dir:
        mcp_token = secrets.token_hex(16)
        # Trailing slash deliberate: the mounted MCP sub-app's own route
        # lives at exactly that path, and Starlette's redirect-to-add-a-
        # slash behavior only fires for GET/HEAD, never POST (redirecting
        # a POST would silently drop its body) -- live-confirmed 2026-08-
        # 1x: a bare "/mcp" POST 404s/405s depending on the exact mount
        # wrapping, never redirects. Sending the correctly-slashed URL up
        # front avoids relying on a redirect that was never going to
        # happen for this client's request method anyway.
        mcp_url = f"http://127.0.0.1:{config.web.port}/mcp/"
        _check_plan_mode_blocks_artifact_tools(config.backend)
    adapter = create_backend_adapter(config.backend, mcp_url=mcp_url, mcp_token=mcp_token)
    # Phase 3 (docs/DESIGN-0.3.0-interaction-and-safety.md): voice-gated
    # tool approval. The GATE (this) is backend-agnostic -- it just needs
    # a phrase to recognize, and does nothing if the active backend never
    # emits APPROVAL_REQUEST. Whether a backend actually gates anything is
    # driven entirely by config.backend.permission_mode == "approve" (see
    # create_backend_adapter/ClaudeCodeAdapter/CodexAdapter, each derives
    # its own hook/channel wiring from permission_mode -- no separate flag
    # passed through here). There is no safe default phrase -- see
    # InteractionConfig.approval_phrase's own field comment for why.
    # Built here, before Orchestrator, so Orchestrator.hard_stop() can be
    # given the gate directly (to cancel a pending wait on hard-stop) --
    # see Orchestrator's own approval_gate docstring/param.
    approval_gate = (
        ApprovalPromptGate(
            ApprovalDetector(config.interaction.approval_phrase),
            config.interaction.approval_timeout_s,
        )
        if config.interaction.approval_phrase is not None
        else None
    )
    adapter.set_interactive_approvals(approval_gate is not None)
    echo_filter = SpokenEchoFilter()
    tts = SpokenTextRecorder(create_tts_engine(config.tts, DEFAULT_VOICES_DIR), echo_filter)
    player: EchoAwarePlayer = MutePlayer() if args.mute else EchoAwarePlayer(
        device=_validate_audio_device(config.audio.output_device, "output")
    )
    safeword = SafewordDetector(config.safeword.hard_stop_phrases)
    transcript_corrector = TranscriptCorrector(config.stt.corrections)
    # --tui only applies to the live mic loop, not --text mode (which
    # returns before the mic loop even exists, below) -- constructed here
    # regardless so it's in scope for the Orchestrator on_event wiring,
    # but never entered into alt-screen or rendered unless the mic loop
    # actually runs. The on_event hook is wired UNCONDITIONALLY (even with
    # tui_state=None) so the assistant's responses are recorded to the log
    # in every mode -- without it, a plain listening/UAT session forwarded
    # replies straight to TTS and captured them nowhere, leaving the most
    # useful lines of an audio UAT invisible in the log.
    tui_state = ConversationTuiState() if (args.tui and args.text is None) else None
    last_spoken_response = LastSpokenResponse()
    if tui_state is not None:
        tui_state.backend_name = config.backend.name
        tui_state.aec_enabled = config.audio.echo_cancellation
        tui_state.aec_dump_active = args.aec_dump is not None and config.audio.echo_cancellation
    # Web UI (docs/WEB-UI-ARCHITECTURE.md): off by default (web_forwarder is
    # None, on_event's dispatch below skips it entirely -- zero behavior
    # change from before this existed). web.enabled alone gets a real local
    # server with live SSE broadcast and no persistence; web.history_tracking_
    # enabled on top of that adds SQLite storage -- WebEventForwarder's own
    # two independently-optional halves.
    #
    # web_app_history is ALWAYS constructed when web.enabled (real file when
    # tracking is on, otherwise a throwaway in-memory DB) -- create_app's
    # REST endpoints (/api/sessions etc.) need *some* HistoryDB to query
    # regardless. It is only ever passed to WebEventForwarder's own
    # `history` kwarg when tracking is actually on, though -- with tracking
    # off, nothing ever gets written to it (by design: no persistence means
    # no persistence, not "persisted somewhere you didn't ask for"), so the
    # REST endpoints just honestly report empty; the live SSE tap still
    # works either way, since that's the other, always-on half.
    web_forwarder = None
    web_broadcaster = None
    web_server = None
    web_server_task: asyncio.Task[None] | None = None
    web_server_watchdog: asyncio.Task[None] | None = None
    # Populated below once the real Orchestrator/ApprovalPromptGate exist
    # (WebApprovalBridge.set_targets) -- create_app() needs something to
    # hand its route closures at server-startup time, which happens here,
    # before either of those is built. None until config.web.enabled AND
    # a real approval_phrase are both configured (matches approval_gate's
    # own condition below) -- the /api/sessions/{id}/approval endpoint
    # reports "nothing pending" via approval_bridge itself in that case.
    approval_bridge = None
    # Populated below once the real ListeningGate/player/tts/adapter exist
    # (WebListeningBridge.set_targets), same staging reasoning as
    # approval_bridge above -- create_app() needs something to hand its
    # route closures before any of those are built.
    listening_bridge = None
    # Same staging reasoning as approval_bridge/listening_bridge above --
    # populated below once the real Orchestrator exists
    # (WebSafewordBridge.set_targets).
    safeword_bridge = None
    # Same staging reasoning as approval_bridge/listening_bridge above --
    # populated below once the real Orchestrator/TranscriptCorrector exist
    # (WebTextInputBridge.set_targets).
    text_bridge = None
    if config.web.enabled:
        # Type-narrowing only, not a real runtime check: this branch only
        # ever executes inside run(), which only ever executes as
        # asyncio.run()'s own task, so main_task is never actually None.
        assert main_task is not None  # nosec B101
        # Lazy, opt-in import: fastapi/uvicorn are the "web" extra (`uv sync
        # --extra web`), not a main dependency -- most CLI/TUI-only users
        # never need a web server or its dependency footprint, same
        # reasoning as aec/piper/cuda's own extras.
        try:
            import uvicorn

            from convobox.web.app import create_app
            from convobox.web.bridge import (
                WebApprovalBridge,
                WebListeningBridge,
                WebSafewordBridge,
                WebTextInputBridge,
            )
        except ImportError as e:
            raise ImportError(
                "web.enabled is set but the 'web' extra isn't installed. "
                "Install it with `uv sync --extra web` (or "
                "`pip install -e '.[web]'`) to use the web UI."
            ) from e
        web_broadcaster = EventBroadcaster()
        web_app_history = (
            HistoryDB(Path(config.web.history_dir) / "events.db")
            if config.web.history_tracking_enabled
            else HistoryDB(Path(":memory:"))
        )
        web_forwarder = WebEventForwarder(
            new_session_id(),
            history=web_app_history if config.web.history_tracking_enabled else None,
            broadcaster=web_broadcaster,
            approval_phrase=config.interaction.approval_phrase,
        )
        approval_bridge = WebApprovalBridge()
        listening_bridge = WebListeningBridge()
        safeword_bridge = WebSafewordBridge()
        text_bridge = WebTextInputBridge()
        # Real per-session auth for the browser UI itself (2026-09-01,
        # GitHub security review) -- same "random token over a loopback
        # channel" shape as mcp_token above and the approval-hook TCP
        # server, not a new pattern. Embedded in the URL this session
        # prints below; see web/app.py's require_web_ui_token for the
        # full reasoning (why this, not a cookie).
        web_ui_token = secrets.token_hex(16)
        # A SECOND, independently-random token, narrowly scoped to just
        # the artifact-read routes (2026-09-02, cross-session security
        # review -- see require_web_ui_token's docstring in app.py for
        # the full reasoning). This is the one embedded in artifact
        # `<img src>`/`<iframe src>`/download-link/"open in new tab"
        # URLs, NOT web_ui_token -- if it leaks out of a malicious
        # artifact, the most it authorizes is re-fetching artifact
        # content, never /api/quit or /api/settings.
        artifact_token = secrets.token_hex(16)
        web_app = create_app(
            db=web_app_history,
            broadcaster=web_broadcaster,
            display=config.display,
            approval_bridge=approval_bridge,
            listening_bridge=listening_bridge,
            safeword_bridge=safeword_bridge,
            text_bridge=text_bridge,
            quit_handler=lambda: _cancel_main_task(main_task),
            config_path=config_path,
            working_dir=(
                Path(config.backend.working_dir) if config.backend.working_dir else None
            ),
            mcp_token=mcp_token,
            web_forwarder=web_forwarder,
            web_ui_token=web_ui_token,
            artifact_token=artifact_token,
            port=config.web.port,
        )
        web_uvicorn_config = uvicorn.Config(
            web_app,
            host=config.web.bind_address,
            port=config.web.port,
            log_level="warning",
        )
        web_server = uvicorn.Server(web_uvicorn_config)
        web_server_task = asyncio.ensure_future(web_server.serve())
        # Give web_server_task an actual turn to run before installing our
        # own SIGINT/SIGTERM/SIGBREAK override -- uvicorn.Server.serve()
        # installs ITS handler as literally the first thing it does once
        # scheduled, so this guarantees ours is registered after (and
        # therefore wins). See _install_web_sigint_override's docstring.
        await asyncio.sleep(0.05)
        _install_web_sigint_override(main_task)
        web_server_watchdog = asyncio.ensure_future(
            _cancel_main_on_web_server_exit(web_server_task, main_task)
        )
        # host in the printed URL is deliberately the loopback name a
        # browser can actually open, not config.web.bind_address verbatim
        # -- 0.0.0.0 is a valid bind address but not a valid URL host to
        # navigate to from this same machine.
        web_url_host = (
            "127.0.0.1" if config.web.bind_address == "0.0.0.0" else config.web.bind_address  # nosec B104
        )
        # Token deliberately kept OUT of the log.info call below: --tui
        # mode redirects logging.basicConfig to a FileHandler
        # (_TUI_LOG_FILE), so a token embedded there would sit in a
        # persistent, plaintext log file rather than just this session's
        # scrollback (2026-09-02, cross-session security review). print()
        # goes to the actual console the user is looking at, not the log.
        log.info(
            "web UI listening on http://%s:%d/ (history_tracking=%s)",
            web_url_host, config.web.port, config.web.history_tracking_enabled,
        )
        web_ui_url = (
            f"http://{web_url_host}:{config.web.port}/"
            f"?token={web_ui_token}&atoken={artifact_token}"
        )
        print(f"web UI: open {web_ui_url}", flush=True)
        if not args.no_browser:
            # JP, live, 2026-09-02: "we should try to open the webui in the
            # user's default browser" -- best-effort only. webbrowser.open()
            # can fail in a genuinely headless environment (no DISPLAY on
            # Linux, no default handler registered, SSH with no X
            # forwarding) -- never let that take the whole session down;
            # the URL printed above is still right there either way.
            try:
                webbrowser.open(web_ui_url)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not auto-open the web UI in a browser: %s", exc)

    # Live UAT, 2026-08-10: real NameError, reproduced on the first backend
    # event of any --text run ("cannot access free variable 'indicator'").
    # _dispatch_event below closes over `indicator`, and the comment at its
    # real assignment further down (`indicator = WorkingIndicator()`)
    # reasoned that's fine because Python resolves closures at CALL time,
    # not definition time -- true for the mic-loop path, but it missed that
    # --text mode calls _dispatch_event (via handle_transcript(), a few
    # lines below) and returns BEFORE that assignment is ever reached, so
    # the closure sees a genuinely unbound name, not just a stale value.
    # _on_backend_event's own `indicator: WorkingIndicator | None = None`
    # parameter already tolerates having no indicator to update (nothing to
    # animate outside the mic-loop/TUI path) -- this default just makes
    # that the REAL value --text mode's dispatches see, instead of an
    # unbound-variable crash. The mic-loop path still reassigns this same
    # name to a real WorkingIndicator further down, which _dispatch_event
    # picks up the same way it always did.
    indicator: WorkingIndicator | None = None

    def _dispatch_event(event: BackendEvent) -> None:
        _on_backend_event(
            tui_state, last_spoken_response, event,
            config.interaction.approval_phrase, approval_gate,
            config.interaction.approval_explanation_mode, indicator,
        )
        if web_forwarder is not None:
            web_forwarder(event)

    summarizer = None
    if config.interaction.summarize_long_responses:
        claude_path = shutil.which("claude")
        if claude_path is None:
            log.warning(
                "interaction.summarize_long_responses is on but the `claude` CLI is not on "
                "PATH; long replies will be spoken unsummarized"
            )
        else:
            summarizer = ClaudeCliSummarizer(
                command=claude_path,
                model=config.interaction.summary_model,
                timeout_s=config.interaction.summary_timeout_s,
            )
            log.info(
                "spoken summaries on: replies of %d+ words are also sent to a one-shot "
                "`claude` call (model %s) to be summarized",
                config.interaction.summary_min_words, config.interaction.summary_model,
            )
    orchestrator = Orchestrator(
        adapter=adapter,
        safeword=safeword,
        tts=tts,
        player=player,
        on_event=_dispatch_event,
        summarizer=summarizer,
        summary_min_words=config.interaction.summary_min_words,
        tier_responses=config.interaction.tier_responses,
        approval_phrase=config.interaction.approval_phrase,
        approval_gate=approval_gate,
        kill_phrase=config.safeword.kill_phrase,
        # Reuses the exact same real-interrupt mechanism the web UI's Quit
        # button and the TUI's Ctrl+C workaround already use (see this
        # function's own docstring) -- Orchestrator.force_kill() has
        # already synchronously killed the backend's OS process by the
        # time this fires, so unlike Quit alone, ending the session here
        # does not depend on this signal actually being delivered/handled
        # promptly for the one thing that actually mattered (the
        # subprocess being dead). This just asks the rest of the app
        # (mic stream, web server) to unwind the same way Quit does.
        on_kill_phrase=_self_signal_interrupt,
    )
    continue_gate = ContinuePromptGate(ContinueDetector(), config.interaction.continue_timeout_s)
    if approval_bridge is not None:
        approval_bridge.set_targets(orchestrator, approval_gate)
    error_ladder = RecognitionErrorLadder()

    log.info(
        "backend=%s  voice=%s  safeword=%r  pid=%d",
        config.backend.name,
        config.tts.voice,
        config.safeword.hard_stop_phrases[0],
        os.getpid(),
    )
    if config.safeword.kill_phrase is not None:
        log.info(
            "kill phrase %r configured -- force-kills the backend process "
            "and ends this session, instead of the normal hard-stop",
            config.safeword.kill_phrase,
        )

    if args.text is not None:
        # Scriptable single-shot validation: the full Orchestrator/backend/
        # TTS path with the mic taken out of the equation.
        text = transcript_corrector.correct(args.text)
        if text != args.text:
            log.info("corrected transcript before command routing: %r -> %r", args.text, text)
        if web_forwarder is not None:
            web_forwarder.forward_transcript(text)
        await orchestrator.handle_transcript(text)
        await _drain_until_idle(adapter, timeout_s=args.timeout)
        await _deny_pending_approval_before_text_exit(orchestrator, approval_gate, web_forwarder)
        player.wait()
        await orchestrator.stop_event_loop()
        await adapter.aclose()
        if web_broadcaster is not None:
            await web_broadcaster.close_all()
        await _stop_web_server(web_server, web_server_task)
        return

    # Imported lazily so --text mode works on hosts without PortAudio.
    from convobox.audio.capture import MicrophoneStream
    from convobox.stt.factory import create_stt_engine
    from convobox.vad.segmenter import UtteranceSegmenter

    # Guarded BEFORE the heavyweight setup: the second instance should
    # fail in milliseconds, not after loading Whisper. Only mic mode is
    # guarded -- a one-shot --text run alongside a listening instance is
    # legitimate (it touches no microphone).
    instance_lock = acquire_single_instance_lock()
    if instance_lock is None:
        log.error(
            "another run_convobox.py is already listening (instance lock "
            "127.0.0.1:%d is held). Two LOGICAL instances contend for the "
            "mic and split the conversation. NOTE when checking processes: "
            "on Windows uv venvs, ONE instance always shows as TWO python "
            "processes (launcher parent + interpreter child) -- count by "
            "ParentProcessId, see docs/UAT-checklist.md [O1].",
            SINGLE_INSTANCE_PORT,
        )
        # The adapter (real subprocess/HTTP client) and web server (if
        # --web) were already started above, before this check ever runs
        # (deliberately AFTER the lightweight setup but BEFORE the
        # heavyweight STT/mic init, per the comment above) -- a bare
        # `raise SystemExit(2)` here left both dangling, surfacing as the
        # same noisy uvicorn lifespan-task "Exception in ASGI application"
        # traceback _stop_web_server's callers elsewhere already avoid
        # (see EventBroadcaster.close_all()'s docstring and
        # docs/KNOWN-ISSUES.md). Same graceful-shutdown sequence as every
        # other exit path, not a new mechanism.
        await orchestrator.stop_event_loop()
        await adapter.aclose()
        if web_broadcaster is not None:
            await web_broadcaster.close_all()
        await _stop_web_server(web_server, web_server_task)
        raise SystemExit(2)
    log.info("single-instance lock acquired (pid=%d)", os.getpid())

    transcriber = create_stt_engine(config.stt)
    if tui_state is not None:
        tui_state.stt_device = transcriber.resolved_device
    segmenter = UtteranceSegmenter(config.vad)
    device = _resolve_device(args.device, config.audio.input_device)

    canceller = None
    aec_dump = None
    incident_capture = None
    if args.capture_incidents is not None:
        capture_root = Path(args.capture_incidents) if args.capture_incidents else Path(".incident-captures")
        incident_capture = IncidentCapture(capture_root, args.capture_before_s, args.capture_after_s)
        log.warning(
            "incident audio capture ARMED -- retaining %.1fs in memory and writing only after "
            "a barge-in or safeword to %s", args.capture_before_s, capture_root,
        )
    mic_holder: dict[str, object] = {}
    if args.aec_dump is not None and not config.audio.echo_cancellation:
        log.warning(
            "--aec-dump has no effect: audio.echo_cancellation is off, "
            "so there is no reference/capture stream to record"
        )
    if config.audio.echo_cancellation:
        from convobox.audio.aec import AecDumpWriter, EchoCanceller

        if args.aec_dump is not None:
            dump_root = Path(args.aec_dump) if args.aec_dump else Path(".aec-dumps")
            dump_dir = dump_root / time.strftime("%Y%m%d-%H%M%S")
            aec_dump = AecDumpWriter(dump_dir)
            log.info(
                "AEC dump ON -- recording reference.wav / mic-raw.wav / "
                "mic-processed.wav to %s (replay offline against any "
                "hypothesis -- no live session needed to test one)",
                dump_dir,
            )

        # aec_delay_ms=None (the default) means auto-tune -- confirmed
        # live (2026-07-15) that a stale/wrong FIXED hint (measured
        # ~222ms vs a leftover 100ms) keeps WebRTC AEC3 from converging,
        # so the assistant's own voice leaks into the mic and trips the
        # barge-in overlap gate. _INITIAL_AEC_DELAY_MS is only the
        # starting guess fed to APM before the real estimate lands on
        # first playback -- set_delay() below replaces it immediately in
        # the auto-tune case, same as before this was a sentinel.
        #
        # CORRECTION 2026-07-20: an explicit aec_delay_ms is NOT
        # necessarily stale/wrong -- uat-acoustic-calibration/'s real
        # on-hardware delay sweeps found 247-309ms clearly outperforming
        # the ~222ms auto-estimate on this device pair (see
        # docs/DESIGN-echo-and-barge-in.md). Re-run
        # scripts/acoustic_calibration.py before assuming either value is
        # right; don't silently override a configured value here.
        _INITIAL_AEC_DELAY_MS = 100
        delay_explicit = config.audio.aec_delay_ms is not None
        # config.audio.aec_delay_ms's own `is not None` check (not the
        # delay_explicit bool derived from it) is what mypy can actually
        # narrow on -- a bool captured from an earlier statement doesn't
        # propagate that narrowing to a later expression.
        initial_delay_ms: int = (
            config.audio.aec_delay_ms
            if config.audio.aec_delay_ms is not None
            else _INITIAL_AEC_DELAY_MS
        )
        canceller = EchoCanceller(
            delay_ms=initial_delay_ms,
            dump=aec_dump,
            ns_enabled=config.audio.aec_ns,
            ns_level=config.audio.aec_ns_level,
            agc_enabled=config.audio.aec_agc,
            agc_mode=config.audio.aec_agc_mode,
        )
        delay_estimated = False

        def _feed_reference(block, sample_rate) -> None:  # type: ignore[no-untyped-def]
            nonlocal delay_estimated
            if incident_capture is not None:
                incident_capture.observe_reference(block, sample_rate)
            if not delay_estimated:
                out_lat = player.output_latency_s
                mic = mic_holder.get("mic")
                in_lat = getattr(mic, "input_latency_s", None)
                if out_lat is not None and in_lat is not None:
                    # +10ms for acoustics (a few meters) and framing slop.
                    estimate = int((float(out_lat) + float(in_lat)) * 1000) + 10
                    delay_estimated = True
                    if delay_explicit and estimate != canceller.delay_ms:
                        log.info(
                            "AEC delay: measured stream latencies suggest ~%dms "
                            "(out %.0fms + in %.0fms + 10ms); keeping configured %dms "
                            "-- consider updating aec_delay_ms or removing it to auto-tune",
                            estimate, float(out_lat) * 1000, float(in_lat) * 1000,
                            canceller.delay_ms,
                        )
                    elif not delay_explicit:
                        canceller.set_delay(estimate)
                        log.info(
                            "AEC delay auto-estimated: %dms (out %.0fms + in %.0fms + 10ms)",
                            estimate, float(out_lat) * 1000, float(in_lat) * 1000,
                        )
                        write_aec_estimate(
                            config_path, estimate, float(out_lat) * 1000, float(in_lat) * 1000
                        )
            canceller.feed_reverse(block, sample_rate)

        player.on_block_played = _feed_reference
        log.info(
            "acoustic echo cancellation ON (delay hint %dms%s)",
            initial_delay_ms,
            " explicit" if delay_explicit else ", will auto-estimate from stream latencies",
        )
    elif incident_capture is not None:
        player.on_block_played = incident_capture.observe_reference

    interrupt_axes = resolve_preset(config.interaction.interrupt_preset)
    monitor = BargeInMonitor(
        interrupt_axes.on_current_turn, config.interaction.barge_in_min_speech_ms
    )
    interject_queue = QueuedInterjection()
    if monitor.on_current_turn != "let-finish":
        if canceller is None:
            # Not refused outright -- headphones make it legitimate -- but
            # with open speakers and no AEC the assistant's own voice trips
            # the VAD and it interrupts itself. Loud, specific warning.
            log.warning(
                "interrupt_preset=%r (on_current_turn=%r) without "
                "audio.echo_cancellation: with open speakers the assistant "
                "will interrupt ITSELF. Only safe with headphones. See "
                "docs/DESIGN-echo-and-barge-in.md.",
                config.interaction.interrupt_preset, monitor.on_current_turn,
            )
        log.info(
            "barge-in ON (preset=%s: on_current_turn=%s, on_new_words=%s; "
            "after %dms of sustained speech)",
            config.interaction.interrupt_preset, monitor.on_current_turn,
            interrupt_axes.on_new_words, config.interaction.barge_in_min_speech_ms,
        )
    barge_in_pending = False
    # Updated after every response's AEC stats are read (in _mic_chunks,
    # below), consumed at the overlap-gate call site further down in this
    # same function -- see grace_s_for_last_response()'s own docstring.
    # Starts at the base grace: nothing's played yet to have a verdict on.
    next_overlap_grace_s = ECHO_GRACE_S
    tail_guard = EchoTailGuard() if canceller is not None else None

    listening_gate = ListeningGate(
        PauseListeningDetector(config.interaction.pause_listening_phrases),
        ResumeWordDetector(config.interaction.resume_word),
    )
    log.info(
        "say %r to pause listening (hard-stops in-flight work); say %r to resume",
        config.interaction.pause_listening_phrases[0],
        config.interaction.resume_word,
    )
    if listening_bridge is not None:
        listening_bridge.set_targets(
            listening_gate, player, tts, adapter, orchestrator,
            config.interaction.pause_resume_ack,
            tui_state=tui_state,
            resume_word=config.interaction.resume_word,
        )
    if safeword_bridge is not None:
        safeword_bridge.set_targets(orchestrator)
    if text_bridge is not None:
        text_bridge.set_targets(orchestrator, transcript_corrector, web_forwarder)

    async def _mic_chunks(mic: MicrophoneStream):  # type: ignore[no-untyped-def]
        nonlocal barge_in_pending, next_overlap_grace_s
        was_playing = False
        async for chunk in mic.stream():
            processed = canceller.process(chunk) if canceller is not None else chunk
            if incident_capture is not None:
                incident_capture.observe_mic(chunk, processed)
            if tui_state is not None:
                # Post-AEC (if on): the signal VAD/STT actually sees, not
                # the raw pre-cancellation mic. Decay-smoothed (see
                # ConversationTuiState.update_mic_level) per docs/UAT-
                # checklist.md [U7]'s flagged next step, now built rather
                # than left as raw per-chunk RMS. Speaker-side level is a
                # deliberately deferred candidate: it would need a
                # cross-thread write from AudioPlayer.on_block_played (the
                # playback THREAD, not this async loop), more care than
                # this same-thread mic update needs.
                import audio_devices as ad

                raw_db, _ = ad.level_meter(processed)
                tui_state.update_mic_level(raw_db)
            playing = player.is_playing()
            if canceller is not None and was_playing and not playing:
                # Response just finished: one stats line per response.
                # CRITICAL interpretation note (learned from a night of
                # perfectly-executed clean-window runs that looked like
                # failure): the reading is CEILING-LIMITED by how far the
                # echo rises above room ambience at the mic. Room noise
                # isn't in the reference and can't be cancelled, so
                # attenuation ~= ceiling means the canceller removed
                # essentially everything measurable -- success, not a
                # weak filter.
                attenuation = canceller.attenuation_db()
                ceiling = canceller.measurable_ceiling_db()
                verdict = interpret_aec_stats(attenuation, ceiling)
                log.info(
                    "AEC stats for last response: attenuation=%s of ~%s measurable  "
                    "delay=%dms  frames(reverse=%d, capture=%d)%s",
                    f"{attenuation:.1f}dB" if attenuation is not None else "n/a",
                    f"{ceiling:.1f}dB" if ceiling is not None else "?",
                    canceller.delay_ms, canceller.reverse_frames, canceller.capture_frames,
                    verdict,
                )
                if tui_state is not None:
                    tui_state.aec_verdict = verdict
                if canceller.dump is not None:
                    # AEC3's native frame size is a fixed 10ms (see
                    # convobox.audio.aec's module docstring) -- frame
                    # count * 0.01s is duration, no need to import the
                    # internal _FRAME/_AEC_RATE constants for this.
                    log.info(
                        "AEC dump progress: reference=%d frames (%.1fs)  "
                        "capture=%d frames (%.1fs)  dir=%s",
                        canceller.dump.reference_frames,
                        canceller.dump.reference_frames * 0.01,
                        canceller.dump.capture_frames,
                        canceller.dump.capture_frames * 0.01,
                        canceller.dump.directory,
                    )
                    if tui_state is not None:
                        tui_state.aec_dump_frames = canceller.dump.capture_frames
                new_grace = grace_s_for_last_response(attenuation, ceiling)
                if new_grace != next_overlap_grace_s:
                    log.info(
                        "overlap-gate grace window: %.2fs -> %.2fs for the next utterance "
                        "(last response's AEC verdict)",
                        next_overlap_grace_s, new_grace,
                    )
                next_overlap_grace_s = new_grace
                # Stage-2 echo handling (docs/DESIGN-echo-and-barge-in.md):
                # tell the tail guard how long the reverb/echo tail is
                # likely to linger, from THIS response's measured AEC
                # outcome. Only opens a tail when echo actually leaked
                # past AEC; a floor-limited (well-cancelled) or silent
                # response opens nothing extra, so genuine quick replies
                # aren't swallowed. delay_ms is the render->capture path
                # length AEC was told to expect -- a proxy for how far the
                # acoustic tail reaches.
                if tail_guard is not None:
                    tail_guard.set_echo_profile(
                        attenuation, ceiling, canceller.delay_ms / 1000, time.monotonic()
                    )
                canceller.reset_stats()
            was_playing = playing
            # in_speech reflects the segmenter's state as of the PREVIOUS
            # chunk (this one hasn't been fed yet) -- one chunk (~32ms) of
            # lag, irrelevant against the sustained-speech threshold.
            chunk_ms = 1000 * len(chunk) / config.audio.sample_rate
            # [G8] fix: gate BargeInMonitor on audibility, not thread
            # liveness. `playing` (is_playing()) goes True the instant the
            # playback thread starts, before the device is even opened --
            # `player.audible` (set via on_first_block_played) only goes
            # True once a real block has actually reached the speaker, so
            # sustained user speech during that TTS-synthesis-latency
            # window no longer reads as a barge-in against audio that was
            # never audible. Every OTHER use of `playing` above (the
            # AEC-stats edge detection, was_playing, the tail guard) keeps
            # thread-liveness semantics deliberately -- those care whether
            # a response is still in progress at all, not whether it's
            # currently audible.
            if monitor.observe(segmenter.in_speech, player.audible, chunk_ms):
                log.info("barge-in: sustained speech during playback -- stopping audio")
                if incident_capture is not None:
                    captured = incident_capture.trigger("barge-in", {
                        "vad_threshold": config.vad.threshold,
                        "barge_in_min_speech_ms": config.interaction.barge_in_min_speech_ms,
                        "interrupt_preset": config.interaction.interrupt_preset,
                        "aec_enabled": canceller is not None,
                    })
                    if captured is not None:
                        log.warning("incident audio capture writing to %s", captured)
                player.stop()
                tts.stop()
                if monitor.on_current_turn == "abort":
                    await adapter.send_hard_stop()
                barge_in_pending = True
                if tui_state is not None:
                    tui_state.barge_in_active = True
            yield processed

    # Spoken readiness cue: by this point STT has already absorbed any
    # GPU-fallback cost (LocalTranscriber's own construction-time warm-up)
    # and the backend/TTS/mic setup above is done, so this really does
    # mean "say something now, it'll be heard" -- not just "the process
    # didn't crash yet." Goes through the same tts/player path a normal
    # response would (echo-filter registration included, via
    # SpokenTextRecorder), so it can't be mistaken for a live barge-in
    # trigger and integrates with AEC's reference feed like any other
    # spoken turn.
    announcement = startup_announcement(_resolve_convobox_version())
    log.info("%s", announcement)
    await player.play_stream(tts.synthesize_stream(announcement), tts.sample_rate)

    log.info("listening (Ctrl+C to exit; %r hard-stops the agent)",
             config.safeword.hard_stop_phrases[0])

    # Heartbeat so a silently-busy backend (thinking, or grinding on a long
    # tool call) reads as "working", not "hung" -- the exact confusion a
    # philosophy.md write caused in live UAT. Named (not constructed inline)
    # so _dispatch_event above can close over the SAME instance and update
    # its current_activity from the real TOOL_CALL/TOOL_RESULT event stream
    # -- resolved at call time, so it's fine that this assignment textually
    # follows _dispatch_event's own definition (matches tui_state/
    # approval_gate, which _dispatch_event already closes over the same way).
    working_audio_cue = config.interaction.working_audio_cue
    repeat_s = 6.0 if working_audio_cue == "periodic" else 12.0
    indicator = WorkingIndicator(repeat_s=repeat_s)
    watchdog_task = asyncio.create_task(
        _working_watchdog(
            adapter, player, indicator, orchestrator, interject_queue,
            segmenter, listening_gate, tui_state, continue_gate, approval_gate,
            web_forwarder, config.vad.max_utterance_s,
            working_audio_cue,
        )
    )
    tui_render_task: asyncio.Task[None] | None = None
    # termios' own attribute-list type is platform-stub-conditional (POSIX
    # only) and this variable is only ever populated on POSIX -- Any
    # sidesteps fighting typeshed's win32/posix stub split rather than
    # asserting a precise type mypy can't agree on across platforms.
    tui_old_tty_settings: Any = None
    if tui_state is not None:
        # Same VT-mode-enable idiom as voice_tui.py/settings_tui.py --
        # os.system("") with a hardcoded empty-string literal has the
        # side effect of enabling ANSI/VT100 escape processing in legacy
        # Windows console hosts; it never executes a program.
        os.system("")  # nosec B605 B607  # noqa: ASYNC221 -- no process spawned, empty-string literal only
        sys.stdout.write("\x1b[?1049h\x1b[?25l")  # alt screen, hide cursor
        if sys.platform != "win32":
            # msvcrt.getwch() (used by _read_pending_key on Windows) already
            # bypasses the console's line-buffering/echo, so only POSIX
            # needs an explicit mode change -- without this, a scroll
            # keypress would sit unread until Enter, and would echo into
            # the alt-screen TUI instead of being consumed silently.
            import termios
            import tty

            fd = sys.stdin.fileno()
            tui_old_tty_settings = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        tui_render_task = asyncio.create_task(_tui_render_loop(tui_state))

    try:
        with MicrophoneStream(sample_rate=config.audio.sample_rate, device=device) as mic:
            mic_holder["mic"] = mic  # lets the AEC delay estimator read input latency
            async for utterance in segmenter.segment(_mic_chunks(mic)):
                result = await _transcribe_with_timeout(
                    transcriber, utterance, config.stt.transcribe_timeout_s
                )
                if result is None:
                    continue
                text = result.text
                is_hard_stop = safeword.check(text) is not None
                if is_hard_stop and incident_capture is not None:
                    captured = incident_capture.trigger("safeword", {
                        "vad_threshold": config.vad.threshold,
                        "transcript_duration_s": result.duration_s,
                        "stt_latency_ms": result.latency_ms,
                    })
                    if captured is not None:
                        log.warning("incident audio capture writing to %s", captured)
                barged_in, barge_in_pending = barge_in_pending, False
                if tui_state is not None:
                    tui_state.barge_in_active = False
                if text.strip():
                    # Every utterance ConvoBox actually heard, even ones
                    # later dropped by a gate below -- "what was heard"
                    # per the design doc's scope, and a real debugging aid
                    # ("did it hear me right") distinct from "what got
                    # forwarded." TUI and web now both get this the same
                    # way (live incident, 2026-08-05: a dropped utterance
                    # -- paused/not-the-resume-word, low-confidence, etc.
                    # -- showed in the TUI transcript pane but was
                    # invisible in the web UI, since forward_transcript()
                    # used to fire only much later, right before a
                    # SURVIVING utterance reached the backend). Sends the
                    # raw heard text, same as the TUI -- correction/
                    # barge-in-marking further down changes what's
                    # forwarded to the backend, not what was heard.
                    if tui_state is not None:
                        tui_state.add_turn("user", text)
                    if web_forwarder is not None:
                        web_forwarder.forward_transcript(text)

                # Safeword is checked on the raw transcript BEFORE any quality
                # gate or half-duplex drop: a hard stop must never be swallowed.
                if is_hard_stop:
                    # The SAME transcript can also contain the pause phrase
                    # (or, if already paused, the resume word) -- a long
                    # hallucinated run of repeated safewords realistically
                    # chains "stop listening" in too (docs/field-notes/
                    # 2026-08-12-safeword-and-pause-phrase-are-mutually-
                    # exclusive-within-one-utterance.md, live-caught). Pause
                    # state and hard-stop are orthogonal axes per
                    # ListeningGate's own docstring -- the hard stop still
                    # falls straight through unconditionally below (never
                    # swallowed or delayed), but that's no reason to also
                    # silently drop a pause/resume intent genuinely present
                    # in the same words. Only the STATE change is applied
                    # here (ListeningGate.observe() is a pure state machine
                    # with no side effects of its own) -- NOT the "pause"
                    # branch's own stop sequence below (redundant: the
                    # hard-stop path already stops everything) and NOT a
                    # `continue` (which would skip the hard-stop path
                    # entirely).
                    also_gate_action = listening_gate.observe(text)
                    if also_gate_action == "pause":
                        log.info(
                            "also paused listening (pause phrase matched in "
                            "the same utterance as the hard stop): %r", text,
                        )
                    elif also_gate_action == "resume":
                        log.info(
                            "also resumed listening (resume word matched in "
                            "the same utterance as the hard stop): %r", text,
                        )
                if not is_hard_stop:
                    # Echo-tail guard (stage-2 echo handling): if this
                    # utterance's audio landed inside the reverb/echo tail
                    # AFTER playback ended (and AEC left echo behind, per
                    # the guard's measured profile), it's our own voice
                    # bouncing off the walls -- suppress listening for it
                    # rather than forwarding it as user speech or letting
                    # it trip a fresh barge-in. The guard opens a tail only
                    # when echo actually leaked past AEC; a headset or
                    # well-cancelled response opens nothing extra, so real
                    # quick replies still get through.
                    if tail_guard is not None and tail_guard.observe(
                        player.is_playing(), time.monotonic()
                    ):
                        log.info(
                            "dropped (echo-tail guard, own voice still reverberating): %r",
                            text,
                        )
                        continue
                    # No-input (Google Conversation Design's term, see
                    # RecognitionErrorLadder's docstring): STT heard nothing
                    # recognizable at all. Checked before every other gate --
                    # empty text can't match a resume word/pause phrase/gate
                    # condition anyway, and previously flowed silently all
                    # the way to Orchestrator.handle_transcript's own empty
                    # guard with no log line at all. Now observable.
                    if not text.strip():
                        tier = error_ladder.observe_failure()
                        log.info(
                            "dropped (no input, STT heard nothing recognizable) "
                            "[ERROR-LADDER: tier %d]", tier,
                        )
                        continue
                    # Pause/resume gate runs before every other gate, same
                    # reasoning as the safeword: while paused, NOTHING except
                    # the resume word should reach the overlap/echo/confidence
                    # gates or the backend (docs/DESIGN-barge-in.md,
                    # "Pause/resume listening").
                    gate_action = listening_gate.observe(text)
                    if gate_action == "resume":
                        log.info("resumed listening (resume word matched): %r", text)
                        # P8 (docs/DESIGN-barge-in.md): opt-in earcon, off by
                        # default. Goes through the same AudioPlayer as TTS
                        # (and so also feeds the AEC reference), unconditional
                        # on tui_state since it's meant to be heard, not seen.
                        if config.interaction.pause_resume_ack == "tone":
                            player.play(generate_ack_tone("listening"), ACK_TONE_SAMPLE_RATE_HZ)
                        if tui_state is not None:
                            tui_state.add_turn("system", "resumed listening")
                        continue
                    if gate_action == "drop":
                        # Every other drop reason in this loop (no-input,
                        # low-confidence, overlap-gate, echo-tail-guard) logs
                        # at INFO with the actual text -- this one logged at
                        # DEBUG, invisible at the default log level. Live
                        # UAT, 2026-08-02: a stuck-paused session looked
                        # exactly like STT/CUDA had silently stopped
                        # (repeated "Processing audio"/"Detected language"
                        # with zero indication of what was heard or why it
                        # didn't match), when transcription was in fact
                        # still running throughout -- this log line was the
                        # only place that visibility was missing.
                        log.info("dropped (paused, not the resume word): %r", text)
                        continue
                    if gate_action == "pause":
                        player.stop()
                        tts.stop()
                        # Before the backend RPC below: a pending spoken summary
                        # must not start talking after the pause.
                        orchestrator.cancel_pending_speech()
                        # Captured BEFORE send_hard_stop() -- every
                        # adapter's own send_hard_stop() unconditionally
                        # clears is_busy() regardless of whether a tool
                        # call's underlying process actually stopped, so
                        # this is the only point that still reflects
                        # whether a real turn was interrupted. Used below
                        # for the "honesty fix" caveat (docs/KNOWN-ISSUES.md,
                        # "A hard-stop does not guarantee an in-flight tool
                        # call actually stops") -- same reasoning as
                        # Orchestrator.hard_stop()'s own was_busy capture,
                        # duplicated here since this branch predates that
                        # method and still runs its own copy of the same
                        # stop sequence.
                        was_busy = adapter.is_busy()
                        await adapter.send_hard_stop()
                        # Live UAT, 2026-07-31 (3 confirmed instances across two
                        # sessions): audio was heard 1-10+ seconds AFTER a pause
                        # was logged, with no resume in between. Root cause,
                        # confirmed in every adapter's own send_hard_stop()
                        # comments (e.g. claude_code.py: "the in-flight turn's
                        # own terminal result DOES still arrive"): hard-stop
                        # only resets the LOCAL busy counter -- it does not stop
                        # Orchestrator._consume_events() from reading and
                        # speaking whatever trailing TEXT event the backend
                        # still delivers for the turn that was already in
                        # flight when pause fired. _on_event() has no pause
                        # awareness at all, so that trailing event unconditionally
                        # spawned a fresh _speak_task. stop_event_loop() cancels
                        # both the in-flight _speak_task AND the event-consumption
                        # task itself, so nothing from the aborted turn can ever
                        # reach _on_event() -- Orchestrator.handle_transcript()
                        # already restarts a fresh subscription on the next real
                        # utterance (its own first line calls start_event_loop()),
                        # so this is safe to call on every pause, not just once.
                        await orchestrator.stop_event_loop()
                        # Safe to play now (not before): player.stop() at the
                        # top of this branch already joined the previous
                        # playback thread, so nothing else is touching
                        # AudioPlayer's stream. See the resume branch above
                        # for why this is unconditional on tui_state.
                        if config.interaction.pause_resume_ack == "tone":
                            player.play(generate_ack_tone("paused"), ACK_TONE_SAMPLE_RATE_HZ)
                        caveat = (
                            " (a tool call may still be finishing in the background)"
                            if was_busy
                            else ""
                        )
                        log.info(
                            "paused listening (matched %r) -- hard-stopped in-flight "
                            "work%s; say %r to resume",
                            text, caveat, config.interaction.resume_word,
                        )
                        if tui_state is not None:
                            tui_state.add_turn(
                                "system",
                                f"paused listening -- say {config.interaction.resume_word!r} "
                                f"to resume{caveat}",
                            )
                        continue
                    # gate_action == "pass" falls through to here, and can
                    # ONLY happen when is_paused was already False (see
                    # ListeningGate.observe()) -- e.g. the resume word
                    # spoken when there was nothing to resume. Logged at
                    # DEBUG specifically so a future investigation can tell
                    # "the pause phrase never registered, so this was never
                    # actually the resume path" apart from "the resume
                    # matcher failed on a real pause" (the "drop" branch
                    # above) directly from the log, instead of the
                    # after-the-fact code-tracing that was needed in
                    # docs/field-notes/2026-08-12-vad-freeze-exhaustive-
                    # batch-after-fixing-windows-enhancements-confound.md to
                    # reach the same conclusion.
                    log.debug("listening gate: pass (not paused): %r", text)
                    # High-stakes approval prompt. This is deliberately
                    # before response-tiering, overlap, and echo gates (the
                    # user may answer immediately after the prompt finishes,
                    # and that answer must not be mistaken for an echo or a
                    # low-stakes "continue" reply) AND before the glossary
                    # correction below, same reasoning as the safeword: a
                    # configured correction must never be able to manufacture
                    # or mangle a safety-critical approve/deny decision.
                    # "discuss" deliberately does NOT forward the utterance
                    # to the backend: neither adapter has a live channel to
                    # actually discuss a pending request on (Claude Code's
                    # own turn is blocked inside the hook for the whole
                    # wait -- see claude_code.py's module docstring; Codex's
                    # app-server connection could technically take other
                    # traffic, but forwarding a "discuss" utterance as a real
                    # turn is not-yet-built work) -- it just keeps the
                    # prompt open and stays pending. "explain" (JP,
                    # 2026-07-23) is the one exception with an actual spoken
                    # reply: the operator explicitly asked what they're
                    # approving, so the full detail (same as the TUI/log
                    # already show) gets read back via the same
                    # announce_after_delay path "Approval confirmed." uses,
                    # 0s delay since nothing is resuming here to self-barge-in
                    # on.
                    if approval_gate is not None and approval_gate.is_waiting:
                        approval_outcome = approval_gate.observe_transcript(
                            text,
                            time.monotonic(),
                            heard_cleanly=approval_utterance_heard_cleanly(
                                text,
                                result=result,
                                player=player,
                                echo_filter=echo_filter,
                                min_silence_ms=config.vad.min_silence_ms,
                                grace_s=next_overlap_grace_s,
                                hotwords=config.stt.hotwords,
                            ),
                        )
                        if approval_outcome == "ignored":
                            why = implausible_approval_reason(
                                text, result.duration_s, config.stt.hotwords
                            )
                            log.warning(
                                "approval phrase NOT accepted: %s -- request still pending; "
                                "wait a few seconds and say it again: %r",
                                why
                                or "heard while ConvoBox audio was playing or just after, "
                                "or it matches what ConvoBox just said",
                                text,
                            )
                            if tui_state is not None:
                                tui_state.add_turn(
                                    "system",
                                    "approval phrase ignored: heard during or just after "
                                    "audio, or it matches what was just said (it could be an "
                                    "echo). Wait a few seconds and say it again.",
                                )
                            continue
                        if approval_outcome == "explain":
                            explanation = approval_gate.pending_explanation or (
                                "No further detail is available for this request."
                            )
                            log.info(
                                "operator asked to explain the pending approval -- speaking: %r",
                                explanation,
                            )
                            orchestrator.announce_after_delay(explanation, 0.0)
                            continue
                        if approval_outcome == "discuss":
                            log.info(
                                "approval remains pending while the operator reviews/discusses: %r",
                                text,
                            )
                            continue
                        if approval_outcome in ("approve", "deny"):
                            approved = approval_outcome == "approve"
                            if await orchestrator.resolve_pending_approval(approved):
                                log.warning(
                                    "%s pending backend approval: %r",
                                    "approved" if approved else "declined", text,
                                )
                                # Web UI has no row-level view into a
                                # VOICE decision otherwise -- its own
                                # approval-actions row would stay
                                # clickable indefinitely. See
                                # WebEventForwarder.forward_approval_
                                # resolved's own docstring; live UAT
                                # gap, 2026-08-17.
                                if web_forwarder is not None:
                                    web_forwarder.forward_approval_resolved(approved)
                                if approved:
                                    # Delayed, not immediate: the resumed
                                    # turn starts running the tool call
                                    # right away, so speaking straight
                                    # over that moment risks a self-barge-in
                                    # on the announcement interrupting the
                                    # tool call itself, not just the
                                    # announcement (requested 2026-07-20).
                                    orchestrator.announce_after_delay(
                                        "Approval confirmed.", 2.0
                                    )
                                if tui_state is not None:
                                    tui_state.warning = None
                            else:
                                # Fail closed: the gate has consumed the
                                # phrase, but the backend did not have the
                                # expected request any more. Re-open the
                                # prompt instead of treating this as approval.
                                approval_gate.start_waiting(time.monotonic())
                                log.error(
                                    "could not deliver approval decision to the backend; "
                                    "request remains blocked"
                                )
                            continue
                    # The glossary is intentionally downstream of every
                    # safety-critical raw-transcript check above.  A configured
                    # correction can improve an ordinary command such as a
                    # project name, but it can never manufacture a hard stop,
                    # wake/pause action, or approval decision.
                    corrected_text = transcript_corrector.correct(text)
                    if corrected_text != text:
                        log.info(
                            "corrected transcript before command routing: %r -> %r",
                            text,
                            corrected_text,
                        )
                        text = corrected_text
                    # Response-tiering continue-prompt (docs/DESIGN-0.3.0-
                    # interaction-and-safety.md, Phase 2). Checked here, same
                    # reasoning as barge-in below: an utterance answering the
                    # prompt arrives right after the response finished
                    # speaking, exactly the window the overlap gate would
                    # otherwise flag as suspiciously-close-to-playback -- so
                    # continue/decline bypass it here, same as a real
                    # barge-in does. A non-matching reply ("pass") is NOT
                    # bypassed: it falls through to the normal gates below,
                    # since we don't know yet whether it's genuine new
                    # speech or residual echo.
                    if continue_gate.is_waiting:
                        outcome = continue_gate.observe_transcript(text)
                        if outcome == "continue":
                            log.info("continuing tiered response: %r", text)
                            await orchestrator.speak_more()
                            continue
                        if outcome == "decline":
                            log.info("declined more detail: %r", text)
                            continue
                    # A barge-in utterance overlapped playback BY DEFINITION --
                    # that's the user exercising their right to interrupt, not
                    # echo -- so the overlap gate steps aside for it. The
                    # spoken-text echo check below still applies: if what
                    # "interrupted" us matches our own words, it was self-echo
                    # that tripped the barge-in (AEC not converged / headphones
                    # assumption violated) and must not be forwarded.
                    if not barged_in and (
                        player.is_playing()
                        or utterance_overlapped_playback(
                            now=time.monotonic(),
                            duration_s=result.duration_s,
                            stt_latency_ms=result.latency_ms,
                            min_silence_ms=config.vad.min_silence_ms,
                            playback_ended_at=player.playback_ended_at,
                            grace_s=next_overlap_grace_s,
                        )
                    ):
                        # Reports the REAL canceller state, not a hardcoded
                        # "no echo cancellation" -- UAT needs to know whether
                        # AEC was actually in the path when an echo leaked.
                        aec_state = "echo-cancellation active" if canceller is not None else "no echo cancellation"
                        log.info(
                            "dropped (overlap gate, %s): %r %s",
                            aec_state,
                            text,
                            _echo_match_suffix(text, last_spoken_response.text),
                        )
                        continue
                    if echo_filter.is_echo(text):
                        if barged_in:
                            if incident_capture is not None:
                                incident_capture.trigger("self-barge-in", {
                                    "gate": "spoken-echo-filter",
                                    "token_overlap": token_overlap_ratio(text, last_spoken_response.text),
                                })
                            log.warning(
                                "dropped (spoken-echo filter, barge-in was our own echo): %r %s",
                                text,
                                _echo_match_suffix(text, last_spoken_response.text),
                            )
                        else:
                            log.info(
                                "dropped (spoken-echo filter, matches ConvoBox's own recent speech): %r %s",
                                text,
                                _echo_match_suffix(text, last_spoken_response.text),
                            )
                        continue
                    if barged_in and is_backchannel(text):
                        # Playback already stopped (BargeInMonitor decided
                        # from audio timing alone, before STT could know
                        # content) -- but a bare "mm-hmm"/"okay" was never a
                        # bid to redirect the conversation, so it must not be
                        # forwarded as if it were one.
                        log.info(
                            "dropped (backchannel, not a real interrupt attempt): %r", text
                        )
                        continue
                    if result.language_probability < config.stt.min_language_probability:
                        tier = error_ladder.observe_failure()
                        log.info(
                            "dropped low-confidence transcript=%r lang=%s (%.2f < %.2f) "
                            "[ERROR-LADDER: tier %d]",
                            text, result.language,
                            result.language_probability, config.stt.min_language_probability,
                            tier,
                        )
                        continue

                # Reached only once STT has cleared both no-input and
                # no-match (or the safeword matched, an even stronger
                # signal STT worked) -- resets the consecutive-failure
                # streak regardless of what a later gate (overlap/echo/
                # backchannel/queue) does with this utterance, since those
                # all imply recognition already succeeded.
                error_ladder.reset()
                log.info(
                    "transcript=%r lang=%s (%.2f) dec=%.2f busy=%s%s%s%s",
                    text, result.language, result.language_probability,
                    math.exp(result.avg_logprob), adapter.is_busy(),
                    "  [HARD STOP]" if is_hard_stop else "",
                    "  [BARGE-IN]" if barged_in and not is_hard_stop else "",
                    # was_forced reflects THIS utterance (set immediately
                    # before the yield we just consumed -- see
                    # UtteranceSegmenter.was_forced's own docstring for the
                    # batching caveat, not a practical concern for live mic
                    # chunks). vad.max_utterance_s is None by default, so
                    # this never fires unless a user opts in -- purely
                    # informational, see docs/UAT-checklist.md [V5].
                    "  [FORCED: cut at max_utterance_s, still your turn]"
                    if segmenter.was_forced else "",
                )
                if segmenter.was_forced and tui_state is not None:
                    # Otherwise purely a log-line signal (docs/UAT-checklist.md
                    # [V5]) -- easy to read as ConvoBox just stopped listening
                    # to you mid-sentence rather than a deliberate, resumable
                    # cutoff.
                    tui_state.add_turn("system", "cut off at the time limit -- still your turn")
                if barged_in and not is_hard_stop:
                    # The backend believes its whole response was delivered; it
                    # wasn't. The marker is our version of realtime APIs'
                    # history truncation (docs: "the truncation problem").
                    marked_text = BARGE_IN_MARKER + text
                    # Axis 2 (docs/DESIGN-barge-in.md's grid, "what happens to
                    # the user's NEW words") -- BargeInMonitor already decided
                    # Axis 1 (audio stopped/turn aborted, above); this decides
                    # whether the words that interrupted it get delivered now,
                    # held for later, or discarded.
                    if interrupt_axes.on_new_words == "drop":
                        log.info(
                            "dropped (on_new_words=drop, preset=%s): %r",
                            config.interaction.interrupt_preset, text,
                        )
                        continue
                    if interrupt_axes.on_new_words == "queue":
                        interject_queue.offer(marked_text)
                        log.info(
                            "queued (on_new_words=queue, preset=%s) for delivery "
                            "once the current turn is fully idle: %r",
                            config.interaction.interrupt_preset, text,
                        )
                        continue
                    text = marked_text
                if tui_state is not None and not is_hard_stop:
                    # A new response is about to start -- the full-detail
                    # pane shows "the current response," not a running log
                    # (that's the transcript pane's job), so clear it here
                    # rather than on every heard utterance above (a
                    # gate-dropped utterance never produces a new response;
                    # clearing there would blank the pane for nothing). Only
                    # reached for the non-barged-in path and the barged-in
                    # "now" path above -- "drop"/"queue" both `continue`
                    # before this point, correctly: neither delivers a fresh
                    # response right now.
                    tui_state.full_detail = ""
                # web_forwarder.forward_transcript() already ran earlier
                # (unconditionally, on the raw heard text) alongside
                # tui_state.add_turn() above -- not repeated here, which
                # would otherwise double up an already-forwarded
                # utterance in the web history/SSE feed.
                try:
                    await orchestrator.handle_transcript(text)
                except Exception as exc:  # noqa: BLE001
                    # A single utterance failing to reach the backend (timeout,
                    # dropped connection, HTTP error) must NOT kill the whole
                    # voice session -- log it and keep listening so the user can
                    # just say it again. Observed live: an interject to a busy
                    # opencode timed out and the unhandled httpx.ReadTimeout
                    # crashed the app mid-conversation.
                    log.error(
                        "couldn't deliver to the backend (%s: %s) -- still "
                        "listening, say it again to retry",
                        type(exc).__name__, exc,
                    )
    finally:
        # Restore the terminal FIRST (even on an exception mid-loop) so
        # any log lines the rest of this block produces are visible on
        # the normal screen, not lost inside a still-active alt-screen.
        if tui_render_task is not None:
            tui_render_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await tui_render_task
            if tui_old_tty_settings is not None:
                import termios

                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, tui_old_tty_settings)
            sys.stdout.write("\x1b[?25h\x1b[?1049l")  # restore cursor + main screen
            sys.stdout.flush()
        # AEC dump: finalize the WAV headers and log an after-action
        # summary. Runs even on a mid-session exception/Ctrl+C -- an
        # unclosed wave.Wave_write leaves the RIFF header's size fields
        # wrong, making the file unplayable, so this must not be skipped.
        if canceller is not None and canceller.dump is not None:
            summary = canceller.dump.close()
            log.info(
                "AEC dump closed -- %s: reference %.1fs (%d frames), "
                "capture %.1fs (%d frames), session %.1fs. Replay these "
                "offline against any hypothesis -- see "
                "docs/DESIGN-echo-and-barge-in.md.",
                summary["directory"], summary["reference_s"], summary["reference_frames"],
                summary["capture_s"], summary["capture_frames"], summary["duration_s"],
            )
        if incident_capture is not None:
            incident_capture.close()
        # Close the backend transport (subprocess pipes / HTTP client)
        # while the loop is still alive, so shutdown is quiet instead of
        # spraying 'Event loop is closed' tracebacks. Runs on Ctrl+C too
        # (KeyboardInterrupt cancels this task, triggering the finally).
        watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog_task
        await orchestrator.stop_event_loop()
        await adapter.aclose()
        # Cancel the web-server-exit watchdog BEFORE _stop_web_server's own
        # deliberate shutdown below -- otherwise that shutdown would also
        # complete web_server_task, and the watchdog would try to cancel
        # main_task a second time (main_task is this exact coroutine, mid-
        # finally at that point; harmless since Task.cancel() on a task
        # that's already finishing is a no-op, but needless).
        if web_server_watchdog is not None:
            web_server_watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await web_server_watchdog
        # Let every open SSE connection (browser tabs on the live events
        # stream) end itself cleanly before should_exit -- otherwise
        # uvicorn has to force-cancel them mid-flight, which it logs as a
        # noisy (if harmless) "Exception in ASGI application" on every
        # quit. See EventBroadcaster.close_all()'s own docstring.
        if web_broadcaster is not None:
            await web_broadcaster.close_all()
        await _stop_web_server(web_server, web_server_task)
        # aclose() above already closes stdin/terminates/awaits the
        # subprocess, but on Windows ProactorEventLoop, closing a pipe
        # transport schedules the actual OS-handle teardown via
        # call_soon() rather than doing it inline -- asyncio.run() (our
        # caller, main()) tears the loop down immediately once this
        # coroutine returns, before that callback gets a turn to run.
        # The transport object survives (unclosed) until a later GC
        # pass finds it, by which point the loop and pipe are both gone
        # -- "Exception ignored in: ...__del__ ... ValueError: I/O
        # operation on closed pipe" (live-confirmed, 2026-07-20 UAT
        # session, codex backend). One more tick of the loop here is
        # enough for those scheduled callbacks to actually run before
        # shutdown, same practical mitigation used elsewhere for this
        # well-known CPython/Windows asyncio subprocess-transport
        # shutdown-ordering gap.
        await asyncio.sleep(0.1)
        instance_lock.close()


async def _drain_until_idle(adapter, timeout_s: float) -> None:  # type: ignore[no-untyped-def]
    """Wait until the backend finishes responding (or the timeout passes)."""
    for _ in range(int(timeout_s * 4)):
        await asyncio.sleep(0.25)
        if not adapter.is_busy():
            # One extra beat so a trailing TEXT event's TTS task gets started.
            await asyncio.sleep(0.5)
            return
    log.warning("backend still busy after %.0fs; giving up the wait", timeout_s)


async def _deny_pending_approval_before_text_exit(  # type: ignore[no-untyped-def]
    orchestrator, approval_gate, web_forwarder=None,
) -> None:
    """`--text` mode's own exit-path safety net: deny any still-pending
    backend approval before disconnecting.

    `--text` mode never runs `_working_watchdog` (constructed in the mic-
    loop setup path only, well after `--text` mode's own early `return`),
    so `approval_gate`'s own `observe_timeout()` is never ticked. Left
    alone, a pending approval just sits open until `_drain_until_idle`'s
    unrelated generic busy-timeout above gives up, and this exit path used
    to fall through to `adapter.aclose()` without ever sending an explicit
    decline -- see docs/KNOWN-ISSUES.md's "--text mode + permission_mode:
    approve abandons a pending approval instead of denying it" (diagnosed
    2026-08-11, fixed here). Deny outright instead, matching the mic
    loop's own "silence is never consent" invariant (ApprovalPromptGate's
    own docstring) -- there is no more waiting to do, `--text` mode is
    exiting regardless of the outcome.
    """
    if approval_gate is None or not approval_gate.is_waiting:
        return
    if await orchestrator.resolve_pending_approval(False):
        log.warning(
            "declined pending backend approval before --text mode exit "
            "(no reply channel left to wait on)"
        )
        if web_forwarder is not None:
            web_forwarder.forward_approval_resolved(False)
    else:
        log.error(
            "--text mode exit found a pending approval wait but no "
            "backend request could be declined"
        )
    approval_gate.cancel_wait()


async def _stop_web_server(server: object | None, task: asyncio.Task[None] | None) -> None:
    """Shut down the web UI's uvicorn server (if one was started), used from
    every exit path (--text mode's early return, the mic loop's `finally`).
    Setting should_exit=True is uvicorn's own documented graceful-shutdown
    signal -- server.serve()'s own loop notices it and returns on its next
    iteration, which is what task then awaits."""
    if server is None:
        return
    server.should_exit = True  # type: ignore[attr-defined]
    if task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _print_clean_exit_note(web_active: bool) -> None:
    """Reassures the operator a quit/Ctrl+C actually succeeded, printed
    straight to the console (NOT via `log.info` -- --tui mode redirects
    the `logging` module's output to a file, which would bury this
    exactly where it's least useful: right where uvicorn's own shutdown
    noise, described below, actually appears).

    Only relevant when --web was active: uvicorn.Server.serve()'s own
    internal lifespan-handling task can still log a raw CancelledError
    traceback when torn down via should_exit=True (the mechanism this
    file has to drive it with, since it also needs to own SIGINT itself
    -- see _install_web_sigint_override's docstring) rather than uvicorn's
    own normal signal-triggered shutdown path. Confirmed live, 2026-07-29:
    this is now MUCH smaller than before EventBroadcaster.close_all()
    (which eliminated the noisier, more common case -- an open browser
    tab's SSE connection), but this specific remaining one appears to be
    an inherent characteristic of driving uvicorn's shutdown from outside
    its own signal-handling flow, not something fixable without real
    uvicorn-internals surgery. See docs/KNOWN-ISSUES.md.
    """
    if web_active:
        print(
            "ConvoBox exited cleanly. (A short 'CancelledError' traceback from "
            "uvicorn's own internal lifespan task just above, if you saw one, is "
            "known-harmless shutdown noise -- not a crash. See docs/KNOWN-ISSUES.md.)",
            file=sys.stderr,
            flush=True,
        )


def _restore_default_sigint_handler() -> None:
    """Force SIGINT back to Python's normal KeyboardInterrupt-raising
    handler, unconditionally. POSIX-only -- see _self_signal_interrupt()'s
    own POSIX/Windows split for why.

    Root cause of the 2026-08-18 live-voice finding (kill_phrase's own
    "ends this session" claim not holding, docs/field-notes/2026-08-18-
    kill-phrase-live-voice-test-finds-two-real-gaps.md): when a POSIX
    shell launches a command as a background job (`&`, which is how this
    project's own scripted TTS-to-mic test sessions run it -- see
    docs/field-notes/2026-08-15-vad-mic-freeze-live-reproduced-on-macos.
    md), it sets SIGINT's disposition to SIG_IGN for that child BEFORE
    exec'ing it, so a real terminal Ctrl+C (which only reaches the
    terminal's foreground process group anyway) can't kill a background
    job by accident. SIG_IGN survives exec, and CPython's own startup
    deliberately leaves an inherited SIG_IGN alone rather than overriding
    it -- confirmed live via `signal.getsignal(signal.SIGINT)`:
    <default_int_handler> when run interactively, <Handlers.SIG_IGN> when
    run as `cmd &`, with no nohup involved at all. With SIGINT ignored,
    _self_signal_interrupt()'s `os.kill(os.getpid(), SIGINT)` (the
    kill_phrase/Quit-button/Windows-Ctrl+C-workaround exit path) is a true
    no-op: no exception, no log line, the process and its mic loop simply
    keep running. Since this project deliberately runs backgrounded/
    detached for real UAT sessions and may be launched the same way by
    real users (a process manager, `&`, systemd-style supervision), the
    self-signal exit path must work in that mode too -- restoring the
    default handler here makes it so, and does not change real-terminal
    Ctrl+C behavior at all (that was already gated on being the
    terminal's foreground process group, independent of this).
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)


def main() -> None:
    use_utf8_console()
    if sys.platform != "win32":
        _restore_default_sigint_handler()
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--version", action="version", version=f"convobox {_resolve_convobox_version()}"
    )
    parser.add_argument("--config", default=None, help="path to a convobox.yaml config file")
    parser.add_argument(
        "--permission-mode", default=None,
        choices=("plan", "approve", "permissive"),
        help="how much the coding agent may do; overrides backend.permission_mode. "
        "plan=read-only (safe); approve=writes require voice approval (claude-code only; codex refuses it); "
        "permissive=writes without asking. See docs/DESIGN-backend-sandboxing.md.",
    )
    parser.add_argument(
        "--capture-incidents", nargs="?", const="", default=None, metavar="DIR",
        help=(
            "opt-in bounded diagnostic audio capture: retain a short in-memory pre-roll, "
            "then write mic raw/processed and playback reference WAVs only after a barge-in "
            "or safeword (default directory .incident-captures/)"
        ),
    )
    parser.add_argument(
        "--capture-before-s", type=float, default=5.0,
        help="--capture-incidents: in-memory audio retained before a trigger (default 5)",
    )
    parser.add_argument(
        "--capture-after-s", type=float, default=10.0,
        help="--capture-incidents: audio written after a trigger (default 10)",
    )
    parser.add_argument("--device", default=None, help="input device name or index")
    parser.add_argument(
        "-d", "--working-dir", default=None,
        help="directory the spawned coding agent (codex/claude-code) runs and "
        "edits files in; overrides backend.working_dir. Use an isolated "
        "workspace so the agent cannot modify ConvoBox's own source. No effect "
        "on the opencode backend (set by where `opencode serve` was launched).",
    )
    parser.add_argument(
        "--text", default=None,
        help="send this single utterance instead of listening on the mic",
    )
    parser.add_argument(
        "--mute", action="store_true",
        help="synthesize TTS but do not play it (scripted validation)",
    )
    parser.add_argument(
        "--timeout", type=float, default=120.0,
        help="--text mode: max seconds to wait for the backend response",
    )
    parser.add_argument(
        "--tui", action="store_true",
        help=(
            "full-screen live conversation view (transcript, full response "
            "text, barge-in/warning status) instead of scrolling log lines. "
            "Only affects the mic loop, not --text mode. Log output moves to "
            f"{_TUI_LOG_FILE} -- interleaving ordinary log lines with the "
            "alt-screen redraw would garble the display."
        ),
    )
    parser.add_argument(
        "--web", action="store_true",
        help=(
            "start the local web UI server alongside this session; overrides "
            "web.enabled. See docs/WEB-UI-ARCHITECTURE.md. Requires the "
            "'web' extra (`uv sync --extra web`). Bind address/port/history "
            "settings still come from convobox.yaml's web.* fields."
        ),
    )
    parser.add_argument(
        "--no-browser", action="store_true",
        help=(
            "with --web, don't automatically open the printed URL in the "
            "default browser (JP, 2026-09-02: opt-in default is to open it). "
            "Useful when running headless/over SSH, or launching from a "
            "script that manages its own browser tab."
        ),
    )
    parser.add_argument(
        "--aec-dump", nargs="?", const="", default=None, metavar="DIR",
        help=(
            "record the real AEC reference/mic streams to WAV for offline "
            "replay (reference.wav, mic-raw.wav, mic-processed.wav under a "
            "timestamped subdirectory of DIR, default .aec-dumps/). Requires "
            "audio.echo_cancellation on. See docs/DESIGN-echo-and-barge-in.md "
            "-> 'Capturing a live incident for offline analysis'."
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    log_level = logging.DEBUG if args.verbose else logging.INFO
    if args.tui and args.text is None:
        # The log now lives under the user-data directory (see
        # convobox.paths), which may not exist yet on a fresh install --
        # logging.basicConfig(filename=...) raises FileNotFoundError if
        # its parent doesn't exist, unlike the old CWD-relative default,
        # which was always writable (CWD always exists).
        default_log_path().parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s %(levelname)s %(message)s",
            filename=_TUI_LOG_FILE,
        )
        print(f"--tui: log output redirected to {_TUI_LOG_FILE}", flush=True)
    else:
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s %(levelname)s %(message)s",
        )
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        log.info("exiting")
        _print_clean_exit_note(args.web)
    except asyncio.CancelledError:
        # _cancel_main_on_web_server_exit's main_task.cancel() (--web's
        # workaround for uvicorn stealing SIGINT, see that function's
        # docstring) surfaces here the same way a real KeyboardInterrupt
        # would from asyncio.run() -- same quiet exit, not a crash.
        log.info("exiting")
        _print_clean_exit_note(args.web)


if __name__ == "__main__":
    main()
