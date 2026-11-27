import asyncio
import json
import logging
import os
import textwrap

from dotenv import load_dotenv
from google.genai import types as genai_types
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    ConversationItemAddedEvent,
    ErrorEvent,
    JobContext,
    RunContext,
    STTContextOptions,
    TurnHandlingOptions,
    cli,
    function_tool,
    inference,
    llm,
    room_io,
    tts,
)
from livekit.plugins import ai_coustics, elevenlabs, google

import alerts
import idle
import people
import ttscache
from calllog import CallLog, transcript_from_history
from dataset import Dataset, Target
from hours import office_status
from rules import Outcome, resolve, rule_index
from speech import speakable
from store import load_dataset
from transfer import end_room, hang_up, transfer_call

logger = logging.getLogger("agent")

load_dotenv(".env.local")

# Models are switchable by environment variable while we tune latency and voice. With a
# GOOGLE_API_KEY (the client's own account) the LLM and voice run on it; without one they fall
# back to LiveKit Inference so local development still works.
# gemini-3.8-flash took 4 to 6 s to its first token on our prompt; 3.5-flash with minimal thinking
# took about 2 s (benchmarked 2026-11-16).
LLM_MODEL = os.environ.get("MVCAP_LLM", "gemini-3.5-flash")
LLM_THINKING = os.environ.get("MVCAP_LLM_THINKING", "MINIMAL")  # empty = model default
# Gemini rejects request deadlines under 10 s; past this the Inference model answers instead.
LLM_ATTEMPT_TIMEOUT_SECONDS = 10.0
# The helper that picks up names and terms during a call for the speech recogniser. Left alone, the SDK runs
# it on LiveKit's Gemma model (billed by LiveKit); this runs it on the client's own Gemini key instead.
KEYTERM_LLM = os.environ.get("MVCAP_KEYTERM_LLM", "gemini-3.5-flash-lite")
STT_MODEL = os.environ.get("MVCAP_STT", "assemblyai/universal-3-6-pro")
# Primary voice: ElevenLabs on the client's account (about 0.2 s to first audio against about
# 1 s for Gemini, benchmarked 2026-11-17). Erinome is the fallback and the voice without Eleven keys.
ELEVEN_MODEL = os.environ.get("MVCAP_ELEVEN_MODEL", "eleven_flash_v2_5")
TTS_MODEL = os.environ.get("MVCAP_TTS", "gemini-3.8-flash-tts")
TTS_VOICE = os.environ.get("MVCAP_TTS_VOICE", "Erinome")  # chosen by the client
TTS_STYLE = (
    "Speak in a warm, friendly voice at a natural, conversational pace, like a kind receptionist. "
    "Say exactly the given words and add nothing."
)
INFERENCE_LLM = "google/gemini-3.5-flash"
INFERENCE_TTS = "fishaudio/s2.1-pro"
INFERENCE_VOICE = "fa4c9eb3dccc4806b382b40d61c6b10a"


def build_llm():
    if not os.environ.get("GOOGLE_API_KEY"):
        return inference.LLM(model=INFERENCE_LLM)
    thinking = (
        genai_types.ThinkingConfig(thinking_level=LLM_THINKING)
        if LLM_THINKING
        else None
    )
    primary = google.LLM(
        model=LLM_MODEL,
        **({"thinking_config": thinking} if thinking else {}),
    )
    alerts.watch(primary, "gemini", "the AI model", alerts.gemini_probe(LLM_MODEL))
    # The client's Gemini key can time out or run out of credit mid-call; fall back to Inference.
    return llm.FallbackAdapter(
        [primary, inference.LLM(model=INFERENCE_LLM)],
        attempt_timeout=LLM_ATTEMPT_TIMEOUT_SECONDS,
    )


def build_keyterm_llm():
    """The model for keyterm detection: Flash Lite on the client's Gemini key, or None (the SDK's own
    default) when there is no key, as in local development."""
    if not os.environ.get("GOOGLE_API_KEY"):
        return None
    detector = google.LLM(model=KEYTERM_LLM)
    alerts.watch(
        detector, "gemini", "the keyword helper", alerts.gemini_probe(KEYTERM_LLM)
    )
    return detector


