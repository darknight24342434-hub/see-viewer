"""Read-only content renderer. Runs only inside the provider's bounded kill-on-close Job.
No Office automation, macros, network requests, user configuration, or global cache writes.
"""
import sys,os,time,io,json,struct,re,subprocess,zipfile,gzip,textwrap
from pathlib import Path
HOME=Path(__file__).resolve().parent
sys.path.insert(0,str(HOME/'deps'))
os.environ['PYTHONDONTWRITEBYTECODE']='1'
for variable in ['OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS']:
 os.environ[variable]='1'
from PIL import Image,ImageDraw,ImageFont,ImageOps
Image.MAX_IMAGE_PIXELS=40000000
MAX_FILE=512*1024*1024
MAX_XML=4*1024*1024
def usable_embedded_preview(image):
 """Reject blank/stale embedded previews, not legitimate uniform source images.

 Inspect at most 256x256 samples. Alpha is composited onto Explorer's white
 document background, so invisible RGB noise cannot make a blank preview valid.
 """
 if image.width<=0 or image.height<=0 or image.width*image.height>40000000:return False
 sample=image.copy();sample.thumbnail((256,256),Image.Resampling.NEAREST)
 if sample.mode in {'RGBA','LA'} or 'transparency' in sample.info:
  rgba=sample.convert('RGBA');background=Image.new('RGBA',rgba.size,'white');sample=Image.alpha_composite(background,rgba).convert('RGB')
 else:sample=sample.convert('RGB')
 if all(high-low<=4 for low,high in sample.getextrema()):return False
 low,high=sample.convert('L').getextrema()
 if high-low<=4:return False
 total=sample.width*sample.height;colors=sample.getcolors(total)
 if colors and max(count for count,color in colors)*100>=total*99:return False
 return True
def embedded_preview(data):
 try:
  with Image.open(io.BytesIO(data)) as image:
   if usable_embedded_preview(image):return image.copy()
 except Exception:pass
 return None
def readpart(z,name,limit=MAX_XML):
 info=z.getinfo(name)
 if info.file_size>limit or info.flag_bits&1:raise ValueError('oversize/encrypted ZIP entry')
 return z.read(info)
def xml(z,name):
 from xml.etree import ElementTree as ET
 b=readpart(z,name)
 if b'<!DOCTYPE' in b or b'<!ENTITY' in b:raise ValueError('DTD rejected')
 return ET.fromstring(b)
def texts(node):return [''.join(x.itertext()) for x in node.iter() if x.tag.split('}')[-1]=='t' and x.text]
def font(size):
 for name in ['msjh.ttc','segoeui.ttf','arial.ttf']:
  p=Path(os.environ.get('WINDIR',r'C:\Windows'))/'Fonts'/name
  if p.exists():return ImageFont.truetype(str(p),size)
 return ImageFont.load_default()
