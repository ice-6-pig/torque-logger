import os, glob
from pypdf import PdfReader
src = r"c:\Users\omeon\.trae-cn\attachments"
dst = r"C:\Users\omeon\OneDrive\文档\Trae-CN\temp_20261205_01\_ref\pdf_txt"
os.makedirs(dst, exist_ok=True)
files = [f for f in os.listdir(src) if f.lower().endswith('.pdf')]
for f in files:
    name = f.split('_',1)[-1]
    name = name.split('_',1)[-1] if name.count('_')>=1 else name
    out = os.path.join(dst, os.path.splitext(name)[0] + '.txt')
    try:
        r = PdfReader(os.path.join(src,f))
        txt=[]
        for i,p in enumerate(r.pages,1):
            txt.append(f"\n===== PAGE {i} =====\n"+ (p.extract_text() or ""))
        open(out,'w',encoding='utf-8').write("".join(txt))
        print("OK", name, len(r.pages), len("".join(txt)))
    except Exception as e:
        print("ERR", name, e)