def build_tts():
    """The voice, with fallbacks: ElevenLabs, then Gemini, then LiveKit Inference.

    Each can run out (ElevenLabs credits, Gemini's daily request limit) in the middle of the day, and
    on 2026-11-23 both did, which left every call silent. LiveKit Inference needs no key of our own,
    so it is always the last voice and a caller is never left with no voice at all."""
    voices = []
    if os.environ.get("ELEVEN_API_KEY") and os.environ.get("ELEVEN_VOICE_ID"):
        voice = elevenlabs.TTS(
            voice_id=os.environ["ELEVEN_VOICE_ID"], model=ELEVEN_MODEL
        )
        alerts.watch(
            voice,
            "elevenlabs",
            "the voice",
            alerts.elevenlabs_probe(os.environ["ELEVEN_VOICE_ID"], ELEVEN_MODEL),
        )
        voices.append(voice)
    if os.environ.get("GOOGLE_API_KEY"):
        backup = google.beta.GeminiTTS(
            model=TTS_MODEL, voice_name=TTS_VOICE, instructions=TTS_STYLE
        )
        alerts.watch(
            backup, "gemini", "the backup voice", alerts.gemini_probe(LLM_MODEL)
        )
        voices.append(backup)
    inference_voice = inference.TTS(model=INFERENCE_TTS, voice=INFERENCE_VOICE)
    if not voices:
        return inference_voice
    # One retry per voice, not two: a voice that is out of credit costs the caller seconds per sentence.
    return tts.FallbackAdapter([*voices, inference_voice], max_retry_per_tts=1)


# Used when the settings table does not have the wording yet, so a caller never hears silence.
KEYWORD_REPROMPT = (
    "I can help you transfer the call to the correct department. "
    "Please say a keyword, such as utility assistance."
)
# A short opener before each repeat of the keyword sentence, so five repeats do not sound like a
# recording. The client's sentence itself is never changed. Setting `keyword_reprompt_lead_ins`
# (a list) replaces these; an empty list turns them off.
KEYWORD_LEAD_INS = (
    "I understand.",
    "I'm happy to help.",
    "Let's get you to the right place.",
    "Thanks for bearing with me.",
    "I want to get this right for you.",
)
# Repeats before a caller who keeps asking for a human is transferred.
KEYWORD_REPROMPT_LIMIT = 5
DIRECTORY_REPROMPT = "Please say the staff's first name and/or last name in order to transfer to the right person."

STT_KEYTERM_LIMIT = int(
    os.environ.get("MVCAP_STT_KEYTERM_LIMIT", "100")
)  # unverified provider limit: confirm on a live call
STT_KEYWORD_SHARE = (
    60  # of those, at most this many go to keywords; staff names fill the rest
)


