"""Wake phrase gate: Pipecat's documented WakePhraseUserTurnStartStrategy, plus programmatic wake.

`wake()` and `keep_awake()` are ours: the strategy has no public way to wake from code, so they call
its private `_transition_to_awake` / `_refresh_timeout`, and `hold` overrides `_transition_to_idle`
(all pinned by tests against Pipecat 1.16). `manual` (push-to-talk) narrows awake to the wake phrase.
"""

import asyncio

from loguru import logger

from pipecat.adapters.schemas.direct_function import tool_options
from pipecat.frames.frames import BotSpeakingFrame, FunctionCallResultProperties, TranscriptionFrame
from pipecat.turns.user_start import WakePhraseUserTurnStartStrategy
from pipecat.turns.types import ProcessFrameResult
from pipecat.turns.user_start.base_user_turn_start_strategy import BaseUserTurnStartStrategy
from pipecat.turns.user_start.wake_phrase_user_turn_start_strategy import _WakeState


class ProgrammaticWake(WakePhraseUserTurnStartStrategy):
    def __init__(self, *, hold=lambda: False, manual=lambda: False, **kwargs):
        super().__init__(**kwargs)
        self._hold = hold  # while it returns True (a question waits for an answer), never fall asleep
        # While it returns True (after a push-to-talk turn, ptt.py), awake listens only for the wake phrase:
        # background sound can neither interrupt the answer nor start a turn.
        self._manual = manual
        self._turn_open = False  # a user turn is running: everything said belongs to it, manual or not
        self._early_wake = None
        self._dismissing = None  # a timer while a dismissal waits for the goodbye line (#32)

    async def setup(self, setup):
        await super().setup(setup)
        if self._early_wake is not None:
            reason, self._early_wake = self._early_wake, None
            self.wake(reason)

    async def handle_user_turn_started(self):
        self._turn_open = True
        await super().handle_user_turn_started()

    async def handle_user_turn_stopped(self):
        self._turn_open = False
        await super().handle_user_turn_stopped()

    async def process_frame(self, frame):
        if self._turn_open or not (self.awake and self._manual()):
            return await super().process_frame(frame)
        await BaseUserTurnStartStrategy.process_frame(self, frame)
        if isinstance(frame, BotSpeakingFrame):
            self._refresh_timeout()  # stay shown while the answer plays
        elif isinstance(frame, TranscriptionFrame):
            if self._check_wake_phrase(frame.text):  # its name: a normal turn again (ptt clears manual)
                await self.report_user_turn_started()
            else:
                await self.trigger_reset_aggregation()  # not for Nova
        return ProcessFrameResult.STOP

    def _transition_to_idle(self):
        if not self._hold():
            super()._transition_to_idle()

    @property
    def awake(self) -> bool:
        return self.state == _WakeState.AWAKE

    def wake(self, reason: str = "question") -> None:
        """Wake without the phrase (for example to hear the reply to a Claude question)."""
        if reason == "reply" and self._dismissing:
            return  # the goodbye line itself: stay dismissed
        if reason == "talk":
            self._cancel_dismiss()  # the user pressed to say more: the goodbye no longer puts Nova to sleep
        if self._timeout_task is None:  # not set up yet (a reconnect with a question open)
            self._early_wake = reason
        elif not self.awake:
            self._transition_to_awake(reason)

    def sleep(self) -> None:
        """Stop listening now, even while a question waits (the user hid the orb)."""
        if self.awake:
            super()._transition_to_idle()

    def keep_awake(self) -> None:
        """Restart the awake window, e.g. when the bot finishes speaking, so the user can reply."""
        if self.awake:
            self._refresh_timeout()

    def dismiss(self, grace: float = 5.0) -> None:
        """The user said stop: sleep when the goodbye line ends, or after `grace` if none comes."""
        self._cancel_dismiss()
        self._dismissing = asyncio.get_running_loop().call_later(grace, self._finish_dismiss)

    def assistant_turn_done(self) -> None:
        """The assistant finished speaking: sleep if dismissed, otherwise give the user time to reply."""
        if self._dismissing:
            self._finish_dismiss()
        else:
            self.keep_awake()

    def _finish_dismiss(self):
        self._cancel_dismiss()
        self.sleep()

    def _cancel_dismiss(self):
        if self._dismissing:
            self._dismissing.cancel()
            self._dismissing = None


def make_wake(phrases, timeout, send, hold=lambda: False, manual=lambda: False) -> ProgrammaticWake:
    w = ProgrammaticWake(phrases=phrases, timeout=timeout, hold=hold, manual=manual)

    @w.event_handler("on_wake_phrase_detected")
    async def _woke(strategy, phrase):
        logger.info(f"awake ({phrase})")  # markers only: never what was said
        await send({"type": "wake", "reason": "question" if phrase == "question" else "phrase"})

    @w.event_handler("on_wake_phrase_timeout")
    async def _slept(strategy):
        logger.info("asleep")
        await send({"type": "sleep"})

    return w


def make_dismiss(wake: ProgrammaticWake):
    @tool_options(cancel_on_interruption=False)
    async def dismiss(params):
        """End the conversation and hide whenever the user signals they are done for now, in any words:
        bye, goodbye, stop, stop for now, that's all, go away.
        First say one short goodbye line. Running errands keep running; this never stops one."""
        wake.dismiss()
        await params.result_callback({"status": "dismissed"},
                                     properties=FunctionCallResultProperties(run_llm=False))
    return dismiss


def handle_client_message(wake: ProgrammaticWake, msg) -> None:
    """The desktop app sends "wake" / "sleep" when the user shows or hides the orb by hand."""
    if msg.type == "wake":
        wake.wake("shown")
    elif msg.type == "sleep":
        wake.sleep()
