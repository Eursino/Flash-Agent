"""DEF-015 写审批 UI 实测环境：隔离 scratch 目录 + 随机会话/主密钥 + 凭据文件。
敏感值只写入 600 权限文件，不回显。用后即清（cleanup.py）。"""
import base64
import json
import os
import secrets

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL = '/var/tmp/fa-def015-ui'
os.makedirs(LOCAL, exist_ok=True)
os.makedirs(os.path.join(LOCAL, 'backups'), exist_ok=True)

creds = {
    'admin_password': secrets.token_urlsafe(18),
    'viewer_password': secrets.token_urlsafe(18),
    'tester_password': secrets.token_urlsafe(18),
    'session_secret': secrets.token_urlsafe(48),
    'master_key': base64.b64encode(secrets.token_bytes(32)).decode(),
}
path = os.path.join(HERE, 'probe_creds.json')
with open(path, 'w') as f:
    json.dump(creds, f)
os.chmod(path, 0o600)
print('CREDS_READY', LOCAL)
