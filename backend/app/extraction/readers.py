"""Readers accept bytes and a validated format only. No caller-controlled paths."""
import io, os, re, shutil, subprocess, tempfile, zipfile
from pathlib import Path
from decimal import Decimal
from PIL import Image, ImageOps
from defusedxml.ElementTree import fromstring
from openpyxl.utils import get_column_letter

LIMIT=20*1024*1024
MIME={'pdf':'application/pdf','jpg':'image/jpeg','png':'image/png','webp':'image/webp',
      'xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','xls':'application/vnd.ms-excel'}


def validate(data,ext):
    if not 0<len(data)<=LIMIT or ext not in MIME:
        raise ValueError
    if ext=='pdf':
        if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-2048:] or re.search(
                rb'/(JavaScript|JS|Launch|EmbeddedFile|OpenAction|AA|RichMedia)\b',data):
            raise ValueError
    elif ext=='xlsx':
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if len(z.filelist)>1500 or sum(i.file_size for i in z.filelist)>40*1024**2 or 'xl/workbook.xml' not in z.namelist():
                raise ValueError
            if any(re.search(r'vbaproject|externalLinks|embeddings|macrosheets',i,re.I) for i in z.namelist()):
                raise ValueError
    elif ext=='xls':
        if not data.startswith(bytes.fromhex('d0cf11e0a1b11ae1')) or b'W\x00o\x00r\x00k\x00b\x00o\x00o\x00k' not in data:
            raise ValueError
    else:
        with Image.open(io.BytesIO(data),formats=['JPEG','PNG','WEBP']) as im:
            if im.format!={'jpg':'JPEG','png':'PNG','webp':'WEBP'}[ext] or im.width*im.height>16000000 or getattr(im,'n_frames',1)!=1:
                raise ValueError
            im.verify()


def sheets(data,ext,*,preview=False):
    if ext=='xlsx':
        import openpyxl
        book=openpyxl.load_workbook(io.BytesIO(data),read_only=True,keep_links=False,data_only=False)
        if len(book.worksheets)>20:
            raise ValueError
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for sheet in book:
                if not sheet.max_row or not sheet.max_column or sheet.max_row*sheet.max_column>50000:
                    raise ValueError
                root=fromstring(z.read(sheet._worksheet_path))
                raw={c.get('r'):c.findtext('{*}v') for c in root.iterfind('.//{*}c') if c.get('t','n')=='n'}
                cells=[]
                for row in sheet:
                    for c in row:
                        if c.value is None or (not preview and c.data_type in ('f','e')):
                            continue
                        v=raw.get(c.coordinate) or str(c.value)
                        if c.is_date and hasattr(c.value,'isoformat'):
                            v=c.value.isoformat()
                        elif re.fullmatch('0+',c.number_format) and v.isdigit():
                            v=v.zfill(len(c.number_format))
                        cells.append((c.row,c.column,v,dict(worksheet=sheet.title,cell=c.coordinate)))
                yield cells,dict(worksheet=sheet.title,merged=[c.get('ref') for c in root.iterfind('.//{*}mergeCell')])
        book.close()
    else:
        import xlrd
        book=xlrd.open_workbook(file_contents=data,on_demand=True,formatting_info=True)
        if book.nsheets>20:
            raise ValueError
        for s in book.sheets():
            if s.nrows*s.ncols>50000:
                raise ValueError
            cells=[]
            for y in range(s.nrows):
                for x in range(s.ncols):
                    v=s.cell_value(y,x)
                    if v=='':
                        continue
                    value=format(Decimal(str(v)),'f') if isinstance(v,float) else str(v)
                    if preview and s.cell_type(y,x)==xlrd.XL_CELL_DATE:
                        value=xlrd.xldate_as_datetime(v,book.datemode).isoformat()
                    cells.append((y,x,value,dict(worksheet=s.name,cell=get_column_letter(x+1)+str(y+1))))
            yield cells,dict(worksheet=s.name,merged=s.merged_cells)


