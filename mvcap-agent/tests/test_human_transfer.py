"""Callers are not sent to a human on the first sign of trouble (client call 3, 2026-11-23)."""

import asyncio

import pytest

import people
from agent import KEYWORD_LEAD_INS, Receptionist, build_instructions
from dataset import Target
from store import load_snapshot

KEYWORD_PROMPT = "I can help you transfer the call to the correct department. Please say a keyword, such as utility assistance."
LEAD_INS = load_snapshot().setting("keyword_reprompt_lead_ins")
DIRECTORY_PROMPT = "Please say the staff's first name and/or last name in order to transfer to the right person."


@pytest.fixture
def bot(monkeypatch):
    ds = load_snapshot()
    bot = Receptionist.__new__(Receptionist)
    bot.ds = ds
    bot._confirming = None
    bot._replied = False
    bot.log = None
    said, moved = [], []

    async def say(parts):
        said.append(" ".join(p for p in parts if p))

    async def transfer(target, outcome="transferred"):
        moved.append(target)

    monkeypatch.setattr(bot, "_say", say)
    monkeypatch.setattr(bot, "_transfer", transfer)
    bot.said, bot.moved = said, moved
    return bot


class Ctx:
    def disallow_interruptions(self):
        pass


def escalate(bot):
    return asyncio.run(Receptionist.escalate_to_human.__wrapped__(bot, Ctx()))


def find(bot, name):
    return asyncio.run(Receptionist.find_person.__wrapped__(bot, Ctx(), name))


def request(bot, keyword, answer=None):
    return asyncio.run(
        Receptionist.handle_request.__wrapped__(bot, Ctx(), keyword, answer)
    )


def human(bot) -> Target:
    return Target("phone", bot.ds.setting("human_fallback_number"))


# ---------------------------------------------------------------- keyword path
def test_first_escalation_asks_for_a_keyword_instead_of_transferring(bot):
    assert escalate(bot) is None
    assert bot.moved == []
    assert "utility assistance" in bot.said[0].lower()


def test_asking_for_a_human_is_answered_with_the_clients_sentence_five_times_then_a_human(
    bot,
):
    for _ in range(5):
        escalate(bot)
    assert bot.moved == []
    assert bot.said == [f"{LEAD_INS[i]} {KEYWORD_PROMPT}" for i in range(5)]
    assert all(
        said.endswith(KEYWORD_PROMPT) for said in bot.said
    )  # the client's sentence, intact
    assert len({said.split(".")[0] for said in bot.said}) == 5  # five different openers
    escalate(bot)
    assert bot.moved == [human(bot)]


def test_the_wording_does_not_say_everything_is_handled_here():
    ds = load_snapshot()
    message = ds.setting("keyword_reprompt_message")
    assert message == KEYWORD_PROMPT
    assert "right here" not in message.lower()
    assert "transfer the call to the correct department" in message
    assert ds.setting("human_reprompt_limit") == 5
    assert ds.setting("keyword_reprompt_message_2") is None


def test_the_openers_can_be_turned_off_and_leave_the_sentence_alone(bot):
    bot.ds.settings["keyword_reprompt_lead_ins"] = []
    escalate(bot)
    escalate(bot)
    assert bot.said == [KEYWORD_PROMPT, KEYWORD_PROMPT]


def test_the_openers_start_over_if_there_are_more_repeats_than_openers(bot):
    bot.ds.settings["human_reprompt_limit"] = 7
    for _ in range(7):
        escalate(bot)
    assert bot.said[5].startswith(LEAD_INS[0]) and bot.said[6].startswith(LEAD_INS[1])


def test_the_openers_are_warm_and_do_not_say_everything_is_handled_here():
    assert len(LEAD_INS) == 5 and all(LEAD_INS)
    assert not any("right here" in opener.lower() for opener in LEAD_INS)


def test_the_number_of_keyword_prompts_is_a_setting(bot):
    bot.ds.settings["human_reprompt_limit"] = 2
    escalate(bot)
    escalate(bot)
    assert bot.moved == []
    escalate(bot)
    assert bot.moved == [human(bot)]


def test_a_later_push_repeats_the_last_message_that_is_set_not_the_built_in_one(bot):
    bot.ds.settings["keyword_reprompt_message"] = "First wording."
    bot.ds.settings["keyword_reprompt_message_2"] = "Second wording."
    for _ in range(4):
        escalate(bot)
    assert bot.said == [
        f"{LEAD_INS[0]} First wording.",
        f"{LEAD_INS[1]} Second wording.",
        f"{LEAD_INS[2]} Second wording.",
        f"{LEAD_INS[3]} Second wording.",
    ]


def test_a_limit_of_zero_transfers_at_once(bot):
    bot.ds.settings["human_reprompt_limit"] = 0
    escalate(bot)
    assert bot.moved == [human(bot)]


def test_a_handled_request_gives_the_caller_a_fresh_keyword_prompt(bot):
    escalate(bot)
    request(bot, "Utility Assistance")  # asks its question: the caller is being helped
    escalate(bot)
    assert bot.moved == []


