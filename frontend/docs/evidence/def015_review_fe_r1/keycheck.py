"""逐键核对：contract JSON schema vs 生成类型 openapi.d.ts（字段集/必填性/枚举）。"""
import json
import re
from pathlib import Path

contract = json.loads(Path('/opt/data/projects/flash-agent/docs/contracts/openapi.json').read_text())
dts = Path('/opt/data/projects/flash-agent/frontend/flash-agent-frontend/src/api/generated/openapi.d.ts').read_text()

def block(name: str) -> str:
    idx = dts.index(f'        {name}: {{')
    depth = 0
    out = []
    for ch in dts[idx:]:
        out.append(ch)
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                break
    return ''.join(out)

def keys_of(text: str) -> dict:
    found = {}
    for m in re.finditer(r'^            ([a-z_][a-z0-9_]*)(\??):', text, re.M):
        found[m.group(1)] = 'optional' if m.group(2) == '?' else 'required'
    return found

for name in ('ChannelApprovalOut', 'ChannelApproveRequest', 'ChannelApproveOut'):
    schema = contract['components']['schemas'][name]
    props = schema['properties']
    required = set(schema.get('required') or [])
    text = block(name)
    dt = keys_of(text)
    print('====', name)
    print(' contract keys :', sorted(props))
    print(' generated keys:', sorted(dt))
    print(' missing in generated:', sorted(set(props) - set(dt)))
    print(' extra in generated  :', sorted(set(dt) - set(props)))
    mism = []
    for k, kind in dt.items():
        want_required = k in required or 'default' in props.get(k, {})
        got_required = kind == 'required'
        if want_required != got_required:
            mism.append((k, 'contract_required' if want_required else 'contract_optional', kind))
    print(' requiredness mismatches:', mism)
    # enum
    m = re.search(r'status: ([^;\n]+);', text)
    print(' status type:', m.group(1) if m else 'N/A')
    print(' contract enum:', props.get('status', {}).get('enum'))

print('==== routes')
routes = Path('/opt/data/projects/flash-agent/frontend/flash-agent-frontend/src/api/generated/contract-routes.ts').read_text()
ops = [(m.group(1), m.group(2)) for m in re.finditer(r"\{ method: '(\w+)', path: '([^']+)' \}", routes)]
spec_ops = []
for p, item in contract['paths'].items():
    for meth in item:
        if meth in ('get', 'post', 'put', 'patch', 'delete'):
            spec_ops.append((meth, p))
print(' generated ops:', len(ops), ' contract ops:', len(spec_ops))
print(' missing ops:', sorted(set(spec_ops) - set(ops)))
print(' extra ops  :', sorted(set(ops) - set(spec_ops)))
print(' approvals/approve present:', ('get', '/api/v1/channels/{channel_id}/approvals') in ops,
      ('post', '/api/v1/channels/{channel_id}/approve') in ops)
