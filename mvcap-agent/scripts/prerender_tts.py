"""Render every fixed line the agent says into the TTS cache, once.

    uv run python scripts/prerender_tts.py             # list the lines and the credits it would cost
    uv run python scripts/prerender_tts.py --render    # synthesize the missing ones and store them
    uv run python scripts/prerender_tts.py --clear     # delete every stored line (the cache refills as lines are used)

Lines are built the way the agent builds them (same joins, same `speakable`), so a line rendered
here is the line a caller later hits. Lines already stored are skipped, so it is safe to run again
after a wording change. Run it after the migration that creates the `tts-cache` bucket.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from livekit.agents.utils import http_context

import agent
import people
import ttscache
from rules import resolve
from speech import speakable
from store import load_dataset

CREDITS_PER_CHARACTER = (
    0.5  # ElevenLabs Flash/Turbo models; check against the account's usage page
)


def fixed_lines(ds) -> list[str]:
    """Every line the agent says word for word, in the form it is spoken."""
    lines: list[str] = []

    def add(*parts: str) -> None:
        text = " ".join(p for p in parts if p)
        if text:
            lines.append(speakable(text))

    for key in (
        "greeting",
        "closed_message",
        "fallback_message",
        "goodbye_message",
        "transfer_failed_message",
        "default_transfer_message",
        "voicemail_note",
    ):
        add(ds.setting(key, ""))
    add(ds.setting("default_transfer_message", ""), ds.setting("voicemail_note", ""))
    add(ds.setting("directory_reprompt_message", agent.DIRECTORY_REPROMPT))

    # The keyword push-backs: an opener and the client's sentence, for every push.
    limit = int(ds.setting("human_reprompt_limit", agent.KEYWORD_REPROMPT_LIMIT))
    receptionist = agent.Receptionist(ds)
    for attempt in range(1, limit + 1):
        add(receptionist._keyword_reprompt(attempt))

    # What each keyword says, and each branch of a question.
    for row in ds.keywords.values():
        outcome = resolve(ds, row["keyword"])
        add(*outcome.speak)
        if outcome.status == "need_answer":
            for answer in [*outcome.options, "other"]:
                follow_up = resolve(ds, row["keyword"], answer)
                add(*follow_up.speak)

    # Confirming a staff member before the transfer.
    for row in ds.directory:
        person = people.get(ds, row["id"])
        if person is not None and person.target is not None:
            title = f", {person.title}" if person.title else ""
            add(f"Would you like me to connect you with {person.display}{title}?")

    return list(dict.fromkeys(lines))  # no repeats, order kept


async def main(render: bool, clear: bool) -> None:
    if clear:
        removed = await asyncio.to_thread(ttscache.SupabaseStore().clear)
        print(f"cleared the cache: {removed} stored lines deleted")
        return
    ds = await load_dataset()
    lines = fixed_lines(ds)
    characters = sum(len(line) for line in lines)
    print(f"{len(lines)} distinct fixed lines, {characters} characters")
    print(
        f"one-time cost at {CREDITS_PER_CHARACTER} credits per character: about "
        f"{round(characters * CREDITS_PER_CHARACTER)} credits (if none are stored yet)"
    )
    if not render:
        print("dry run: nothing rendered. Add --render to synthesize and store them.")
        return
    cache = ttscache.build_cache(agent.ELEVEN_MODEL)
    if cache is None:
        sys.exit("ELEVEN_API_KEY and ELEVEN_VOICE_ID are needed to render")
    done = skipped = failed = 0
    # The ElevenLabs plugin needs an HTTP session, which a job normally provides.
    async with http_context.open():
        for line in lines:
            if await cache.has(line):
                skipped += 1
                continue
            try:
                await cache.store_line(line, await cache.render(line))
                done += 1
            except Exception as error:
                failed += 1
                print(f"failed: {line[:50]!r}: {error}")
                if failed >= 3 and done == 0:
                    sys.exit(
                        "stopping: the first lines all failed, so no more credits are spent"
                    )
    print(f"rendered {done}, already stored {skipped}, failed {failed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--render", action="store_true")
    parser.add_argument("--clear", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.render, args.clear))