def test_an_unknown_keyword_does_not_reset_the_prompt_count(bot):
    bot.ds.settings["human_reprompt_limit"] = 2
    escalate(bot)
    request(bot, "zzzz not a keyword")
    escalate(bot)
    escalate(bot)
    assert bot.moved == [human(bot)]


# ---------------------------------------------------------------- directory path
def test_unknown_name_asks_for_the_name_again_and_never_escalates(bot):
    assert find(bot, "Zzyzx Qwertyuiop") is None
    assert bot.said == [DIRECTORY_PROMPT]
    assert bot.moved == []


def test_repeated_failures_in_the_directory_keep_repeating_the_prompt(bot):
    find(bot, "Zzyzx Qwertyuiop")
    for _ in range(5):
        escalate(bot)  # the model asking for a human again must not get one
    assert bot.moved == []
    assert bot.said == [DIRECTORY_PROMPT] * 6


def test_a_found_person_ends_the_directory_loop(bot):
    find(bot, "Zzyzx Qwertyuiop")
    person = next(
        p
        for i, row in enumerate(bot.ds.directory)
        if (p := people.get(bot.ds, row.get("id", i))) and p.target
    )
    find(bot, person.display)
    assert bot._directory_mode is False
    escalate(bot)
    assert "keyword" in bot.said[-1].lower()


def test_a_person_with_no_way_to_transfer_is_not_sent_to_a_human(bot):
    blocked = next(
        p
        for i, row in enumerate(bot.ds.directory)
        if (p := people.get(bot.ds, row.get("id", i))) and p.target is None
    )
    asyncio.run(Receptionist.transfer_to_person.__wrapped__(bot, Ctx(), blocked.id))
    assert bot.moved == []
    assert bot.said == [DIRECTORY_PROMPT]
    for _ in range(4):
        escalate(bot)
    assert bot.moved == []


def test_asking_for_directory_assistance_without_a_name_asks_for_the_name(bot):
    assert asyncio.run(Receptionist.ask_for_staff_name.__wrapped__(bot, Ctx())) is None
    assert bot.said == [DIRECTORY_PROMPT]
    assert bot._directory_mode is True
    escalate(bot)
    assert bot.moved == []


def test_a_no_to_the_confirmed_person_asks_for_the_name(bot):
    bot._confirming = 1
    asyncio.run(Receptionist.ask_for_staff_name.__wrapped__(bot, Ctx()))
    assert bot._confirming is None and bot.said == [DIRECTORY_PROMPT]


# ---------------------------------------------------------------- data and prompt
def test_the_clients_directory_wording_is_in_the_data():
    assert load_snapshot().setting("directory_reprompt_message") == DIRECTORY_PROMPT


def test_the_prompt_treats_a_request_for_a_live_agent_as_not_an_answer():
    text = " ".join(build_instructions(load_snapshot()).split())
    assert "ask one short clarifying question" not in text
    assert "route every caller to the right department yourself" in text
    assert (
        "Asking for a human, a live agent, an operator or a representative is not an answer"
        in text
    )
    assert "Never offer a person and never say a person is available" in text
    assert "How you sound" in text
    assert "Never add to, rephrase or comment on what a tool has just spoken" in text
    # honest if sincerely asked, but never volunteered
    assert "sincerely asks whether they are speaking to a real person or an AI" in text
    assert "tell them honestly" in text
    assert "never say you are a machine" not in text
    assert "as many times as the caller keeps asking" in text
    assert "Treat PIPP, HEAP and LIHEAP as utility assistance" in text
    assert "twice" not in text  # the old two-push rule is gone


def test_the_prompt_still_keeps_directory_callers_away_from_a_human():
    text = " ".join(build_instructions(load_snapshot()).split())
    assert (
        "Never call escalate_to_human for a caller who is trying to reach a staff member"
        in text
    )
    assert "ask_for_staff_name" in text


def test_missing_settings_fall_back_to_built_in_wording(bot):
    """Deployed before the migration is pushed: the caller must still hear the prompts."""
    del bot.ds.settings["directory_reprompt_message"]
    del bot.ds.settings["keyword_reprompt_message"]
    del bot.ds.settings["human_reprompt_limit"]
    find(bot, "Zzyzx Qwertyuiop")
    bot._directory_mode = False
    for _ in range(5):
        escalate(bot)
    assert bot.said[0] == DIRECTORY_PROMPT
    assert bot.said[1:] == [f"{KEYWORD_LEAD_INS[i]} {KEYWORD_PROMPT}" for i in range(5)]
    assert bot.moved == []
    escalate(bot)
    assert bot.moved == [human(bot)]


def test_silent_caller_is_asked_then_told_goodbye_and_the_call_ends(bot, monkeypatch):
    import agent

    ended = []

    async def hang():
        ended.append(True)

    monkeypatch.setattr(agent, "hang_up", hang)
    asyncio.run(bot.ask_if_there())
    asyncio.run(bot.hang_up_on_silence())
    assert bot.said[0] == "Are you still there?"
    assert bot.said[1] == bot.ds.setting("goodbye_message", "")
    assert ended == [True]
