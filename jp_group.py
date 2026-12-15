"""Render a mihomo selector from an explicitly reviewed local node -> provider map."""
import json
import re
import sys
from pathlib import Path


def selector(policy):
    if (not isinstance(policy, dict) or not 1 <= len(policy) <= 7
            or any(not isinstance(x, str) or not x.strip() or not x.isprintable()
                   or '`' in x for x in [*policy, *policy.values()])
            or any('🇯🇵' not in n or ('日本' not in n and 'Japan' not in n)
                   or not provider.startswith('AI-SUB-') for n, provider in policy.items())):
        raise ValueError('invalid local Japan allowlist')
    # mihomo uses backticks to separate filter expressions. Keep REJECT even
    # when all provider entries disappear, and never use a wildcard fallback.
    names = '|'.join(re.escape(n).replace(r'\ ', ' ') for n in policy)
    return {'name': 'OPENAI-JP', 'type': 'select', 'proxies': ['REJECT'],
            'use': list(dict.fromkeys(policy.values())),
            'filter': '^(REJECT|' + names + ')$', 'default-selected': 'REJECT'}


if __name__ == '__main__':
    policy = json.loads(Path(sys.argv[1]).read_text())
    print(json.dumps(selector(policy), ensure_ascii=False, indent=2))
