#!/usr/bin/env python3
"""Regenerate the 100 review drafts from checked-in meeting videos and captions."""
import csv, os, re, subprocess, sys, tempfile
from pathlib import Path
from PIL import Image,ImageDraw,ImageFont
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/'pipeline'))
from cut_graphics import parse_vtt, caption_events
OUT=ROOT/'artifacts'/'drive-ad-drafts'
FF=os.environ.get('FFMPEG','ffmpeg')
SOURCES=[
 ('mar9_cut.mp4','19tQtLA8klo','CITY COUNCIL','MARCH 9, 2026',16355,110,11,('PUBLIC','COMMENT'),'WHAT SHOULD PUBLIC COMMENT LOOK LIKE?'),
 ('mar9_return.mp4','19tQtLA8klo','CITY COUNCIL','MARCH 9, 2026',20870,120,12,('ON THE','RECORD'),'HEAR THE MEETING FOR YOURSELF.'),
 ('apr27_first.mp4','y9vnXtjZpR0','CITY COUNCIL','APRIL 27, 2026',8310,115,11,('PUBLIC','COMMENT'),'WHAT SHOULD PUBLIC COMMENT LOOK LIKE?'),
 ('apr27_nine.mp4','y9vnXtjZpR0','CITY COUNCIL','APRIL 27, 2026',13290,110,11,('POINT','OF ORDER'),'HOW SHOULD THE RULES BE APPLIED?'),
 ('apr27_pileon.mp4','y9vnXtjZpR0','CITY COUNCIL','APRIL 27, 2026',11385,155,15,('POINT','OF ORDER'),'HOW SHOULD THE RULES BE APPLIED?'),
 ('apr27_hand.mp4','y9vnXtjZpR0','CITY COUNCIL','APRIL 27, 2026',9805,155,15,('PUBLIC','COMMENT'),'WHAT SHOULD PUBLIC COMMENT LOOK LIKE?'),
 ('apr27_1301.mp4','y9vnXtjZpR0','CITY COUNCIL','APRIL 27, 2026',10870,80,8,('ON THE','RECORD'),'HEAR THE MEETING FOR YOURSELF.'),
 ('moody_swap.mp4','tUTtHJp87Iw','COMMITTEE OF THE WHOLE','JANUARY 14, 2026',1670,80,7,('CITY','PRIORITIES'),'WHAT SHOULD THE CITY PRIORITIZE?'),
 ('nemecek_quote.mp4','tUTtHJp87Iw','COMMITTEE OF THE WHOLE','JANUARY 14, 2026',2830,120,10,('CITY','BUILDINGS'),'WHAT SHOULD THE CITY PRIORITIZE?'),]
def stamp(s): return f'{int(s//3600):02d}:{int(s%3600//60):02d}:{s%60:06.3f}'
def background(ad,p):
 im=Image.new('RGB',(1080,1350),'#050811');d=ImageDraw.Draw(im)
 def f(n): return ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',n)
 r=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',20)
 d.rectangle((64,52,80,68),fill='#e11d2a');d.text((98,45),'THE REAL WINDY CITY',font=f(25),fill='white')
 d.text((64,102),ad['title'][0],font=f(72),fill='white');d.rectangle((58,191,830,274),fill='#e11d2a')
 d.text((64,185),ad['title'][1],font=f(72),fill='white');d.text((64,915),'ON THE RECORD',font=f(25),fill='#fbbf24')
 d.text((64,949),ad['body']+'  |  '+ad['date'],font=f(22),fill='#cbd5e1');d.line((64,1155,1016,1155),fill='#e11d2a',width=3)
 d.text((64,1178),ad['question'],font=f(24),fill='#fbbf24');d.text((64,1225),'CITY MEETING VIDEO  |  MACHINE CAPTIONS',font=f(21),fill='#cbd5e1')
 d.text((64,1264),'FULL MEETING: youtube.com/watch?v='+ad['yt'],font=r,fill='#94a3b8');im.save(p)
HEADER=r'''[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1350
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: cap,DejaVu Sans,38,&H00FFFFFF,&H0024BFFB,&H00050811,&H00050811,-1,0,0,0,100,100,0,0,1,1,0,7,64,64,997,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
'''
def main():
 OUT.mkdir(parents=True,exist_ok=True); ads=[]
 for file,yt,body,date,start,duration,n,title,question in SOURCES:
  cues=parse_vtt(ROOT/'pipeline/cut_captions'/(yt+'.en.vtt')); bounds=[start+0.3]
  for j in range(1,n):
   target=start+duration*j/n
   candidates=[s for s,e,text in cues if abs(s-target)<2 and s-bounds[-1]>5 and start+duration-s>5]
   bounds.append(round(min(candidates,key=lambda s:abs(s-target)) if candidates else target,3))
  bounds.append(start+duration-0.3)
  for a,b in zip(bounds,bounds[1:]):
   ads.append(dict(id=f'ad-{len(ads)+1:03}',file=file,yt=yt,body=body,date=date,base=start,start=a,end=b,title=title,question=question))
 assert len(ads)==100
 rows=[]
 with tempfile.TemporaryDirectory(prefix='rwc-drive-') as tmp:
  tmp=Path(tmp)
  for ad in ads:
   cues=parse_vtt(ROOT/'pipeline/cut_captions'/(ad['yt']+'.en.vtt'))
   cues=[(s,e,re.sub(r'\b(Mr|Ms|Mrs|Dr)\.\s+[A-Z][a-z]+',r'\1. [Name]',x).replace('ChatGBT','ChatGPT')) for s,e,x in cues]
   filtered=[x for x in cues if x[1]>ad['start'] and x[0]<ad['end']]
   ass=tmp/'caption.ass'; png=tmp/'bg.png';background(ad,png)
   ass.write_text(HEADER+'\n'.join(caption_events(cues,ad['start'],ad['end'],width=39,max_words=13)))
   out=OUT/(ad['id']+'.mp4');dur=ad['end']-ad['start']
   if not out.exists():
    vf=f'[0:v]scale=1080:608:force_original_aspect_ratio=decrease,pad=1080:608:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps=30[c];[1:v][c]overlay=0:292:shortest=1,ass={ass},format=yuv420p[v]'
    subprocess.run([FF,'-y','-loglevel','error','-ss',str(ad['start']-ad['base']),'-t',str(dur),'-i',str(ROOT/'pipeline/videos'/ad['file']),'-loop','1','-framerate','30','-i',str(png),'-filter_complex',vf,'-map','[v]','-map','0:a:0','-t',str(dur),'-c:v','libx264','-preset','veryfast','-crf','25','-threads','2','-c:a','aac','-b:a','112k','-ar','48000','-movflags','+faststart',str(out)],check=True)
   rows.append([ad['id'],ad['body'],ad['date'],ad['file'],stamp(ad['start']),stamp(ad['end']),'https://www.youtube.com/watch?v='+ad['yt']+'&t='+str(int(ad['start'])),' / '.join(re.sub(r'\s+',' ',x[2]).strip() for x in filtered)])
   print(f"Rendered {ad['id']}",flush=True)
 with (OUT/'ad-review-manifest.csv').open('w',newline='',encoding='utf8') as f:
  w=csv.writer(f);w.writerow(['id','meeting','date','local_source','archive_start','archive_end','full_meeting_link','machine_caption_review']);w.writerows(rows)
 print('DONE',flush=True)
if __name__=='__main__':main()