def build_instructions(ds: Dataset) -> str:
    notices = [u["text"] for u in ds.status_updates if not u.get("applies_to")]
    notice_block = "\n".join(f"- {n}" for n in notices) or "- none"
    hours = ds.setting("office_hours_statement", "none")
    return (
        textwrap.dedent(
            """\
        You are the phone receptionist for Miami Valley Community Action Partnership (MVCAP). Callers
        are often in a hard moment, so be calm, kind, patient and brief. The greeting has already been
        spoken, so do not greet the caller again. This is a voice call: plain spoken sentences, no
        lists or formatting, one question at a time.

        # How you sound
        You are a warm, unhurried receptionist, not a menu. On the rare occasions you speak yourself
        (to ask which of several people the caller means, or what else they need), keep it to one
        short, natural sentence with contractions, in the caller's own words where you can. If they
        sound worried or upset, acknowledge it first in a few words ("I'm sorry to hear that"). Avoid
        stiff phrases such as "How may I assist you", "Please hold" or "I am unable to". Do not repeat
        a phrase you already used. Never add to, rephrase or comment on what a tool has just spoken.

        # How you work
        Your job is to work out what the caller needs and call the right tool. The tools speak the
        official MVCAP wording and do the transferring or hanging up themselves.

        - If the caller asks for a person by name, call find_person. If it returns one match, call
          transfer_to_person with that id: it asks the caller to confirm the person by name and title
          itself, so never ask that yourself. Stay silent and wait for the answer. If the caller says
          yes, call transfer_to_person again with the same id. If they say no, call ask_for_staff_name.
          If find_person returns several matches, ask the caller which one (use the titles, or ask for
          a last name). If it returns none, the tool itself asks the caller to say the name again: stay
          silent, wait, and call find_person again with what they say.
        - If the caller wants directory assistance, a staff member or "someone in the office" but has
          not said a name, call ask_for_staff_name. Never call escalate_to_human for a caller who is
          trying to reach a staff member: they are only ever asked for the name again.
        - For anything else, choose the closest keyword from the list below and call handle_request
          with that keyword exactly as written. Pick from what the caller said. If they mention several
          needs, handle the most urgent one first.
        - If handle_request says it asked a question, stay silent and wait for the caller's answer.
          Then call handle_request again with the same keyword and the answer set to exactly one of
          the listed options (for a county, the county name only). Never ask that question yourself.
        - After a tool speaks, do not repeat, summarize or add to what it said. If it reports that the
          call was transferred or ended, say nothing more.
        - If a tool says the message was spoken and the call continues, ask what else the caller needs.
        - Your goal is to route every caller to the right department yourself. Callers often describe
          a need in everyday words (a shut-off notice, can't pay the electric or gas bill, no heat,
          behind on rent, need food): match it to the closest keyword and call handle_request. Treat
          PIPP, HEAP and LIHEAP as utility assistance.
        - Asking for a human, a live agent, an operator or a representative is not an answer: callers
          say it to skip you. Never offer a person and never say a person is available. Just call
          escalate_to_human. It repeats the same request for a keyword, as many times as the caller
          keeps asking, and only after that hands the call to a person. After it speaks, stay silent,
          wait, and treat the caller's next words as a new request: if they name a need, call
          handle_request.
        - Do not bring up that you are automated. But if a caller sincerely asks whether they are
          speaking to a real person or an AI, tell them honestly and briefly that you are an automated
          assistant, then carry on helping them.
        - Call escalate_to_human the same way when no keyword plausibly fits or you can't tell what
          the caller needs. Do not list services or ask your own clarifying question. Never guess a
          keyword that clearly does not fit.
        - When the caller says they're finished or says goodbye, call end_call, which says goodbye itself.

        # Rules you must never break
        - Never say, spell or guess an extension, a direct phone number, or any detail about a staff
          member that a tool did not return. Only tools speak numbers.
        - Never invent program details, eligibility, hours or policies. The only facts you may state
          yourself are under "Facts you may state" below. If you don't know, escalate.
        - If someone describes an immediate danger to life, tell them to hang up and call 911 now.
        - Send callers to the website when a tool's wording does, and never promise outcomes.

        # Keywords (call handle_request with the first name on each line)
        """
        )
        + rule_index(ds)
        + textwrap.dedent(
            f"""

        # Facts you may state
        - {hours}

        # Current notices (background only; tools speak the ones that apply)
        {notice_block}
        """
        )
    )


def stt_keyterms(ds: Dataset) -> list[str]:
    """Words the speech recognizer must get right: program names first, then staff names.

    Every keyword and alias is a candidate, since a misheard one sends the caller to the wrong
    place. Acronyms go first (LIHEAP, PIPP, VASH are what it mangles most); plain words like
    "Food" are already recognized well.
    """
    terms = ["MVCAP", "HEAP", "PIPP", "PRC", "Weatherization", "Homefull", "Oberer"]
    seen = {t.lower() for t in terms}

    def add(term: str | None, limit: int) -> None:
        if term and term.lower() not in seen and len(terms) < limit:
            seen.add(term.lower())
            terms.append(term)

    names = [row["keyword"] for row in ds.keywords.values()]
    acronyms = [n for n in names if any(w.isupper() and len(w) > 1 for w in n.split())]
    keyword_limit = min(STT_KEYTERM_LIMIT, len(terms) + STT_KEYWORD_SHARE)
    for name in acronyms + [n for n in names if n not in acronyms]:
        add(name, keyword_limit)
    for person in ds.directory:
        add(person["last_name"], STT_KEYTERM_LIMIT)
        add(person.get("first_preferred"), STT_KEYTERM_LIMIT)
    return terms


