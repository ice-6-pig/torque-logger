# -*- coding: utf-8 -*-
from openpyxl import load_workbook

path = r"c:\Users\omeon\.trae-cn\attachments\2b76d414-d438-413a-8527-0f5313d6b225_f9de81ec-a636-49d1-9a2f-934939b38e65_斧工物料名称及标签型号命名规则-V1.26.xlsx"
wb = load_workbook(path, data_only=True)
out = []
for ws in wb.worksheets:
    out.append(f"===== SHEET: {ws.title} dims={ws.dimensions} =====")
    for row in ws.iter_rows(values_only=True):
        vals = [("" if v is None else str(v).strip()) for v in row]
        if any(vals):
            out.append(" | ".join(vals))
open(r"C:\Users\omeon\OneDrive\文档\Trae-CN\temp_20261205_01\_ref\naming_dump.txt",
     "w", encoding="utf-8").write("\n".join(out))
print("rows", len(out))
