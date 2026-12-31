"""Generate two fictional reviewer samples from the hosted web directory."""
from pathlib import Path
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.colors import HexColor
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from pypdf import PdfReader
import os

assets = Path('reviewer-assets')
assets.mkdir(exist_ok=True)
W,H = A4
for name, font in [('Body','arial'), ('Bold','arialbd'), ('Title','georgia')]:
    face=TTFont(name, str(Path(os.environ.get('WINDIR','C:/Windows'))/'Fonts'/(font+'.ttf')))
    if name!='Title':
        assert 0x20b9 in face.face.charWidths
    pdfmetrics.registerFont(face)
ink, rust, gray, line, cream = '#192639','#a6401e','#53606c','#dfdcd4','#faf6ef'
L,R=42,W-42

def text(x,y,val,size=11,font='Body',color=ink,right=False):
    width=pdfmetrics.stringWidth(val,font,size)
    assert (x-width>=L-1 if right else x+width<=R+1),val
    c.setFillColor(HexColor(color))
    c.setFont(font,size)
    (c.drawRightString if right else c.drawString)(x,H-y,val)
def rule(y,start=L,stop=R,col=line):
    c.setStrokeColor(HexColor(col))
    c.setLineWidth(.8)
    c.line(start,H-y,stop,H-y)
def panel(y,h,color):
    c.setFillColor(HexColor(color))
    c.roundRect(L,H-y-h,R-L,h,6,stroke=0,fill=1)
def tag(x,y,s):
    text(x,y,s,9,'Bold',rust)
def link(x,y,s,url):
    text(x,y,s,10,'Bold',rust)
    w=pdfmetrics.stringWidth(s,'Bold',10)
    c.linkURL(url,(x,H-y-3,x+w,H-y+10),relative=0)
    rule(y+2,x,x+w,rust)
def start(filename,title,kind):
    global c
    c=Canvas(str(assets/filename),pagesize=A4,invariant=1)
    c.setTitle('Cheetsheet | '+title)
    c.setAuthor('Cheetsheet')
    c.drawImage('public/brand/wordmark.png',L,H-65,158,158*50/335,mask='auto')
    text(R,57,kind,9,'Bold',rust,True)
    rule(83)
def finish(filename,checks):
    rule(771)
    link(L,796,'cheetsheet.tech','https://cheetsheet.tech')
    link(155,796,'contact@cheetsheet.tech','mailto:contact@cheetsheet.tech')
    text(R,796,'1  /  1',10,'Bold',gray,True)
    c.showPage()
    c.save()
    page,=PdfReader(assets/filename).pages
    words=page.extract_text()
    for val in checks:
        assert val in words, val
    print(filename, '1 page, text verified')

invoice='Cheetsheet-Sample-Invoice.pdf'
start(invoice,'Sample invoice','PRO MEMBERSHIP    /    INR')
text(L,138,'Sample invoice',32,'Title')
text(R,117,'CS-PRO-SAMPLE-001',12,'Bold',ink,True)
text(R,137,'1 January 2027',10,'Body',gray,True)
panel(161,44,cream)
text(56,188,'For review only. No payment was collected and no membership was activated.',11,'Bold',rust)
for x,caption,name,email in [(L,'ISSUED BY','Cheetsheet','contact@cheetsheet.tech'),(320,'BILL TO  /  EXAMPLE','Sample Learner','learner@example.org')]:
    tag(x,240,caption)
    text(x,263,name,13,'Bold')
    text(x,281,email,10,'Body',gray)
panel(314,33,ink)
for x,title in [(56,'Description'),(329,'Qty'),(431,'Unit price'),(539,'Amount')]:
    text(x,335,title,10,'Bold','#ffffff',x!=56)
text(56,374,'Cheetsheet Pro · 30 days',12,'Bold')
text(56,393,'1,000 extra video minutes · One-time plan',10,'Body',gray)
for x,val in [(329,'1'),(431,'₹100.00'),(539,'₹100.00')]:
    text(x,374,val,11,'Body',ink,True)
rule(413)
text(56,447,'Delivery',10,'Bold')
text(56,465,'Access starts in the learner’s account',10,'Body',gray)
text(56,481,'after payment confirmation.',10,'Body',gray)
text(315,448,'Sample total',11,'Bold')
text(539,448,'₹100.00',16,'Bold',ink,True)
rule(463,315,539)
text(315,486,'Amount due now',10,'Body',gray)
text(539,486,'₹0.00',11,'Bold',ink,True)
rule(518)
text(L,555,'What Pro includes',17,'Title')
text(L,580,'1,000 additional minutes for videos up to 3 hours, plus the usual daily free allowance.',11)
text(L,599,'Unused minutes expire after 30 days. There is no automatic renewal.',11)
text(L,639,'Refunds',17,'Title')
text(L,664,'Request a full refund within 7 days of payment if you have used no Pro minutes.',11)
text(L,683,'We review duplicate payments and missing access separately.',11)
link(L,706,'Read the refund policy','https://cheetsheet.tech/refunds')
text(L,749,'Illustrative sample only. This document is neither a tax invoice nor proof of payment.',10,'Body',gray)
finish(invoice,['₹100.00','₹0.00','CS-PRO-SAMPLE-001','7 days','learner@example.org','Sample invoice','1,000','30 days','Cheetsheet Pro'])

notes='Cheetsheet-Sample-Notes.pdf'
start(notes,'Working together','REVISION NOTES    /    SAMPLE')
tag(L,124,'QUANTITATIVE APTITUDE     /     TIME AND WORK')
text(L,171,'Working together',34,'Title')
text(L,203,'Two pumps fill the same tank. How long will they take if both run at once?',13)
panel(233,94,cream)
tag(59,260,'KEY IDEA')
text(59,286,'Add the rates at which the pumps fill the tank, then take the reciprocal.',12,'Bold')
text(59,307,'Assume the tank starts empty, the flow is constant and there are no leaks.',11,'Body',gray)
for i,(label,desc,eq) in enumerate([
    ('Find each hourly rate','Pump A fills the tank in 6 hours. Pump B takes 3 hours.','A fills 1/6 of the tank per hour. B fills 1/3.'),
    ('Combine the rates','Use a common denominator to add the fractions.','1/6 + 1/3 = 1/6 + 2/6 = 1/2 tank per hour'),
    ('Convert the rate to time','The pumps fill half a tank each hour. A full tank takes two hours.','1 tank ÷ (1/2 tank per hour) = 2 hours')]):
    y=372+99*i
    tag(L,y,'0'+str(i+1))
    text(78,y,label,18,'Title')
    text(78,y+25,desc,11)
    text(78,y+46,eq,11,'Bold',rust)
    rule(y+68)
text(L,680,'Quick check',18,'Title')
text(L,705,'If two identical pumps each need 8 hours to fill a tank, how long do they take together?',11)
text(L,730,'4 hours. Their combined rate is 1/8 + 1/8 = 1/4 tank per hour.',11,'Bold',rust)
finish(notes,['Working together','2 hours','4 hours'])