def recognize(image):
    import cv2
    import numpy as np
    image=ImageOps.exif_transpose(image).convert('L')
    image.thumbnail((2400,2400))
    a=cv2.medianBlur(np.array(ImageOps.autocontrast(image)),3)
    with tempfile.TemporaryDirectory() as tmp:
        path=str(Path(tmp)/'page.png')
        def run(args):
            return subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                  env=dict(os.environ,IQ_IMAGE=path),timeout=35,check=True).stdout.decode('utf-8-sig',errors='replace')
        Image.fromarray(a).convert('RGB').save(path)
        rotation=0
        if shutil.which('tesseract'):
            try:
                osd=run(['tesseract',path,'stdout','--psm','0'])
                rotation=int(re.search(r'Rotate: (\d+)',osd)[1])
                a=np.rot90(a,-rotation//90).copy()
            except (TypeError,subprocess.SubprocessError):
                pass
        edges=cv2.Canny(a,60,160)
        lines=cv2.HoughLinesP(edges,1,np.pi/360,80,minLineLength=max(50,a.shape[1]//8),maxLineGap=12)
        angles=[] if lines is None else [np.degrees(np.arctan2(y2-y,x2-x)) for x,y,x2,y2 in lines[:,0]]
        near=[x for x in angles if abs(x)<7]
        skew=float(np.median(near)) if len(near)>3 else 0
        h,w=a.shape
        if abs(skew)>.3:
            a=cv2.warpAffine(a,cv2.getRotationMatrix2D((w/2,h/2),skew,1),(w,h),borderValue=255)
        Image.fromarray(a).convert('RGB').save(path)
        if shutil.which('tesseract'):
            return run(['tesseract',path,'stdout','--psm','6']),'tesseract',rotation,skew
        if os.name=='nt':
            return run(['powershell.exe','-NoProfile','-NonInteractive','-Command',Path(__file__).with_name('windows.ps1').read_text()]),'windows-ocr',rotation,skew
        raise RuntimeError('OCR unavailable')


def pages(data,ext,mode='auto'):
    validate(data,ext)
    if ext in ('xls','xlsx'):
        for cells,meta in sheets(data,ext):
            yield cells,dict(meta,origin='spreadsheet',reader=ext)
        return
    pdf=None
    if ext=='pdf':
        from pypdf import PdfReader
        pdf=PdfReader(io.BytesIO(data))
        if pdf.is_encrypted or not 1<=len(pdf.pages)<=20:
            raise ValueError
    for n,page in enumerate(pdf.pages if pdf else [None],1):
        cells=[]
        if page is not None and mode!='ocr':
            def add(text,cm,tm,font,size):
                if text.strip():
                    cells.append((round(float(page.mediabox.height)-tm[5]-cm[5]),round(tm[4]+cm[4]),text.strip(),dict(page=n)))
            page.extract_text(visitor_text=add)
            if sum(len(x[2]) for x in cells)>30:
                yield cells,dict(page=n,origin='embedded_text',reader='pypdf')
                continue
        if mode=='native':
            yield [],dict(page=n,origin='printed',reader='needs-ocr')
            continue
        if pdf:
            with tempfile.TemporaryDirectory() as tmp:
                prefix=str(Path(tmp)/'render')
                subprocess.run(['pdftoppm','-f',str(n),'-l',str(n),'-singlefile','-scale-to','2100','-gray','-png','-',prefix],
                               input=data,timeout=25,check=True,stderr=subprocess.DEVNULL)
                with Image.open(prefix+'.png') as im:
                    result=recognize(im)
        else:
            with Image.open(io.BytesIO(data)) as im:
                result=recognize(im)
        text,reader,rotation,skew=result
        cells=[]
        for i,t in enumerate(text.splitlines()):
            if not t.strip():
                continue
            if reader=='windows-ocr':
                y,x,t=t.split('|',2)
                y,x=int(y),int(x)
                y=next((r[0] for r in cells if abs(r[0]-y)<14),y)
            else:
                y,x=i,0
            cells.append((y,x,t,dict(page=n)))
        yield cells,dict(
            page=n,origin='printed',reader=reader,rotation=rotation,skew=skew)

