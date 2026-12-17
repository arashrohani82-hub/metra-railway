"""Bounded document reader. Invoked in a separate process without service credentials."""
import io, json, os, re, sys, time, subprocess, zipfile, resource
from xml.etree import ElementTree as ET

def read(data, ext):
    start=time.monotonic()
    pages=[]
    partial=False
    remaining=1500000
    def add(label,text):
        nonlocal remaining,partial
        text=' '.join(text.replace('\x00',' ').split())
        if len(text)>remaining: partial=True
        if text and remaining:
            pages.append([str(label),text[:remaining]])
            remaining-=len(pages[-1][1])
    def ocr(img):
        if img.width*img.height>24000000: raise ValueError()
        img.thumbnail((2400,2400))
        buf=io.BytesIO()
        img.convert('RGB').save(buf,'PNG')
        return subprocess.run(['tesseract','stdin','stdout','-l','fra+eng'],input=buf.getvalue(),
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=10,check=True).stdout.decode('utf8','replace')
    try:
        if data.startswith(b'%PDF') or ext=='pdf':
            import pypdfium2 as pdf
            doc=pdf.PdfDocument(data)
            for i in range(len(doc)):
                if i>=600 or remaining<=0 or time.monotonic()-start>32:
                    partial=True
                    break
                page=doc[i]
                try:
                    tp=page.get_textpage()
                    s=tp.get_text_bounded()
                    tp.close()
                    if len(re.sub(r'\W','',s))<25:
                        try:
                            bitmap=page.render(scale=min(3,2300/max(page.get_size())))
                            scanned=ocr(bitmap.to_pil())
                            bitmap.close()
                            if len(scanned.strip())>len(s.strip()): s=scanned
                        except Exception: partial=True
                    add(i+1,s)
                except Exception: partial=True
                finally: page.close()
        elif ext in ('png','jpg','jpeg','tiff','tif','webp','bmp'):
            from PIL import Image,ImageOps
            img=Image.open(io.BytesIO(data))
            for i in range(getattr(img,'n_frames',1)):
                if time.monotonic()-start>32:
                    partial=True
                    break
                img.seek(i)
                if img.width*img.height>24000000: raise ValueError()
                add(i+1,ocr(ImageOps.exif_transpose(img)))
        elif ext in ('xlsx','docx','pptx'):
            z=zipfile.ZipFile(io.BytesIO(data))
            if sum(f.file_size for f in z.infolist())>60000000: raise ValueError()
            if ext=='xlsx':
                import openpyxl
                wb=openpyxl.load_workbook(io.BytesIO(data),read_only=True,data_only=True,keep_links=False)
                for ws in wb:
                    for i,row in enumerate(ws.values,1):
                        if i>25000 or not remaining or time.monotonic()-start>32:
                            partial=True
                            break
                        add(ws.title+' · '+str(i),' '.join(str(v) for v in row if v is not None))
            else:
                for path in z.namelist():
                    if path=='word/document.xml' or re.fullmatch(r'ppt/slides/slide\d+\.xml',path):
                        xml=z.read(path)
                        if b'<!DOCTYPE' in xml: raise ValueError()
                        root=ET.fromstring(xml)
                        add('Word' if path.startswith('word') else path.split('/')[-1][:-4],
                            ' '.join(n.text or '' for n in root.iter() if n.tag.endswith('}t')))
        elif ext in ('txt','md','csv','tsv','log'):
            try: s=data.decode('utf-8-sig')
            except UnicodeError: s=data.decode('cp1252','replace')
            add('Text',s)
    except Exception: partial=True
    return dict(pages=pages,status=('partial' if partial else 'full') if pages else 'empty')

if __name__=='__main__':
    resource.setrlimit(resource.RLIMIT_AS,(768*1024**2,)*2)
    resource.setrlimit(resource.RLIMIT_CPU,(40,40))
    print(json.dumps(read(sys.stdin.buffer.read(20000001),sys.argv[1]),ensure_ascii=False))
