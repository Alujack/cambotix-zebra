"""Post one plain-text message to the Zebra Telegram community channel (TELEGRAM_COMMUNITY_CHAT_ID in the project .env).

    python post.py --dry "text"     print what would be sent, send nothing
    python post.py "text"           send it

Use \\n in the text for a line break. Signals posted here should carry no money amounts: entry, stop, target, a
one-line reason, the lot that matches a stated risk if size is mentioned at all, and "not financial advice".
"""
import json
import pathlib
import sys
import urllib.request

ENV = pathlib.Path(__file__).resolve().parents[4] / '.env'


def env() -> dict:
    out = {}
    for line in ENV.read_text(encoding='utf-8').splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, _, value = line.partition('=')
            out[key.strip()] = value.strip()
    return out


def main() -> None:
    args = sys.argv[1:]
    dry = '--dry' in args
    text = ' '.join(a for a in args if a != '--dry').replace('\\n', '\n').strip()
    cfg = env()
    token, chat = cfg.get('TELEGRAM_BOT_TOKEN', ''), cfg.get('TELEGRAM_COMMUNITY_CHAT_ID', '')
    if not text or not token or not chat:
        sys.exit('missing text, TELEGRAM_BOT_TOKEN or TELEGRAM_COMMUNITY_CHAT_ID')
    if dry:
        print(f'DRY RUN, nothing sent. Channel id ends ...{chat[-4:]}. Message:\n{text}')
        return
    body = json.dumps({'chat_id': chat, 'text': text[:4000], 'disable_web_page_preview': True}).encode()
    request = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage', data=body,
                                     headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=20) as response:
        reply = json.load(response)
    print('sent' if reply.get('ok') else f'not sent: {str(reply)[:200]}')


if __name__ == '__main__':
    main()
