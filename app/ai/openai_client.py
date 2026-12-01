"""Cloud AI client for deep analysis only: the OpenAI Responses API, or Google Gemini (generateContent) behind the
same Responses-shaped interface, so the deep loop and the weekly report never see the difference. Every request
reserves its worst-case cost first (app.ai.usage) and is refused before any network call once the daily limit or
monthly budget is reached. Both providers share that one budget (ai_usage provider 'openai' = the paid cloud tier;
the row's model column says which model ran).

Provider: CLOUD_AI_PROVIDER (openai | gemini); unset, Gemini is used when GEMINI_API_KEY is set and OPENAI_API_KEY
is not. The model id is configuration (OPENAI_MODEL / GEMINI_MODEL), never assumed: verify the id your account can
use before enabling."""
import json
import os
import time
import uuid

import httpx

from app.ai import usage


class CloudAIError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# Rejected before the model ran: nothing billed.
NOT_BILLED = {400, 401, 403, 404, 409, 413, 422, 429}
GEMINI_URL = 'https://generativelanguage.googleapis.com/v1beta'
GEMINI_TOOL_CHOICE = {'auto': 'AUTO', 'none': 'NONE', 'required': 'ANY'}


def provider() -> str:
    chosen = os.getenv('CLOUD_AI_PROVIDER', '').strip().lower()
    if chosen in ('openai', 'gemini'):
        return chosen
    gemini_only = os.getenv('GEMINI_API_KEY', '').strip() and not os.getenv('OPENAI_API_KEY', '').strip()
    return 'gemini' if gemini_only else 'openai'


def name() -> str:
    """Display name for messages."""
    return 'Gemini' if provider() == 'gemini' else 'OpenAI'


def _key_var() -> str:
    return 'GEMINI_API_KEY' if provider() == 'gemini' else 'OPENAI_API_KEY'


def model() -> str:
    return os.getenv('GEMINI_MODEL' if provider() == 'gemini' else 'OPENAI_MODEL', '').strip()


def configured() -> tuple[bool, str]:
    if not os.getenv(_key_var(), '').strip():
        return False, f'{_key_var()} is not set'
    if not model():
        return False, f'{"GEMINI_MODEL" if provider() == "gemini" else "OPENAI_MODEL"} is not set'
    return True, model()


def respond(job_id: str, job: str, instructions: str, items: list, tools: list | None = None,
            tool_choice: str = 'auto', max_output_tokens: int | None = None, timeout: float | None = None,
            schema: dict | None = None) -> dict:
    """One request, returned in Responses API shape. `schema` asks for JSON matching it (structured output).
    Raises usage.BudgetRefused (no request sent) or CloudAIError."""
    ready, detail = configured()
    if not ready:
        raise CloudAIError('not_configured')
    max_output_tokens = max_output_tokens or int(os.getenv('OPENAI_MAX_OUTPUT_TOKENS', '4000'))
    gemini = provider() == 'gemini'
    if gemini:
        url = f'{os.getenv("GEMINI_BASE_URL", GEMINI_URL).rstrip("/")}/models/{model()}:generateContent'
        headers = {'x-goog-api-key': os.environ['GEMINI_API_KEY'].strip()}
        body = gemini_request(instructions, items, tools, tool_choice, max_output_tokens)
        if schema:
            # JSON mode with the schema in the instructions: Gemini's constrained decoding (responseSchema or
            # responseJsonSchema) hung for minutes on gemini-3-flash-preview (2026-12-01), plain JSON mode took ~3 s.
            # Callers validate the answer themselves.
            body['generationConfig']['responseMimeType'] = 'application/json'
            body['systemInstruction']['parts'][0]['text'] += ('\nAnswer with one JSON object matching this JSON schema: '
                                                              + json.dumps(schema, separators=(',', ':')))
    else:
        url = os.getenv('OPENAI_BASE_URL', 'https://api.openai.com/v1').rstrip('/') + '/responses'
        headers = {'Authorization': 'Bearer ' + os.environ['OPENAI_API_KEY'].strip()}
        body = {'model': model(), 'instructions': instructions, 'input': items, 'max_output_tokens': max_output_tokens,
                'store': False}
        effort = os.getenv('OPENAI_REASONING_EFFORT', 'low').strip().lower()
        if effort and effort != 'none':
            # Stateless tool loops must carry the encrypted reasoning items forward themselves.
            body.update(reasoning={'effort': effort}, include=['reasoning.encrypted_content'])
        if tools:
            body.update(tools=tools, tool_choice=tool_choice)
        if schema:
            body['text'] = {'format': {'type': 'json_schema', 'name': 'answer', 'schema': schema, 'strict': True}}
    amount = usage.reservation(len(instructions) + len(json.dumps(items)) + len(json.dumps(tools or [])),
                               max_output_tokens)
    usage_id = usage.reserve(job_id, job, model(), amount)
    timeout = float(os.getenv('OPENAI_TIMEOUT_SECONDS', '90')) if timeout is None else timeout
    started = time.monotonic()

    def elapsed():
        return int((time.monotonic() - started) * 1000)
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.post(url, headers=headers, json=body)
    except httpx.TimeoutException:
        usage.settle(usage_id, False, latency_ms=elapsed(), error_code='timeout', billed_unknown=True)
        raise CloudAIError('timeout')
    except httpx.HTTPError:
        # The request may have reached the API: keep the reservation charged.
        usage.settle(usage_id, False, latency_ms=elapsed(), error_code='connection', billed_unknown=True)
        raise CloudAIError('unavailable')
    if response.status_code >= 400:
        code = f'http_{response.status_code}'
        usage.settle(usage_id, False, latency_ms=elapsed(), error_code=code,
                     billed_unknown=response.status_code not in NOT_BILLED)
        raise CloudAIError(code)
    try:
        data = response.json()
        if gemini:
            data = from_gemini(data)
        spent = data.get('usage') or {}
        tokens_in, tokens_out = int(spent.get('input_tokens') or 0), int(spent.get('output_tokens') or 0)
        cached = int((spent.get('input_tokens_details') or {}).get('cached_tokens') or 0)
    except (ValueError, TypeError, AttributeError):
        usage.settle(usage_id, False, latency_ms=elapsed(), error_code='invalid_json', billed_unknown=True)
        raise CloudAIError('invalid_response')
    ok = data.get('status') in ('completed', 'incomplete')
    usage.settle(usage_id, ok, tokens_in, tokens_out, cached, elapsed(), None if ok else 'status_' + str(data.get('status')),
                 billed_unknown=not ok)
    if not ok:
        raise CloudAIError('response_' + str(data.get('status')))
    return data