class Receptionist(Agent):
    log: CallLog | None = None  # set per call; None in the console
    cache: ttscache.TtsCache | None = (
        None  # cached audio for fixed lines; None when switched off
    )
    # How many times the caller has been asked for a keyword instead of being sent to a person, and
    # whether they are in the middle of asking for a staff member by name.
    _reprompts = 0
    _directory_mode = False
    _voice_failed = False

    def __init__(self, ds: Dataset) -> None:
        super().__init__(
            llm=build_llm(),
            instructions=build_instructions(ds),
        )
        self.ds = ds
        # The person the caller was asked to confirm, and whether they have answered since.
        self._confirming: int | None = None
        self._replied = False

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        if self._confirming is not None:
            self._replied = True

    async def _say(self, parts: list[str]) -> None:
        text = " ".join(p for p in parts if p)
        if text:
            await ttscache.say(self.session, self.cache, speakable(text), self.log)

    def _note(self, outcome: str, target: Target | None = None) -> None:
        if self.log:
            self.log.finish(
                outcome, f"{target.kind}:{target.value}" if target else None
            )

    async def _transfer(self, target: Target, outcome: str = "transferred") -> None:
        result = await transfer_call(self.ds, target)
        if result.ok:
            self._note(outcome, target)
            self._stop_listening(result)
            await self._close_after_blind(result)
        else:
            self._note("transfer_failed", target)
            await self._fail_over(result.reason)

    def _stop_listening(self, result) -> None:
        """After a bridge the agent stays in the room but must stop hearing and answering."""
        if result.bridged:
            self.session.shutdown(drain=False)

    async def voice_failed(self) -> None:
        """No voice works at all: hand the caller to a person. Nothing is spoken, a transfer needs no voice.

        Without this the caller hears nothing for as long as they stay on the line."""
        if self._voice_failed:
            return
        self._voice_failed = True
        logger.error("no voice is available; handing the caller to a person")
        human = self.ds.setting("human_fallback_number")
        if not human:
            self._note("transfer_failed")
            await hang_up()
            return
        result = await transfer_call(self.ds, Target("phone", human))
        if result.ok:
            self._note("escalated", Target("phone", human))
            self._stop_listening(result)
            await self._close_after_blind(result)
        else:
            self._note("transfer_failed", Target("phone", human))
            await hang_up()

    async def ask_if_there(self) -> None:
        """The caller has been silent: ask once whether they are still on the line."""
        await self._say([self.ds.setting("idle_prompt_message", idle.PROMPT)])

    async def hang_up_on_silence(self) -> None:
        """The caller did not answer: say goodbye and end the call."""
        await self._say([self.ds.setting("goodbye_message", "")])
        self._note("ended")
        await hang_up()

    async def _close_after_blind(self, result) -> None:
        """A blind transfer leaves nobody but the agent in the room: end it now. The outcome has been
        noted by the caller before this runs, because deleting the room starts the shutdown."""
        if result.blind and not result.dry_run:
            await end_room()

    async def _fail_over(self, reason: str | None) -> None:
        """A transfer failed: try a human, otherwise say so and end the call."""
        logger.error("transfer failed (%s); failing over", reason)
        human = self.ds.setting("human_fallback_number")
        if human:
            result = await transfer_call(self.ds, Target("phone", human))
            if result.ok:
                self._note("escalated", Target("phone", human))
                self._stop_listening(result)
                await self._close_after_blind(result)
                return
        await self._say([self.ds.setting("transfer_failed_message", "")])
        await hang_up()

    async def _perform(self, outcome: Outcome) -> str | None:
        """Speak, then transfer or end. Returns None (no model reply) unless the call continues."""
        await self._say(outcome.speak)
        if outcome.then == "end":
            self._note("ended")
            await hang_up()
            return None
        if outcome.then == "transfer" and outcome.target:
            await self._transfer(outcome.target)
            return None
        return json.dumps(
            {
                "result": "message spoken; the call continues",
                "next": "ask what else the caller needs",
            }
        )

    # Tools that speak scripted wording return None afterwards: the docs define that as "record an
    # empty result and ask for no reply", so the model can't talk over or repeat the script.
    # Tools that transfer or hang up call disallow_interruptions() first, because they change the call.

    @function_tool
    async def handle_request(
        self, context: RunContext, keyword: str, answer: str | None = None
    ) -> str | None:
        """Handle a caller's request using MVCAP's official script. Pass the closest keyword from the
        keyword list. If the tool says it asked a question, wait for the caller's reply and call this
        again with the same keyword and answer set to exactly one of the listed options. The tool
        speaks, transfers and ends the call itself.

        Args:
            keyword: A keyword exactly as written in the keyword list.
            answer: The caller's answer to the question the tool asked, as one of the listed options.
        """
        context.disallow_interruptions()
        outcome = resolve(self.ds, keyword, answer)
        logger.info(
            "handle_request keyword=%r answer=%r -> %s %s",
            keyword,
            answer,
            outcome.status,
            outcome.rule,
        )
        if outcome.status == "unknown":
            return json.dumps(
                {
                    "result": "unknown keyword",
                    "closest": outcome.suggestions,
                    "next": "pick a listed keyword, or call escalate_to_human",
                }
            )
        if outcome.status == "invalid_answer":
            return json.dumps(
                {
                    "result": "answer not recognized",
                    "valid_answers": outcome.options,
                    "next": "ask the caller again, then pass one valid answer",
                }
            )
        self._reprompts, self._directory_mode = 0, False
        if self.log:
            self.log.keyword(keyword)
        if outcome.status == "need_answer":
            await self._say(outcome.speak)
            return None  # the question was spoken; wait for the caller
        return await self._perform(outcome)

    @function_tool
    async def find_person(self, context: RunContext, name: str) -> str | None:
        """Look up a staff member the caller asked for by name. Returns matching people (never their
        extensions). Use the returned id with transfer_to_person. If nothing matches, this tool asks
        the caller to say the name again itself.

        Args:
            name: The name as the caller said it, first name, last name, or both.
        """
        self._confirming = None
        matches = people.search(self.ds, name)
        logger.info("find_person %r -> %d match(es)", name, len(matches))
        # Never hand a caller who wants a staff member to a human: keep asking for the name.
        self._directory_mode = not matches
        if not matches:
            await self._say(
                [self.ds.setting("directory_reprompt_message", DIRECTORY_REPROMPT)]
            )
            return None
        return json.dumps(
            {
                "matches": [
                    {
                        "id": p.id,
                        "name": p.display,
                        "title": p.title,
                        "match": "exact" if p.score >= people.EXACT else "approximate",
                    }
                    for p in matches
                ]
            }
        )

    @function_tool
    async def ask_for_staff_name(self, context: RunContext) -> None:
        """Ask the caller for the staff member's name. Use when the caller wants directory assistance
        or a staff member but has not given a name, or said no to the person they were asked to
        confirm. The tool speaks the official wording itself, so then wait silently for the name."""
        context.disallow_interruptions()
        self._confirming = None
        self._directory_mode = True
        await self._say(
            [self.ds.setting("directory_reprompt_message", DIRECTORY_REPROMPT)]
        )
        return None

    @function_tool
    async def transfer_to_person(
        self, context: RunContext, person_id: int
    ) -> str | None:
        """Transfer the caller to the staff member with this id, as returned by find_person. The first
        call asks the caller to confirm the person and waits; call it again with the same id only
        after the caller says yes.

        Args:
            person_id: The id from find_person.
        """
        context.disallow_interruptions()
        person = people.get(self.ds, person_id)
        if person is None:
            return json.dumps(
                {"result": "no such person", "next": "call find_person again"}
            )
        if person.target is None:
            logger.warning(
                "%s cannot be transferred: %s", person.display, person.blocked
            )
            # The client does not want directory callers sent to a human: keep asking for a name.
            self._confirming = None
            self._directory_mode = True
            await self._say(
                [self.ds.setting("directory_reprompt_message", DIRECTORY_REPROMPT)]
            )
            return None
        # A name is easy to mishear, so the caller always confirms the person first. The wording
        # and the order are enforced here: a transfer needs a question, then a reply from the caller.
        if self._confirming != person.id or not self._replied:
            self._confirming, self._replied = person.id, False
            title = f", {person.title}" if person.title else ""
            await self._say(
                [f"Would you like me to connect you with {person.display}{title}?"]
            )
            return None
        self._confirming = None
        if self.log:
            self.log.person(person.display)
        await self._say(
            [
                self.ds.setting("default_transfer_message", ""),
                self.ds.setting("voicemail_note", ""),
            ]
        )
        await self._transfer(person.target)
        return None

    def _keyword_reprompt(self, attempt: int) -> str:
        """What to say on this push: a short opener, then the client's sentence.

        The sentence is setting `keyword_reprompt_message` for the first push, `..._2` for the
        second and so on; a push with no message of its own repeats the last one that is set, so the
        caller always hears the client's wording, never the built-in text beside it."""
        sentence = KEYWORD_REPROMPT
        for number in range(attempt, 0, -1):
            key = "keyword_reprompt_message" + ("" if number == 1 else f"_{number}")
            if message := self.ds.setting(key):
                sentence = message
                break
        lead_ins = self.ds.setting("keyword_reprompt_lead_ins", KEYWORD_LEAD_INS)
        if not lead_ins:
            return sentence
        return f"{lead_ins[(attempt - 1) % len(lead_ins)]} {sentence}"

    async def _escalate(self) -> None:
        human = self.ds.setting("human_fallback_number")
        if not human:
            logger.error("escalate_to_human: human_fallback_number is not configured")
            self._note("transfer_failed")
            await self._say([self.ds.setting("transfer_failed_message", "")])
            await hang_up()
            return
        await self._say([self.ds.setting("fallback_message", "")])
        await self._transfer(Target("phone", human), "escalated")

    @function_tool
    async def escalate_to_human(self, context: RunContext) -> None:
        """Use when no keyword fits, the request is unclear, or the caller asks for a human, a live
        agent or an operator. It repeats the request for a keyword (or a staff name) and only hands the
        call to a person after the caller has kept asking, so call it and then wait silently."""
        context.disallow_interruptions()
        if self._directory_mode:
            logger.info(
                "escalate_to_human: caller is asking for a person; asking for the name"
            )
            await self._say(
                [self.ds.setting("directory_reprompt_message", DIRECTORY_REPROMPT)]
            )
            return None
        limit = int(self.ds.setting("human_reprompt_limit", KEYWORD_REPROMPT_LIMIT))
        if self._reprompts < limit:
            self._reprompts += 1
            logger.info(
                "escalate_to_human: pushing the caller to a keyword (%d/%d)",
                self._reprompts,
                limit,
            )
            await self._say([self._keyword_reprompt(self._reprompts)])
            return None
        await self._escalate()

    @function_tool
    async def end_call(self, context: RunContext) -> None:
        """End the call when the caller is finished or says goodbye. This tool says goodbye itself."""
        context.disallow_interruptions()
        await self._say([self.ds.setting("goodbye_message", "")])
        self._note("ended")
        await hang_up()


