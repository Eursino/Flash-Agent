import json

data = json.load(open("/opt/data/profiles/frontend_reviewer/cache/scratch/r1/contrast_routes.json"))
total = sum(len(v) for v in data.values())
placeholder = sum(1 for v in data.values() for e in v if e.get("color") == "rgb(168, 171, 178)")
disabled = sum(1 for v in data.values() for e in v if e.get("disabled"))
other = [e for v in data.values() for e in v if e.get("color") != "rgb(168, 171, 178)"]
print(json.dumps({
    "routes": len(data),
    "violations_total": total,
    "placeholder_color_a8abb2": placeholder,
    "disabled_controls": disabled,
    "non_exempt_violations": len(other),
}, ensure_ascii=False, indent=1))
print("other:", json.dumps(other, ensure_ascii=False))