def page(title,lines,picture=None,grid=None):
 im=Image.new('RGB',(768,960),'white');d=ImageDraw.Draw(im)
 d.rectangle((0,0,767,90),fill='#103052');d.text((38,25),title[:42],font=font(32),fill='white')
 y=125
 if grid is not None:
  cols=5;cw=136;rh=65
  for row in range(min(10,len(grid))):
   for col in range(cols):
    x=38+cw*col;yy=y+rh*row;d.rectangle((x,yy,x+cw,yy+rh),outline='#9aa8b6',width=2)
    val=str(grid[row][col]) if col<len(grid[row]) else ''
    d.text((x+7,yy+15),val[:11],font=font(20),fill='#13263e')
 else:
  for line in lines[:36]:
   for chunk in textwrap.wrap(str(line).replace('\t','    '),width=42,replace_whitespace=False) or ['']:
    if y>870:break
    d.text((40,y),chunk,font=font(26),fill='#13263e');y+=41
   if y>870:break
 if picture is not None:
  picture=picture.convert('RGB');picture.thumbnail((680,430));im.paste(picture,((768-picture.width)//2,min(max(y+20,340),900-picture.height)))
 d.line((38,915,730,915),fill='#9aa8b6',width=2)
 return im
def office(path):
 with zipfile.ZipFile(path) as z:
  if len(z.infolist())>20000:raise ValueError('ZIP entry limit')
  names=z.namelist()
  for n in names:
   if n.startswith('docProps/thumbnail.') or n=='Thumbnails/thumbnail.png':
    preview=embedded_preview(readpart(z,n,32*1024*1024))
    if preview is not None:return preview
  if 'word/document.xml' in names:
   root=xml(z,'word/document.xml');lines=[''.join(texts(x)) for x in root.iter() if x.tag.split('}')[-1]=='p'];return page('Word document',lines)
  if 'xl/workbook.xml' in names:
   root=xml(z,'xl/workbook.xml');first=next(x for x in root.iter() if x.tag.split('}')[-1]=='sheet')
   rid=first.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id');rels=xml(z,'xl/_rels/workbook.xml.rels')
   target=next(x.get('Target') for x in rels if x.get('Id')==rid)
   import posixpath
   name=target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/'+target)
   strings=[]
   if 'xl/sharedStrings.xml' in names:strings=[''.join(texts(x)) for x in xml(z,'xl/sharedStrings.xml')]
   grid=[['']*5 for _ in range(10)]
   for cell in xml(z,name).iter():
    if cell.tag.split('}')[-1]!='c':continue
    ref=cell.get('r','');m=re.fullmatch(r'([A-Z]+)(\d+)',ref)
    if not m:continue
    col=0
    for ch in m[1]:col=col*26+ord(ch)-64
    row=int(m[2])-1;col-=1
    if row<0 or row>=10 or col>=5:continue
    values=[x.text or '' for x in cell if x.tag.split('}')[-1]=='v'];v=values[0] if values else ''.join(texts(cell))
    if cell.get('t')=='s' and v.isdigit():v=strings[int(v)] if int(v)<len(strings) else ''
    grid[row][col]=v
   return page('Excel: '+first.get('name','Sheet 1'),[],grid=grid)
  if 'ppt/presentation.xml' in names:
   root=xml(z,'ppt/presentation.xml');s=next(x for x in root.iter() if x.tag.split('}')[-1]=='sldId');rid=s.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
   rels=xml(z,'ppt/_rels/presentation.xml.rels');target=next(x.get('Target') for x in rels if x.get('Id')==rid)
   import posixpath
   name=target.lstrip('/') if target.startswith('/') else posixpath.normpath('ppt/'+target)
   root=xml(z,name);picture=None
   embed=next((x.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed') for x in root.iter() if x.tag.split('}')[-1]=='blip'),None)
   if embed:
    relname=posixpath.dirname(name)+'/_rels/'+posixpath.basename(name)+'.rels'
    for rel in xml(z,relname):
     if rel.get('Id')==embed and rel.get('TargetMode')!='External':
      img=posixpath.normpath(posixpath.dirname(name)+'/'+rel.get('Target'));picture=Image.open(io.BytesIO(readpart(z,img,32*1024*1024))).copy();break
   return page('PowerPoint - first slide',texts(root),picture=picture)
  if 'content.xml' in names:
   root=xml(z,'content.xml');lines=[''.join(x.itertext()) for x in root.iter() if x.tag.split('}')[-1] in {'p','h'}];return page('OpenDocument',lines)
 raise ValueError('Unsupported ZIP document')
def legacy(path):
 import olefile
 with olefile.OleFileIO(path) as ole:
  if ole.exists('\x05SummaryInformation'):
   props=ole.getproperties('\x05SummaryInformation');b=props.get(17)
   if isinstance(b,bytes):
    at=b.find(b'BM')
    if 0<=at<64:
     preview=embedded_preview(b[at:])
     if preview is not None:return preview
    # CF_DIB: clipboard header contains size + format before BITMAPINFOHEADER.
    for at in (8,12):
     if len(b)>at+40 and struct.unpack_from('<I',b,at)[0] in {40,108,124}:
      try:
       dib=b[at:];bits=struct.unpack_from('<H',dib,14)[0];colors=struct.unpack_from('<I',dib,32)[0];off=14+struct.unpack_from('<I',dib)[0]+(colors or (1<<bits if bits<=8 else 0))*4
       preview=embedded_preview(b'BM'+struct.pack('<IHHI',14+len(dib),0,0,off)+dib)
       if preview is not None:return preview
      except Exception:pass
  if ole.exists('Workbook') or ole.exists('Book'):
   import xlrd
   w=xlrd.open_workbook(str(path),on_demand=True);s=w.sheet_by_index(0);grid=[[s.cell_value(r,c) for c in range(min(5,s.ncols))] for r in range(min(10,s.nrows))];w.release_resources();return page('Excel: '+s.name,[],grid=grid)
  if ole.exists('WordDocument'):
   b=ole.openstream('WordDocument').read(16*1024*1024)
   if len(b)<0x1aa:raise ValueError('Short Word FIB')
   if struct.unpack_from('<H',b,10)[0]&0x100:raise ValueError('Encrypted Word document')
   table='1Table' if struct.unpack_from('<H',b,10)[0]&0x200 else '0Table'
   fc,lcb=struct.unpack_from('<II',b,0x1a2);t=ole.openstream(table);t.seek(fc);clx=t.read(min(lcb,MAX_XML));i=0
   while i<len(clx) and clx[i]==1:i+=3+struct.unpack_from('<H',clx,i+1)[0]
   if i>=len(clx) or clx[i]!=2:raise ValueError('Word piece table unavailable')
   size=struct.unpack_from('<I',clx,i+1)[0];pc=clx[i+5:i+5+size];n=(size-4)//12
   if n<1 or n>50000:raise ValueError('Word piece limit')
   parts=[]
   for j in range(min(n,128)):
    a,bb=struct.unpack_from('<II',pc,j*4);count=min(bb-a,4096);pos=struct.unpack_from('<I',pc,4*(n+1)+j*8+2)[0];compressed=bool(pos&0x40000000);pos&=0x3fffffff
    if compressed:pos//=2
    raw=b[pos:pos+count*(1 if compressed else 2)];parts.append(raw.decode('cp1252' if compressed else 'utf-16le','replace'))
   lines=''.join(parts).replace('\r','\n').replace('\x07',' | ').splitlines()
   if not any(x.strip() for x in lines):raise ValueError('Empty Word text')
   return page('Word document',lines)
  if ole.exists('PowerPoint Document'):
   b=ole.openstream('PowerPoint Document').read(32*1024*1024);lines=[]
   def atoms(start,end,depth=0):
    if depth>20:return
    at=start
    while at+8<=end:
     ver,kind,size=struct.unpack_from('<HHI',b,at);at+=8;stop=at+size
     if stop>end:break
     if ver&15==15:atoms(at,stop,depth+1)
     elif kind in {4000,4008}:lines.append(b[at:stop].decode('utf-16le' if kind==4000 else 'cp1252','replace'))
     at=stop
   atoms(0,len(b))
   if lines:return page('PowerPoint text',lines)
 raise ValueError('No usable OLE thumbnail or supported text')
def video(path,size,output):
 cfg=json.loads((HOME/'config.json').read_text('utf-8-sig'));ff=cfg['ffmpeg'];probe=cfg.get('ffprobe')
 flags=0x08000000;seconds=0
 if probe and Path(probe).exists():
  p=subprocess.run([probe,'-v','error','-show_entries','format=duration','-of','default=nw=1:nk=1',str(path)],capture_output=True,timeout=1.3,creationflags=flags)
  try:seconds=float(p.stdout.strip())*.1
  except ValueError:pass
 args=[ff,'-nostdin','-v','error','-threads','1','-protocol_whitelist','file,pipe,crypto,data','-ss',str(max(0,seconds)),'-i',str(path),'-frames:v','1','-an','-vf','scale='+str(size)+':'+str(size)+':force_original_aspect_ratio=decrease','-threads','1','-y',str(output)]
 p=subprocess.run(args,capture_output=True,timeout=4,creationflags=flags)
 if p.returncode!=0:raise ValueError('ffmpeg could not decode thumbnail')
 return Image.open(output).copy()
def psd_composite(path):
 with path.open('rb') as f:
  h=f.read(26);version=struct.unpack_from('>H',h,4)[0];channels,height,width,depth,mode=struct.unpack_from('>HIIHH',h,12)
  if version not in {1,2}:raise ValueError('Unsupported PSD version')
  n=struct.unpack('>I',f.read(4))[0];f.seek(n,1)
  n=struct.unpack('>I',f.read(4))[0];end=f.tell()+n
  while f.tell()+12<=end:
   sig=f.read(4)
   if sig!=b'8BIM':break
   rid=struct.unpack('>H',f.read(2))[0];nl=f.read(1)[0];f.read(nl)
   if (nl+1)%2:f.read(1)
   length=struct.unpack('>I',f.read(4))[0];pos=f.tell()
   if rid in {1033,1036} and 28<length<32*1024*1024:
    data=f.read(length)
    if struct.unpack_from('>I',data)[0]==1:
     preview=embedded_preview(data[28:])
     if preview is not None:return preview
   f.seek(pos+length+(length%2))
  if depth!=8 or mode not in {1,3} or width*height>40000000 or channels>4:raise ValueError('PSD composite limit/mode')
  f.seek(end);n=struct.unpack('>Q' if version==2 else '>I',f.read(8 if version==2 else 4))[0];f.seek(n,1)
  compression=struct.unpack('>H',f.read(2))[0];need=3 if mode==3 else 1;planes=[]
  if compression==0:
   for _ in range(min(channels,need)):planes.append(f.read(width*height))
  elif compression==1:
   rowfmt='I' if version==2 else 'H';unit=4 if version==2 else 2
   lengths=struct.unpack('>'+str(height*channels)+rowfmt,f.read(height*channels*unit))
   for c in range(min(channels,need)):
    plane=bytearray()
    for y in range(height):
     packed=f.read(lengths[c*height+y]);row=bytearray();i=0
     while i<len(packed) and len(row)<width:
      control=packed[i];i+=1
      if control<=127:count=control+1;row.extend(packed[i:i+count]);i+=count
      elif control>=129:count=257-control;row.extend(packed[i:i+1]*count);i+=1
     if len(row)!=width:raise ValueError('Corrupt PSD RLE')
     plane.extend(row)
    planes.append(bytes(plane))
  elif compression in {2,3}:
   import zlib
   count=width*height*channels;decoder=zlib.decompressobj();data=bytearray()
   while not decoder.eof:
    chunk=f.read(65536)
    if not chunk:break
    data.extend(decoder.decompress(chunk,count+1-len(data)))
    if len(data)>count:raise ValueError('PSD ZIP expansion limit')
   if len(data)!=count or not decoder.eof:raise ValueError('Corrupt PSD ZIP')
   if compression==3:
    for at in range(0,len(data),width):
     for x in range(1,width):data[at+x]=(data[at+x]+data[at+x-1])&255
   for c in range(need):planes.append(bytes(data[c*width*height:(c+1)*width*height]))
  else:raise ValueError('Unsupported PSD composite compression')
  if len(planes)<need or any(len(x)!=width*height for x in planes):raise ValueError('PSD composite unavailable')
  ims=[Image.frombytes('L',(width,height),x) for x in planes]
  return Image.merge('RGB',ims) if need==3 else ims[0].convert('RGB')
def render(path,size,output):
 if not 0<path.stat().st_size<=MAX_FILE:raise ValueError('file size limit')
 with path.open('rb') as source:head=source.read(32)
 ext=path.suffix.lower()
 if head.startswith(b'PK\x03\x04'):return office(path)
 if head.startswith(b'\xd0\xcf\x11\xe0'):return legacy(path)
 if head.startswith(b'8BPS'):return psd_composite(path)
 if head[:4]==b'\x00\x00\x02\x00':
  data=bytearray(path.read_bytes());struct.pack_into('<H',data,2,1)
  for i in range(struct.unpack_from('<H',data,4)[0]):struct.pack_into('<HH',data,6+i*16+4,1,32)
  return Image.open(io.BytesIO(data)).convert('RGB')
 if ext in {'.txt','.md','.rtf'} or head.startswith(b'{\\rtf'):
  with path.open('rb') as source:data=source.read(65536)
  if data.startswith((b'\xff\xfe',b'\xfe\xff')):txt=data.decode('utf-16','replace')
  else:
   try:txt=data.decode('utf-8-sig')
   except UnicodeDecodeError:txt=data.decode('cp950','replace')
  if txt.startswith('{\\rtf'):
   txt=re.sub(r"\\'([0-9a-fA-F]{2})",lambda m:bytes.fromhex(m[1]).decode('cp1252'),txt)
   txt=re.sub(r'\\u(-?\d+)\??',lambda m:chr(int(m[1])%65536),txt);txt=txt.replace('\\par','\n');txt=re.sub(r'\\[a-zA-Z]+-?\d* ?','',txt);txt=txt.replace('{','').replace('}','')
  return page('Text document',txt.splitlines())
 if ext in {'.svg','.svgz'} or head.lstrip().startswith(b'<svg'):
  data=path.read_bytes()
  if ext=='.svgz' or data[:2]==b'\x1f\x8b':
   with gzip.open(path,'rb') as f:data=f.read(MAX_XML+1)
  if len(data)>MAX_XML or b'<!ENTITY' in data or b'<!DOCTYPE' in data:raise ValueError('SVG limit')
  # SVG links cannot read other files or network resources.
  if re.search(rb'(?:href\s*=\s*["\'](?!#|data:)|url\(\s*(?!#|data:))',data,re.I):raise ValueError('External SVG resource')
  from xml.etree import ElementTree as ET
  root=ET.fromstring(data)
  if 'font-family' not in root.attrib:root.set('font-family','sans-serif')
  data=ET.tostring(root,encoding='utf-8')
  import fitz
  with fitz.open(stream=data,filetype='svg') as doc:
   page0=doc[0];factor=size/max(page0.rect.width,page0.rect.height);pix=page0.get_pixmap(matrix=fitz.Matrix(factor,factor),alpha=False)
   return Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
 if head.startswith(b'%PDF'):
  import fitz
  with fitz.open(path) as doc:
   page0=doc[0];pix=page0.get_pixmap(matrix=fitz.Matrix(size/max(page0.rect.width,page0.rect.height),size/max(page0.rect.width,page0.rect.height)),alpha=False);return Image.frombytes('RGB',(pix.width,pix.height),pix.samples)
 try:
  if ext in {'.heic','.heif','.hif'}:
   from pillow_heif import register_heif_opener
   register_heif_opener()
  if ext=='.jxl':import pillow_jxl
  if head[:4]==b'\x76\x2f\x31\x01':ext='.exr'
  if head.startswith((b'#?RADIANCE',b'#?RGBE')):ext='.hdr'
  if ext in {'.exr','.hdr','.jxr'}:
   import imagecodecs,numpy as np
   func={'.exr':imagecodecs.exr_decode,'.hdr':imagecodecs.rgbe_decode,'.jxr':imagecodecs.jpegxr_decode}[ext];ar=func(path.read_bytes())
   if ar.dtype.kind=='f':ar=(np.clip(ar,0,1)**(1/2.2)*255).astype('uint8')
   return Image.fromarray(ar)
  with Image.open(path) as im:
   im.thumbnail((size,size));return ImageOps.exif_transpose(im).convert('RGB').copy()
 except Exception:pass
 try:
  import rawpy
  with rawpy.imread(str(path)) as raw:
   try:
    t=raw.extract_thumb()
    if t.format==rawpy.ThumbFormat.JPEG:return Image.open(io.BytesIO(t.data)).copy()
    return Image.fromarray(t.data)
   except (rawpy.LibRawNoThumbnailError,rawpy.LibRawUnsupportedThumbnailError):return Image.fromarray(raw.postprocess(half_size=True,use_camera_wb=True))
 except Exception:pass
 return video(path,size,output)
def main():
 source,output,size,gate=sys.argv[1:5];gate=Path(gate)
 for _ in range(200):
  if gate.exists():break
  time.sleep(.01)
 else:return 2
 try:
  im=render(Path(source),min(1024,int(size)),Path(output))
  if im is None:return 3
  im.thumbnail((int(size),int(size)));im.convert('RGB').save(output,'PNG');return 0
 except Exception:
  try:
   if json.loads((HOME/'config.json').read_text('utf-8-sig')).get('diagnostic',False):
    import traceback
    Path(output+'.error').write_text(traceback.format_exc()[-12000:],'utf-8')
  except (OSError,ValueError):pass
  return 1
if __name__=='__main__':sys.exit(main())
