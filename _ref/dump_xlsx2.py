# -*- coding: utf-8 -*-
import openpyxl
from openpyxl.worksheet.formula import ArrayFormula

path = r"c:\Users\omeon\.trae-cn\attachments\30391523-28fe-4828-8d6e-a1fa8eb11a10_63211d03-e9e4-4a77-87c4-31605edb94bc_Cmk测试数据整理工具表.xlsx"
wb = openpyxl.load_workbook(path, data_only=False)
ws = wb["Sheet1"]
for row in ws.iter_rows(min_row=1, max_row=51, max_col=13):
    for cell in row:
        v = cell.value
        if isinstance(v, ArrayFormula):
            print(f"{cell.coordinate}: ARRAY ref={v.ref} text={v.text!r}")
        elif isinstance(v, str) and v.startswith("="):
            print(f"{cell.coordinate}: {v!r}")
print("---- column widths / key styles ----")
for col in ["A","B","C","D","E","F","G","H","I","J","K","L","M"]:
    d = ws.column_dimensions[col]
    print(col, "width=", d.width)
print("---- header fills ----")
for cell in ["A1","B1","C1","E1","F1","I1","I13"]:
    c = ws[cell]
    print(cell, "value=", repr(c.value), "fill=", c.fill.fgColor.rgb if c.fill and c.fill.fgColor else None,
          "font_bold=", c.font.bold if c.font else None, "numfmt=", c.number_format)
