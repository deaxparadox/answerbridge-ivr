"""Callers are not sent to a human on the first sign of trouble (client call 3, 2026-11-23)."""

import asyncio

import pytest

import people
from agent import Receptionist, build_instructions
from dataset import Target
from store import load_snapshot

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


def test_the_caller_is_pushed_twice_before_a_human(bot):
    escalate(bot)
    escalate(bot)
    assert bot.moved == []
    assert len(bot.said) == 2 and bot.said[0] != bot.said[1]
    escalate(bot)
    assert bot.moved == [human(bot)]


def test_the_second_push_names_what_the_agent_can_help_with(bot):
    escalate(bot)
    escalate(bot)
    assert "utility assistance" in bot.said[1].lower()
    assert "weatherization" in bot.said[1].lower()


def test_the_first_push_does_not_claim_the_caller_was_not_heard(bot):
    escalate(bot)
    assert "didn't catch" not in bot.said[0].lower()


def test_the_number_of_keyword_prompts_is_a_setting(bot):
    bot.ds.settings["human_reprompt_limit"] = 3
    for _ in range(3):
        escalate(bot)
    assert bot.moved == []
    assert (
        bot.said[2] == bot.said[1]
    )  # more pushes than messages: the last one is reused
    escalate(bot)
    assert bot.moved == [human(bot)]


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


def test_the_prompt_no_longer_tells_the_model_to_send_callers_to_a_human_itself():
    text = " ".join(build_instructions(load_snapshot()).split())
    assert "ask one short clarifying question" not in text
    assert "solve the caller's request yourself" in text
    assert "Treat PIPP, HEAP and LIHEAP as utility assistance" in text
    assert (
        "Never call escalate_to_human for a caller who is trying to reach a staff member"
        in text
    )
    assert "ask_for_staff_name" in text


def test_missing_settings_fall_back_to_built_in_wording(bot):
    """Deployed before the migration is pushed: the caller must still hear the prompts."""
    del bot.ds.settings["directory_reprompt_message"]
    del bot.ds.settings["keyword_reprompt_message"]
    del bot.ds.settings["keyword_reprompt_message_2"]
    del bot.ds.settings["human_reprompt_limit"]
    find(bot, "Zzyzx Qwertyuiop")
    bot._directory_mode = False
    escalate(bot)
    escalate(bot)
    assert bot.said[0] == DIRECTORY_PROMPT
    assert "utility assistance" in bot.said[1].lower()
    assert "weatherization" in bot.said[2].lower()
    assert bot.moved == []