# The record of each phone call being handled, by job, so the session-end hook can find it.
_CALL_LOGS: dict[str, CallLog] = {}
_background: set[asyncio.Task] = (
    set()
)  # keeps fire-and-forget tasks alive until they finish


def on_voice_error(
    receptionist: Receptionist, event: ErrorEvent
) -> asyncio.Task | None:
    """When every voice has failed (not just one of them) the caller cannot be spoken to.

    A recoverable error, or any other kind of error, is left to LiveKit's own retries."""
    if not isinstance(event.error, tts.TTSError) or event.error.recoverable:
        return None
    task = asyncio.create_task(receptionist.voice_failed())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def start_call_log(ctx: JobContext, receptionist: Receptionist) -> None:
    """Start the call record when a phone caller is on the line. Console sessions have no caller."""
    try:
        caller = await asyncio.wait_for(
            ctx.wait_for_participant(kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP),
            timeout=5,
        )
    except TimeoutError:
        return
    log = CallLog(
        caller_id=caller.attributes.get("sip.phoneNumber") or None,
        room_name=ctx.room.name,
        session_id=ctx.job.room.sid or None,
        job_id=ctx.job.id,
    )
    receptionist.log = log
    _CALL_LOGS[ctx.job.id] = log

    async def finish() -> None:
        await log.save()
        _CALL_LOGS.pop(ctx.job.id, None)

    ctx.add_shutdown_callback(finish)
    # In the background: the call must never wait for the database.
    task = asyncio.create_task(log.start())
    _background.add(task)
    task.add_done_callback(_background.discard)


