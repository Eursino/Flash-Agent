import json
import sqlite3

db = "/opt/data/profiles/backend_reviewer/cache/scratch/r4/review.db"
conn = sqlite3.connect(db)
rows = conn.execute(
    "SELECT outcome, target_id, actor_type, detail_json FROM fa_audit_events "
    "WHERE action='provider.preset.discover_models' ORDER BY created_at DESC LIMIT 40"
).fetchall()
failure = [row for row in rows if row[0] == "failure"]
success = [row for row in rows if row[0] == "success"]
print("total", len(rows), "failure", len(failure), "success", len(success))
for row in failure[:3]:
    print("F:", row[1], row[2], row[3])
for row in success[:2]:
    print("S:", row[1], row[2], row[3])
print("distinct keys:", {tuple(sorted(json.loads(row[3]).keys())) for row in rows})
