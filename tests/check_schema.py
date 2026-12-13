import json
import re
from pathlib import Path

base = Path(__file__).resolve().parent.parent
schema = json.loads((base / "_conf_schema.json").read_text(encoding="utf-8"))
src = (base / "main.py").read_text(encoding="utf-8")

keys = set(re.findall(r'config\.get\(\s*"([a-z_0-9]+)"', src, re.S))
missing = sorted(k for k in keys if k not in schema)
unused = sorted(k for k in schema if k not in keys)

print("schema 项数:", len(schema))
print("代码引用项数:", len(keys))
print("代码引用但 schema 缺失:", missing or "无")
print("schema 定义但代码未读取:", unused or "无")