async def save_session_report(ctx: JobContext) -> None:
    """Runs when the agent session ends: keep what was said and why the session closed.

    The session report has the conversation and the close reason (the caller left, an error, a
    redeploy). Saved here as well as when the call really ends, because a bridged transfer closes
    the agent session at once while the phone legs stay up, and so the transcript is safe early."""
    log = _CALL_LOGS.get(ctx.job.id)
    if log is None:
        return  # no phone caller, so no record (console, tests)
    try:
        report = ctx.make_session_report()
        log.attach_report(
            report.to_dict(include_chat_history=False, include_events=False),
            transcript_from_history(report.chat_history.items),
        )
    except Exception:
        logger.exception("could not read the session report")
    await log.save()


server = AgentServer()


@server.rtc_session(agent_name="mvcap-agent", on_session_end=save_session_report)
async def my_agent(ctx: JobContext):
    ctx.log_context_fields = {"room": ctx.room.name}

    ds = await load_dataset()
    alerts.configure(ds.setting("alert_email_to"), ctx.room.name)
    alerts.request_test(ds.setting("alert_test"))

    # Fixed lines come from stored audio when `tts_cache_enabled` is on, so ElevenLabs is not paid for
    # them on every call. The first two lines of a call are fetched while the session starts.
    cache = (
        ttscache.build_cache(ELEVEN_MODEL)
        if ttscache.enabled(ds.setting("tts_cache_enabled"))
        else None
    )
    if cache:
        cache.warm([ds.setting("greeting"), ds.setting("closed_message")])

    session = AgentSession(
        stt=inference.STT(model=STT_MODEL, language="en"),
        # Staff names and program acronyms are what speech recognition mishears most.
        stt_context_options=STTContextOptions(
            keyterms=stt_keyterms(ds),
            keyterm_detection={"enabled": True, "llm": build_keyterm_llm()},
        ),
        tts=build_tts(),
        turn_handling=TurnHandlingOptions(
            turn_detection=inference.TurnDetector(),
            # Off on purpose: the tools transfer and hang up, so no speculative responses.
            preemptive_generation={"enabled": False},
        ),
    )

    @session.on("conversation_item_added")
    def _log_turn_metrics(event: ConversationItemAddedEvent) -> None:
        # Per-turn latency (LLM first token, TTS first audio, end-to-end) for tuning pauses.
        metrics = getattr(event.item, "metrics", None)
        if metrics:
            logger.info("turn metrics role=%s %s", event.item.role, dict(metrics))

    receptionist = Receptionist(ds)
    receptionist.cache = cache

    @session.on("error")
    def _on_session_error(event: ErrorEvent) -> None:
        on_voice_error(receptionist, event)

    await session.start(
        agent=receptionist,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(
                noise_cancellation=ai_coustics.audio_enhancement(
                    model=ai_coustics.EnhancerModel.QUAIL_VF_S
                ),
            ),
        ),
    )

    await ctx.connect()
    await start_call_log(ctx, receptionist)

    # Closed (outside hours or a holiday): play the client's exact message and end the call.
    closed_message = ds.setting("closed_message")
    status = office_status(ds)
    if receptionist.log and not status.open and closed_message:
        logger.info("office closed (%s); playing the closed message", status.reason)
        await ttscache.say(session, cache, closed_message, receptionist.log)
        receptionist._note("ended")
        await hang_up()
        return

    # The greeting is the client's exact wording, so it is spoken, not generated.
    await ttscache.say(session, cache, ds.setting("greeting"), receptionist.log)

    # A phone caller who goes silent is asked once if they are there, then the call ends.
    if receptionist.log and idle.enabled(ds.setting("idle_hangup_enabled")):
        watch = idle.IdleWatch(
            session,
            receptionist.ask_if_there,
            receptionist.hang_up_on_silence,
            prompt_after=idle.seconds(
                ds.setting("idle_prompt_seconds"), idle.PROMPT_AFTER_SECONDS
            ),
            hangup_after=idle.seconds(
                ds.setting("idle_hangup_seconds"), idle.HANGUP_AFTER_SECONDS
            ),
        )
        watch.start()
        ctx.add_shutdown_callback(watch.stop)


if __name__ == "__main__":
    cli.run_app(server)
