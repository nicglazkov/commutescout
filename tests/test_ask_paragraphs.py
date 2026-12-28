"""A note the assistant writes before a lookup stays apart from its answer."""

import json
from types import SimpleNamespace as NS

from ca_roads_demo import app


class _Turn:
    def __init__(self, *blocks):
        self.message = NS(content=list(blocks), usage=NS(input_tokens=1, output_tokens=1))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    async def text_stream(self):
        for b in self.message.content:
            if b.type == "text":
                yield b.text

    async def get_final_message(self):
        return self.message


async def test_note_before_a_lookup_is_its_own_paragraph(monkeypatch):
    turns = iter([
        _Turn(NS(type="text", text="Checking the signs."),
              NS(type="tool_use", id="1", name="none", input={})),
        _Turn(NS(type="tool_use", id="2", name="none", input={})),
        _Turn(NS(type="text", text="**No** controls.")),
    ])
    client = NS(messages=NS(stream=lambda **kw: next(turns)))
    monkeypatch.setattr(app, "get_client", lambda: client)
    text = ""
    async for chunk in app.answer_stream("Any chains?"):
        chunk = chunk.decode() if isinstance(chunk, bytes) else chunk
        text += json.loads(chunk.removeprefix("data: ")).get("text", "")
    assert text == "Checking the signs.\n\n**No** controls."
