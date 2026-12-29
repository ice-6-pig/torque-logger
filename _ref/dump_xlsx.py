# -*- coding: utf-8 -*-
import sys
import openpyxl

files = [
    r"c:\Users\omeon\.trae-cn\attachments\6ee60275-f099-43e7-8635-c402f4c26e09_5896f4d0-e955-45e0-a7d5-98fe33becf70_cmk测试表-1NM.xlsx",
    r"c:\Users\omeon\.trae-cn\attachments\30391523-28fe-4828-8d6e-a1fa8eb11a10_63211d03-e9e4-4a77-87c4-31605edb94bc_Cmk测试数据整理工具表.xlsx",
]

for path in files:
    print("=" * 100)
    print("FILE:", path)
    wb_f = openpyxl.load_workbook(path, data_only=False)
    wb_v = openpyxl.load_workbook(path, data_only=True)
    print("SHEETS:", wb_f.sheetnames)
    for ws in wb_f.worksheets:
        print("-" * 90)
        print(f"SHEET: {ws.title}  dims={ws.dimensions} max_row={ws.max_row} max_col={ws.max_column}")
        wsv = wb_v[ws.title]
        # print merged
        print("MERGED:", [str(r) for r in ws.merged_cells.ranges][:40])
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 80), max_col=min(ws.max_column, 30)):
            for cell in row:
                f = cell.value
                if f is None:
                    continue
                v = wsv[cell.coordinate].value
                if isinstance(f, str) and f.startswith("="):
                    print(f"  {cell.coordinate}: FORMULA {f!r}  -> {v!r}")
                else:
                    print(f"  {cell.coordinate}: {f!r}")
