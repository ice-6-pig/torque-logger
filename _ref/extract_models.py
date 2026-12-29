# -*- coding: utf-8 -*-
import re
from openpyxl import load_workbook

path = r"c:\Users\omeon\.trae-cn\attachments\2b76d414-d438-413a-8527-0f5313d6b225_f9de81ec-a636-49d1-9a2f-934939b38e65_斧工物料名称及标签型号命名规则-V1.26.xlsx"
wb = load_workbook(path, data_only=True)
ws = wb["成套配对情况"]
series = ""
rows = []
pat = re.compile(r"^((?:AF|EH|AP|MG|ML)[A-Z]?-\d{5})")
for r in ws.iter_rows(min_row=1, values_only=True):
    a = "" if r[0] is None else str(r[0]).strip()
    if "系列" in a:
        m = re.match(r"(AF|EH|AP|MG|ML)", a)
        if m:
            series = m.group(1)
    if series not in ("AF", "EH", "AP", "MG", "ML"):
        continue
    models = []
    for idx in (6, 3):
        v = "" if len(r) <= idx or r[idx] is None else str(r[idx]).strip()
        m = pat.match(v)
        if m:
            models.append(m.group(1))
    if not models:
        continue
    model = models[0]
    if not model.startswith(series):
        continue
    tr = "" if len(r) <= 10 or r[10] is None else str(r[10]).strip()
    mm = re.findall(r"\d+(?:\.\d+)?", tr)
    lo = hi = None
    if len(mm) >= 2:
        lo, hi = float(mm[0]), float(mm[1])
    elif len(mm) == 1:
        lo = hi = float(mm[0])
    sp = None
    if len(r) > 12 and r[12] is not None:
        try:
            sp = int(float(str(r[12]).strip()))
        except Exception:
            sp = None
    rows.append((series, model, lo, hi, sp, tr))

seen = set()
out = []
for row in rows:
    key = row[1]
    if key in seen:
        continue
    seen.add(key)
    out.append(row)

lines = []
for s, m, lo, hi, sp, tr in out:
    lines.append(f"{s}\t{m}\t{lo}\t{hi}\t{sp}\t{tr}")
open(r"C:\Users\omeon\OneDrive\文档\Trae-CN\temp_20261205_01\_ref\models_extract.txt",
     "w", encoding="utf-8").write("\n".join(lines))
print("count", len(out))
print("\n".join(lines[:20]))
