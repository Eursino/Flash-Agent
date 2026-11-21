"""t_ac432fa3 真实后端实测环境：隔离 scratch DB + 随机会话/主密钥 + admin 引导。
敏感值只写入 env.sh（chmod 600），不回显。"""
import base64
import os
import secrets
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = '/opt/data/projects/flash-agent/backend/flash-agent-backend'
# fsguard：/opt/data 为 NFS（0x6969）拒绝热库；/var/tmp 为本地 overlayfs（上轮同款做法），用后即清
LOCAL = '/var/tmp/fa-ac432fa3'
os.makedirs(LOCAL, exist_ok=True)
DB = os.path.join(LOCAL, 'console.db')
# 重跑时清掉旧热库（隔离取证库，用后即清）
for suffix in ('', '-wal', '-shm'):
    p = DB + suffix
    if os.path.exists(p):
        os.remove(p)

session_secret = secrets.token_urlsafe(48)
master_key = base64.b64encode(secrets.token_bytes(32)).decode()
admin_password = secrets.token_urlsafe(18)

env_lines = [
    f'export PYTHONPATH={BACKEND}',
    f'export FA_ENV=development',
    f'export FA_DATABASE_URL=sqlite:///{DB}',
    f'export FA_BACKUP_DIR={LOCAL}/backups',
    f'export FA_SESSION_SECRET={session_secret}',
    f'export FA_MASTER_KEY={master_key}',
    f'export FA_MASTER_KEY_VERSION=1',
    f'export FA_COOKIE_SECURE=false',
    f'export FA_ALLOWED_ORIGINS=http://localhost:5173,http://localhost:8000',
    f'export FA_BOOTSTRAP_ADMIN_USERNAME=admin',
    f'export FA_BOOTSTRAP_ADMIN_PASSWORD={admin_password}',
]
env_path = os.path.join(HERE, 'env.sh')
with open(env_path, 'w') as f:
    f.write('\n'.join(env_lines) + '\n')
os.chmod(env_path, 0o600)
# 探针用的凭据文件（同样 600，取证后删除）
with open(os.path.join(HERE, 'probe_creds.json'), 'w') as f:
    import json
    json.dump({'username': 'admin', 'password': admin_password}, f)
os.chmod(os.path.join(HERE, 'probe_creds.json'), 0o600)

r = subprocess.run(
    [f'{BACKEND}/.venv/bin/python', f'{BACKEND}/scripts/migrate_and_bootstrap.py',
     '--database-url', f'sqlite:///{DB}',
     '--admin-username', 'admin', '--admin-password', admin_password],
    cwd=BACKEND, capture_output=True, text=True, timeout=180,
    env={**os.environ, 'PYTHONPATH': BACKEND},
)
print('BOOTSTRAP_EXIT=', r.returncode)
# 只回显非敏感尾部
tail = (r.stdout + r.stderr).strip().splitlines()
for line in tail[-8:]:
    if admin_password not in line and session_secret not in line and master_key not in line:
        print(line)
sys.exit(r.returncode)