def gemini_request(instructions: str, items: list, tools: list | None, tool_choice: str, max_output_tokens: int) -> dict:
    """Responses-shaped input → generateContent body. A model turn is replayed from its original parts
    (`gemini_content`), which keeps the thought signatures Gemini requires across a tool loop."""
    contents, calls = [], {}

    def add(role, parts):
        if contents and contents[-1]['role'] == role:
            contents[-1]['parts'].extend(parts)
        else:
            contents.append({'role': role, 'parts': list(parts)})
    for item in items:
        kind = item.get('type')
        if kind == 'gemini_content':
            add('model', item['content'].get('parts') or [])
        elif kind == 'function_call':
            calls[item.get('call_id')] = item
            if not item.get('derived'):
                add('model', [{'functionCall': {'name': item.get('name', ''), 'args': json.loads(item.get('arguments') or '{}')}}])
        elif kind == 'function_call_output':
            call = calls.get(item.get('call_id')) or {}
            try:
                result = json.loads(item.get('output') or '{}')
            except ValueError:
                result = item.get('output')
            reply = {'name': call.get('name', ''), 'response': result if isinstance(result, dict) else {'result': result}}
            if call.get('gemini_id'):
                reply['id'] = call['gemini_id']
            add('user', [{'functionResponse': reply}])
        elif kind == 'message':
            if not item.get('derived'):
                text = ''.join(part.get('text', '') for part in item.get('content') or [])
                add('model', [{'text': text}])
        elif 'role' in item:
            add('model' if item['role'] == 'assistant' else 'user', [{'text': str(item.get('content') or '')}])
    config = {'maxOutputTokens': max_output_tokens}
    level = os.getenv('GEMINI_THINKING_LEVEL', 'low').strip().lower()
    if level and level != 'none':
        config['thinkingConfig'] = {'thinkingLevel': level}
    body = {'systemInstruction': {'parts': [{'text': instructions}]}, 'contents': contents, 'generationConfig': config}
    if tools:
        body['tools'] = [{'functionDeclarations': [
            {'name': tool['name'], 'description': tool.get('description', ''),
             'parametersJsonSchema': tool.get('parameters') or {'type': 'object', 'properties': {}}} for tool in tools]}]
        body['toolConfig'] = {'functionCallingConfig': {'mode': GEMINI_TOOL_CHOICE.get(tool_choice, 'AUTO')}}
    return body


def from_gemini(data: dict) -> dict:
    """generateContent reply → Responses shape: status, usage, and output items (the original model turn first,
    then the text and function calls derived from it)."""
    meta = data.get('usageMetadata') or {}
    spent = {'input_tokens': int(meta.get('promptTokenCount') or 0),
             'output_tokens': int(meta.get('candidatesTokenCount') or 0) + int(meta.get('thoughtsTokenCount') or 0),
             'input_tokens_details': {'cached_tokens': int(meta.get('cachedContentTokenCount') or 0)}}
    candidates = data.get('candidates') or []
    if not candidates:
        return {'status': 'failed', 'usage': spent, 'output': []}   # prompt blocked
    candidate = candidates[0]
    parts = (candidate.get('content') or {}).get('parts') or []
    output = [{'type': 'gemini_content', 'content': {'role': 'model', 'parts': parts}}] if parts else []
    text = ''.join(part['text'] for part in parts if part.get('text') and not part.get('thought'))
    if text:
        output.append({'type': 'message', 'derived': True, 'content': [{'type': 'output_text', 'text': text}]})
    for part in parts:
        if call := part.get('functionCall'):
            output.append({'type': 'function_call', 'derived': True, 'name': call.get('name', ''),
                           'arguments': json.dumps(call.get('args') or {}), 'gemini_id': call.get('id'),
                           'call_id': call.get('id') or 'call_' + uuid.uuid4().hex[:12]})
    reason = candidate.get('finishReason')
    status = 'completed' if reason in (None, 'STOP') else 'incomplete' if reason == 'MAX_TOKENS' else 'failed'
    return {'status': status, 'usage': spent, 'output': output}


def output_text(data: dict) -> str:
    parts = []
    for item in data.get('output') or []:
        if item.get('type') == 'message':
            parts += [part.get('text', '') for part in item.get('content') or [] if part.get('type') == 'output_text']
    return '\n'.join(part for part in parts if part).strip()


def function_calls(data: dict) -> list[dict]:
    return [item for item in data.get('output') or [] if item.get('type') == 'function_call']
