"""Reading a streamed chat completion (#130): server-sent events, each with a piece of the message."""
import json
import re

# The arguments in which a tool call carries text the model writes for the document, as opposed to paths, or old text.
# A value ends early at an escape that is incomplete or not JSON (models do forget to double a LaTeX backslash).
_WRITTEN = re.compile(r'"(?:new_text|content|patch)"\s*:\s*"((?:[^"\\]|\\u[0-9a-fA-F]{4}|\\["\\/bfnrt])*)')


class StreamError(Exception):
    """The provider reported an error, or the answer ended early. The message is safe to show."""


def written(arguments):
    """The document text inside a tool call's arguments, which are JSON that may still be incomplete."""
    return '\n\n'.join(json.loads(f'"{m}"', strict=False) for m in _WRITTEN.findall(arguments))


class Message:
    """Puts the pieces together. `message()` has the shape an answer that is not streamed has."""

    def __init__(self):
        self.content, self.calls, self.done = [], [], False
        self.usage = None  # the token counts, if the provider sends them (some repeat them with every piece: the last holds)
        self._buffer = b''

    def feed(self, data):
        # Split at newlines only: str.splitlines (and httpx's iter_lines) also break at U+2028, which JSON may contain.
        *lines, self._buffer = (self._buffer + data).split(b'\n')
        for line in lines:
            self._line(line)

    def end(self):
        self._line(self._buffer)
        if not self.done:
            raise StreamError("The AI provider's answer was cut off.")

    def _line(self, line):
        if not line.startswith(b'data:'):
            return  # blank lines, comments (keep-alives), event names
        data = line[5:].strip()
        if data == b'[DONE]':
            self.done = True
            return
        try:
            self._event(json.loads(data))
        except (ValueError, TypeError, AttributeError) as exc:
            raise StreamError('Response JSON parse failed.') from exc

    def _event(self, event):
        if event.get('error'):
            error = event['error']
            raise StreamError(str(error.get('message') or error) if isinstance(error, dict) else str(error))
        if event.get('usage'):
            self.usage = event['usage']
        for choice in (event.get('choices') or [])[:1]:  # the last event may carry only the token counts
            delta = choice.get('delta') or {}
            if delta.get('content'):
                self.content.append(delta['content'])
            for piece in delta.get('tool_calls') or []:
                self._tool_call(piece)
            if choice.get('finish_reason'):
                self.done = True

    def _tool_call(self, piece):
        index = piece.get('index')
        call = next((c for c in self.calls if index is not None and c['index'] == index), None)
        if index is None and self.calls and piece.get('id') in (None, '', self.calls[-1]['call']['id']):
            call = self.calls[-1]  # some providers leave the index out
        if call is None:
            call = {'index': index, 'arguments': [], 'call': {'id': '', 'type': 'function', 'function': {'name': ''}}}
            self.calls.append(call)
        function = piece.get('function') or {}
        # Anything else a provider attaches to a call must go back to it with the next request (e.g. a signature).
        call['call'].update({k: v for k, v in piece.items() if k not in ('index', 'function') and v})
        if function.get('name'):
            call['call']['function']['name'] = function['name']
        call['arguments'].append(function.get('arguments') or '')

    def message(self):
        out = {'role': 'assistant', 'content': ''.join(self.content) or None}
        if self.calls:
            out['tool_calls'] = [{**c['call'], 'function': {**c['call']['function'], 'arguments': ''.join(c['arguments'])}}
                                 for c in self.calls]
        return out

    def text(self):
        """What a person can read so far: the model's words, then the text it is writing for the document."""
        parts = [''.join(self.content), *(written(''.join(c['arguments'])) for c in self.calls)]
        return '\n\n'.join(p for p in parts if p.strip())
