# /// script
# requires-python = ">=3.10"
# dependencies = ["lxml", "ezdxf"]
# ///
"""drc: the wirebond.svg reference checker. Writes, checks, places and exports .wb.svg files; wbsvg uses it.

Part of wirebond.svg: https://github.com/anfroholic/wirebond.svg. (c) Andrew Wingate, MIT licence.
Every file it writes says so: a comment and <metadata> in a .wb.svg, a custom property in a DXF.

It reads files through wbsvg's reader, so it takes any number of die, turned die, stacked die and die-to-die wires.
Copy it anywhere with wbsvg.py beside it. Run it, or import it:

    python drc.py check board.wb.svg          # needs lxml
    python drc.py place board.wb.svg          # how far each die can move or turn before a check fails
    python drc.py export board.wb.svg out     # out.bondlist.csv, out.fiducials.csv, out.dxf; also needs ezdxf
    uv run drc.py check board.wb.svg          # the same, with uv fetching lxml and ezdxf from the header above

    import drc
    m = drc.rd("board.wb.svg")                # a dict: die, dies, pads, lands, wires, prof, stack, seal, and fid, tol, board if present
    res, errors = drc.check(m)
    drc.seal("board.wb.svg")                  # stamp a file written some other way with its seal, in place
"""
import math, re, csv, sys, hashlib, copy, json, os
from lxml import etree as ET
WB="urn:wbsvg:0.2"; SVG="http://www.w3.org/2000/svg"; INK="http://www.inkscape.org/namespaces/inkscape"; XL="http://www.w3.org/1999/xlink"
q=lambda a:f"{{{WB}}}{a}"
def n(v):
    s=f"{v:.3f}".rstrip('0').rstrip('.'); return '0' if s in('-0','') else s
# ---- geometry --------------------------------------------------------------
def tok(s,span):
    if s.endswith('%'): return float(s[:-1])/100*span
    return float(s)
def loop(moves,span,dz):
    "x,z polyline from first bond; final segment is straight to second bond (x=span,z=dz)"
    pts=[(0.0,0.0)];x=z=0.0
    for m in moves.split():
        v,h=m.split('/'); z+=float(v); x+=tok(h,span); pts.append((x,z))
    pts.append((span,dz)); return pts
def z_at(pts,x):
    for (a,b),(c,d) in zip(pts,pts[1:]):
        if a<=x<=c and c>a: return b+(d-b)*(x-a)/(c-a)
    return pts[-1][1]
def plen(pts): return sum(math.dist(a,b) for a,b in zip(pts,pts[1:]))
# ---- fiducials ---------------------------------------------------------------
def pathpts(d):
    "corner points of a straight-segment path (M L H V Z, either case)"
    t=re.findall(r"[A-Za-z]|-?\d+(?:\.\d+)?",d);i=0;x=y=0.0;sx=sy=0.0;c='M';out=[]
    while i<len(t):
        if t[i].isalpha(): c=t[i];i+=1
        if c in 'Zz': x,y=sx,sy;c='L' if c=='Z' else 'l';continue
        rel=c.islower();C=c.upper()
        if C in 'ML': a,b=float(t[i]),float(t[i+1]);i+=2;x,y=(x+a,y+b) if rel else (a,b)
        elif C=='H': a=float(t[i]);i+=1;x=x+a if rel else a
        elif C=='V': b=float(t[i]);i+=1;y=y+b if rel else b
        else: raise ValueError(f"fiducial path: {c} is not allowed, only straight segments")
        if C=='M': sx,sy=x,y;c='l' if rel else 'L'
        out.append((x,y))
    return out
def fbox(f):
    "bounding box of a fiducial's drawn geometry, in its own frame, stroke ignored"
    s=f.get('shape','circle')
    if s=='circle': r=f['d']/2;return (f['x']-r,f['y']-r,f['x']+r,f['y']+r)
    if s=='rect': return (f['x'],f['y'],f['x']+f['w'],f['y']+f['h'])
    if s=='path': P=pathpts(f['path']);X=[p[0] for p in P];Y=[p[1] for p in P];return (min(X),min(Y),max(X),max(Y))
    B=[fbox(c) for c in f['parts']];return (min(b[0] for b in B),min(b[1] for b in B),max(b[2] for b in B),max(b[3] for b in B))
def fref(f,m):
    "reference point in board (file) coordinates: the centre of the bounding box, moved out of the die frame if it's in one"
    a,b,c,e=fbox(f);x,y=(a+c)/2,(b+e)/2
    if f.get('frame','board')=='board': return (x,y)
    return to_board(die_named(m,f['frame']),x,y)
# ---- die frames --------------------------------------------------------------
# A die's own frame is its GDS: y up, origin at the outline's lower-left corner. On the board, x is right and y down.
# tx, ty is where the die's origin sits on the board, and rot how far it is turned, anticlockwise seen from above.
def dies(m): return m.get('dies') or [m['die']]
def die_named(m,name):
    "a die by name; the first die when no die has that name"
    return next((d for d in dies(m) if d['name']==name),m['die'])
def pad_die(m,ref): return die_named(m,ref.split('.',1)[0])
def pad_ref(m,p): return f"{p.get('die',m['die']['name'])}.{p['name']}"
def _cs(r):
    "cos and sin of a turn in degrees, exact at quarter turns"
    q=r%360
    if q%90==0: return {0:(1.0,0.0),90:(0.0,1.0),180:(-1.0,0.0),270:(0.0,-1.0)}[int(q)]
    t=math.radians(r); return (math.cos(t),math.sin(t))
def dmat(d):
    "the die frame to the board, as an SVG matrix(a b c d e f): x' = a x + c y + e, y' = b x + d y + f"
    c,s=_cs(d.get('rot',0)); return (c,-s,-s,-c,d['tx'],d['ty'])
def to_board(d,x,y):
    a,b,c,e,f,g=dmat(d); return (a*x+c*y+f,b*x+e*y+g)
def from_board(d,X,Y):
    c,s=_cs(d.get('rot',0)); u,v=X-d['tx'],Y-d['ty']; return (c*u-s*v,-s*u-c*v)
def square(d): return d.get('rot',0)%90==0
def dbox(d):
    "a die's outline on the board, as x0, y0, x1, y1: exact for a die square to the board, else the box round it"
    P=[to_board(d,x,y) for x,y in ((0,0),(d['w'],0),(d['w'],d['h']),(0,d['h']))]
    return (min(p[0] for p in P),min(p[1] for p in P),max(p[0] for p in P),max(p[1] for p in P))
def dcentre(d): return to_board(d,d['w']/2,d['h']/2)
def in_frame(d,b):
    """a board box (x0, y0, x1, y1), and die d's outline, in one frame: the board's for a die square to it, else the die's,
    the box becoming the box round its corners there. Either way the outline is a box."""
    if square(d): return b,dbox(d)
    P=[from_board(d,x,y) for x in (b[0],b[2]) for y in (b[1],b[3])]
    return (min(p[0] for p in P),min(p[1] for p in P),max(p[0] for p in P),max(p[1] for p in P)),(0,0,d['w'],d['h'])
def exit_at(d,px,py,ux,uy):
    "how far from px, py along ux, uy a straight run leaves die d's outline, going forward; None if it never does"
    if square(d): x0,y0,x1,y1=dbox(d)
    else: c,s=_cs(d['rot']); px,py=from_board(d,px,py); ux,uy=c*ux-s*uy,-s*ux-c*uy; x0,y0,x1,y1=0,0,d['w'],d['h']
    ts=[(a-b)/c for a,b,c in((x0,px,ux),(x1,px,ux),(y0,py,uy),(y1,py,uy)) if abs(c)>1e-9]
    pos=[t for t in ts if t>0]
    return min(pos) if pos else None
def clip(d,a,b):
    "the stretch of the straight run a to b over die d's outline, as (s0, s1) from a, or None if it misses"
    (ax,ay),(bx,by)=from_board(d,*a),from_board(d,*b); t0,t1=0.0,1.0
    for o,v,lo,hi in ((ax,bx-ax,0,d['w']),(ay,by-ay,0,d['h'])):
        if abs(v)<1e-12:
            if o<=lo or o>=hi: return None
            continue
        u,w=(lo-o)/v,(hi-o)/v
        if u>w: u,w=w,u
        t0,t1=max(t0,u),min(t1,w)
        if t0>=t1: return None
    L=math.dist(a,b); return (t0*L,t1*L)
def _layer(m,d,role,suffix=''):
    "die d's layer of this role in the section view: by name (the attach as '<die> attach'), or with one die, the last of that role"
    L=[s for s in m['stack'] if s['role']==role]
    return next((s for s in L if s['name']==d['name']+suffix),None) or (L[-1] if len(dies(m))==1 and L else None)
def ztop(m,d):
    "the top of a die, above the top of the board"
    s=_layer(m,d,'die')
    if s is None: raise ValueError(f"die {d['name']}: no layer in the section view says how thick it is")
    return s['z']+s['t']
def zbase(m,d):
    "the bottom of a die's attach, or of the die itself when it has none"
    a=_layer(m,d,'attach',' attach'); return a['z'] if a else _layer(m,d,'die')['z']
def fillet(m,d):
    "how far a die's attach reaches past its outline, taken as equal on all sides"
    a=_layer(m,d,'attach',' attach'); return (a['w']-d['w'])/2 if a else 0
def to_die(w): return w.get('to_kind')=='die'
# ---- seal --------------------------------------------------------------------
# Two SHA-256 digests on the root say whether a file was changed after it was written: wb:data-sha256 covers what a
# reader reads, wb:drawing-sha256 everything drawn. SPEC.md, Seal, has the canonical form. app/js/seal.js and
# wbsvg's reader works them out the same way, and must stay so. Not a signature: anyone can work them out again.
SEAL=('data-sha256','drawing-sha256')
def _ws(s): return re.sub(r'[ \t\n\r]+',' ',s or '').strip(' ')
PROJECT,PROJECT_URL="wirebond.svg","https://github.com/anfroholic/wirebond.svg"
MADE_WITH=f"Made with {PROJECT} {PROJECT_URL}"   # provenance, ASCII, in every file written here
def seal_digests(root):
    "(data, drawing) for a parsed .wb.svg's root element, from lxml or xml.etree. A seal it already carries is left out."
    data=[];draw=[]
    line=lambda depth,k,at,txt:json.dumps([depth,k,[x for a in sorted(at) for x in (a,at[a])],txt],ensure_ascii=False,separators=(',',':'))
    def walk(e,depth,ind):
        if not isinstance(e.tag,str) or not e.tag.startswith(f"{{{SVG}}}"): return
        k=e.tag.split('}',1)[1]
        if k=='metadata' or (k=='defs' and not any(isinstance(c.tag,str) for c in e)): return   # provenance, and the empty defs editors add
        at={}
        for a,v in e.attrib.items():
            if a.startswith('{'):
                ns,l=a[1:].split('}',1)
                if ns==WB:
                    if depth==0 and l in SEAL: continue
                    a='wb:'+l
                elif ns==XL and l=='href': a='href'
                else: continue
            elif a=='id': continue
            at[a]=_ws(v)
        txt=_ws((e.text or '')+''.join(c.tail or '' for c in e))
        draw.append(line(depth,k,at,txt)); ind=ind or 'wb:kind' in at
        if depth==0: data.append(line(0,k,{a:v for a,v in at.items() if a.startswith('wb:')},''))
        elif ind and k not in('title','desc'): data.append(line(depth,k,{a:v for a,v in at.items() if a not in('class','style')},txt))
        for c in e: walk(c,depth+1,ind)
    walk(root,0,False)
    return tuple(hashlib.sha256('\n'.join(L).encode('utf-8')).hexdigest() for L in (data,draw))
def seal_check(root):
    "what a root element's seal says: 'none', 'intact', 'drawing changed' or 'data changed'"
    d,g=root.get(q(SEAL[0])),root.get(q(SEAL[1]))
    if not d and not g: return 'none'
    D,G=seal_digests(root)
    return 'data changed' if d!=D else 'drawing changed' if g!=G else 'intact'
def seal(path):
    "stamp a .wb.svg with its seal, in place: at the end of the root's start tag, replacing any it had. Nothing else changes."
    with open(path,'rb') as f: b=f.read()
    d,g=seal_digests(ET.fromstring(b))
    s=re.sub(r'(<svg\b[^>]*?)(\s*/?>)',lambda m:re.sub(r'\s+wb:(?:data|drawing)-sha256="[^"]*"','',m[1])+f' wb:data-sha256="{d}" wb:drawing-sha256="{g}"'+m[2],b.decode('utf-8'),count=1)
    with open(path,'w',encoding='utf-8',newline='') as f: f.write(s)
SEAL_SAYS={'none':('note',"seal: none, so a change made after the file was written can't be found"),
           'drawing changed':('warn',"seal: the drawing was changed after the file was written, but its data wasn't: labels, hover text or colours may not match the data"),
           'data changed':('error',"seal: the data was changed after the file was written, by hand or in another program: wb:data-sha256 doesn't match it")}
# ---- 3. writer -------------------------------------------------------------
COL=dict(sig="#b8860b",pwr="#c0392b",gnd="#2e7d32")
def cls(net):
    "colour class: supply, ground or signal, by the usual net names"
    return 'gnd' if re.search(r'GND|VSS',net) else 'pwr' if re.search(r'VBUS|VDD|VCC',net) else 'sig'
def write(m,path):
    if len(dies(m))>1 or m['die'].get('rot'): raise ValueError("drc.write draws one die, not turned; the app writes the rest")
    E=ET.Element
    root=E(f"{{{SVG}}}svg",nsmap={None:SVG,'wb':WB,'inkscape':INK})
    S=lambda p,t,**a:ET.SubElement(p,f"{{{SVG}}}{t}",{(q(k[3:]) if k.startswith('wb_') else k.replace('_','-')):str(v) for k,v in a.items()})
    root.set('viewBox','');root.set('width','');root.set('height','')   # set at the end, once the panels are laid out
    for k,v in dict(version="0.2",units="um",design=m['design'],rev=m['rev'],**{'rule-wire-gap':n(m['rules']['gap']),'rule-edge-clear':n(m['rules']['edge'])}).items(): root.set(q(k),v)
    if 'fid' in m['rules']: root.set(q('rule-fid-clear'),n(m['rules']['fid']))
    S(root,'title').text=f"Wire bond diagram: {m['design']} rev {m['rev']}"
    S(root,'desc').text=f"A wire bond diagram in the {PROJECT} format, v0.2: a true-scale drawing that is also the data. {MADE_WITH}"
    md=S(root,'metadata'); DC="http://purl.org/dc/elements/1.1/"; RDF="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
    dsc=ET.SubElement(ET.SubElement(md,f"{{{RDF}}}RDF",nsmap={'rdf':RDF,'dc':DC}),f"{{{RDF}}}Description",{f"{{{RDF}}}about":""})
    for k,v in (('title',f"Wire bond diagram: {m['design']} rev {m['rev']}"),('format','image/svg+xml'),('type',f"wire bond diagram, {PROJECT} v0.2"),
                ('description',MADE_WITH),('source',PROJECT_URL),('relation',PROJECT_URL+'/blob/main/SPEC.md'),('contributor','wbsvg')):
        ET.SubElement(dsc,f"{{{DC}}}{k}").text=v
    S(root,'style').text=("text{font-family:Helvetica,Arial,sans-serif;fill:#222}.h{font-size:150px;font-weight:bold}.t{font-size:105px}.s{font-size:78px;fill:#555}"
      ".sub{fill:#eef3ea;stroke:#9aa;stroke-width:8}.cu{fill:#d9a441}.die{fill:#c9ccd6;stroke:#667;stroke-width:6}.pad{fill:#f7f7fa;stroke:#445;stroke-width:4}"
      ".w{fill:none;stroke-linecap:round}.sig{stroke:#b8860b}.pwr{stroke:#c0392b}.gnd{stroke:#2e7d32}.lab{font-size:62px;fill:#333}"
      ".zone{fill:#e67e22;fill-opacity:.35;stroke:#e67e22;stroke-width:3}.gd{fill:none;stroke:#222;stroke-width:8}.gdb{fill:#fff;stroke:#222;stroke-width:8}.mark{fill:#7b4fa0}")
    def fid(par,f):
        "a fiducial as drawn: circle, rect, straight-segment path, or a group of those"
        cl='cu' if f.get('frame','board')=='board' else 'mark'
        def shape(p,s,a):
            k=s.get('shape','circle')
            if k=='circle': return S(p,'circle',cx=n(s['x']),cy=n(s['y']),r=n(s['d']/2),**a)
            if k=='rect': return S(p,'rect',x=n(s['x']),y=n(s['y']),width=n(s['w']),height=n(s['h']),**a)
            if k=='path': return S(p,'path',d=s['path'],**a)
            g=S(p,'g',**{k:v for k,v in a.items() if k!='class'})
            for c in s['parts']: shape(g,c,{'class':cl})
            return g
        a={'class':cl,'wb_kind':'fiducial','wb_name':f['name'],'wb_role':f.get('role','align'),**({'wb_datum':f['datum']} if f.get('datum') else {})}
        e=shape(par,f,a)
        what='align: a machine may fit to it' if f.get('role','align')=='align' else 'orient: a mark for people'
        t=ET.Element(f"{{{SVG}}}title");t.text=f"{f['name']} fiducial, {what}"+(f", datum {f['datum']}" if f.get('datum') else "");e.insert(0,t)
    def layer(lbl,**a):
        g=S(root,'g',**a); g.set(f"{{{INK}}}groupmode",'layer'); g.set(f"{{{INK}}}label",lbl); return g
    def datum(par,k,x,y,ux,uy):
        "GD&T datum feature symbol: filled triangle on the feature at x,y, then a boxed letter along ux,uy"
        px,py=-uy,ux; bx,by=x+240*ux,y+240*uy
        S(par,'path',d=f"M{n(x+60*px)} {n(y+60*py)} L{n(x-60*px)} {n(y-60*py)} L{n(x+80*ux)} {n(y+80*uy)} Z",fill='#222')
        S(par,'line',x1=n(x+80*ux),y1=n(y+80*uy),x2=n(x+160*ux),y2=n(y+160*uy),**{'class':'gd'})
        S(par,'rect',x=n(bx-80),y=n(by-80),width=160,height=160,**{'class':'gdb'})
        S(par,'text',x=n(bx),y=n(by+37),text_anchor='middle',**{'class':'t'}).text=k
    h=S(root,'text',x=0,y=-220,**{'class':'h'}); h.text=f"{m['design']} rev {m['rev']}: top view (1 unit = 1 um, true scale)"
    B=m.get('board',dict(name='SUB',x=0,y=0,w=6000,h=6000)); I=lambda v:int(v) if v==int(v) else v; BW,BH=I(B['x']+B['w']),I(B['y']+B['h'])
    g=layer("substrate"); S(g,'rect',x=n(B['x']),y=n(B['y']),width=n(B['w']),height=n(B['h']),**{'class':'sub','wb_kind':'outline','wb_name':B['name']})
    for l in m['lands']:
        r=S(g,'rect',x=n(l['x']),y=n(l['y']),width=n(l['w']),height=n(l['h']),**{'class':'cu','wb_kind':'land','wb_name':l['name'],'wb_net':l['net'],'wb_finish':'ENIG'})
        S(r,'title').text=f"{l['name']} net {l['net']}"
    for f in m.get('fid',[]):
        if f.get('frame','board')=='board': fid(g,f)
    d=m['die']; g=S(root,'g',transform=f"translate({n(d['tx'])} {n(d['ty'])}) scale(1 -1)"); tol=m.get('tol')
    g.set(q('kind'),'die');g.set(q('name'),d['name']);g.set(q('gds-cell'),d['gds']);g.set(q('pad-layer'),d['layer'])
    g.set(f"{{{INK}}}groupmode",'layer');g.set(f"{{{INK}}}label",'die')
    S(g,'rect',x=0,y=0,width=n(d['w']),height=n(d['h']),**{'class':'die','wb_kind':'outline'})
    if d.get('art'):   # the die's artwork, a picture over the outline: decoration, turned back upright inside the die frame
        a=S(g,'g',transform='scale(1 -1)'); S(a,'title').text=f"{d['name']} artwork"
        S(a,'image',x=0,y=n(-d['h']),width=n(d['w']),height=n(d['h']),preserveAspectRatio='none',href=d['art'])
    for p in m['pads']:
        r=S(g,'rect',x=n(p['x']),y=n(p['y']),width=n(p['w']),height=n(p['h']),**{'class':'pad','wb_kind':'pad','wb_name':p['name'],'wb_net':p['net']})
        S(r,'title').text=f"U1 pad {p['name']} net {p['net']}"
    for f in m.get('fid',[]):
        if f.get('frame','board')==d['name']: fid(g,f)
    W=layer("wires"); pf={p['name']:p for p in m['prof']}
    for w in m['wires']:
        p=pf[w['profile']]
        l=S(W,'line',x1=n(w['x1']),y1=n(w['y1']),x2=n(w['x2']),y2=n(w['y2']),stroke_width=n(p['d']),**{'class':'w '+cls(w['net']),'wb_kind':'wire','wb_name':w['name'],'wb_from':w['frm'],'wb_to':w['to'],'wb_profile':w['profile'],'wb_seq':w['seq'],'wb_tier':w['tier'],'wb_net':w['net']})
        S(l,'title').text=f"{w['name']} {w['net']}: {w['frm']} to {w['to']}, {p['material']} {p['d']} um, {w['profile']}, seq {w['seq']}, tier {w['tier']}"
    g=layer("bonds (derived)")
    for w in m['wires']:
        p=pf[w['profile']]; S(g,'circle',cx=n(w['x1']),cy=n(w['y1']),r=n(p['d']*1.3),fill=COL[cls(w['net'])])
    g=layer("labels (derived)")
    for l in m['lands']:
        S(g,'text',x=n(l['x']+l['w']/2),y=n(l['y']+l['h']/2+22),text_anchor='middle',**{'class':'lab'}).text=l['net']
    if tol:   # one tolerance indicator, the data; the zone circles and datum flags are drawn from it as decoration, over the wires
        h=tol['width']/2; Z=layer("placement tolerance"); k=tol['datums'].split(); P=tol_pads(m)
        C=lambda p:(d['tx']+p['x']+p['w']/2,d['ty']-p['y']-p['h']/2)   # a pad's centre on the board
        for p in P: S(Z,'circle',cx=n(C(p)[0]),cy=n(C(p)[1]),r=n(h),**{'class':'zone'})
        H=180; G=150; tw=80+62*len(n(tol['width'])+'  CZ'); xs=[0,220,220+tw]
        for _ in k: xs.append(xs[-1]+160)
        # clear of the part, as a drawing places it: off the top-left corner of the die and the lands its wires reach, kept on the board
        ex=min([d['tx']]+[l['x'] for l in m['lands']]); ey=min([d['ty']-d['h']]+[l['y'] for l in m['lands']])
        fx,fy=float(n(max(ex-G-xs[-1],B['x']+100))),float(n(max(ey-G-H,B['y']+200))); xs=[fx+v for v in xs]
        f=S(Z,'g',**{'wb_kind':'tolerance','wb_applies-to':d['name'],'wb_char':'position','wb_tol':n(tol['width']),'wb_modifier':'CZ','wb_datums':tol['datums']})
        S(f,'title').text=(f"Position, diameter {n(tol['width'])} um, combined zone (CZ), datums {' | '.join(k)}: the centre of each of the "
                           f"{len(P)} bonded pads of {d['name']} lies in a {n(tol['width'])} um circle around its nominal place, and the circles move together")
        S(f,'rect',x=n(fx),y=n(fy),width=n(xs[-1]-fx),height=H,**{'class':'gdb'})
        for x in xs[1:-1]: S(f,'line',x1=n(x),y1=n(fy),x2=n(x),y2=n(fy+H),**{'class':'gd'})
        sx,sy=(xs[0]+xs[1])/2,fy+H/2
        S(f,'circle',cx=n(sx),cy=n(sy),r=50,**{'class':'gd'}); S(f,'path',d=f"M{n(sx-80)} {n(sy)} H{n(sx+80)} M{n(sx)} {n(sy-80)} V{n(sy+80)}",**{'class':'gd'})
        for i,t in enumerate([f"⌀{n(tol['width'])} CZ"]+k): S(f,'text',x=n((xs[i+1]+xs[i+2])/2),y=n(fy+H/2+37),text_anchor='middle',**{'class':'t'}).text=t
        S(f,'text',x=n(fx),y=n(fy-40),**{'class':'t'}).text=f"{len(P)}×"
        # the leader: a short shoulder from the frame's right end, then straight to the edge of the bonded pad nearest it
        s0,s1=xs[-1],xs[-1]+G
        p=min(P,key=lambda p:math.dist(C(p),(s1,sy))); cx,cy=C(p); ux,uy=cx-s1,cy-sy; L=math.hypot(ux,uy); ux,uy=ux/L,uy/L
        e=min(p['w']/2/abs(ux) if ux else 1e9,p['h']/2/abs(uy) if uy else 1e9); ex,ey=cx-ux*e,cy-uy*e
        S(f,'polyline',points=f"{n(s0)},{n(sy)} {n(s1)},{n(sy)} {n(ex-ux*70)},{n(ey-uy*70)}",**{'class':'gd'})
        S(f,'path',d=f"M{n(ex)} {n(ey)} L{n(ex-ux*80-uy*28)} {n(ey-uy*80+ux*28)} L{n(ex-ux*80+uy*28)} {n(ey-uy*80-ux*28)} Z",fill='#222')
        for c in m.get('fid',[]):
            if not c.get('datum') or c.get('frame','board')!='board': continue
            a,b,e_,f_=fbox(c);cx,cy=(a+e_)/2,(b+f_)/2;sg=1 if cx<d['tx'] else -1; datum(Z,c['datum'],cx+sg*(e_-a)/2,cy,sg,0)
    # side view
    hi=I(max(s['z']+s['t'] for s in m['stack'])); Y0=I(BH+700+hi)   # the side view sits under the board
    h=S(root,'text',x=0,y=BH+500,**{'class':'h'}); h.text="Section through die centre (true scale, z up)"
    g=S(root,'g',transform=f"translate(0 {Y0})"); g.set(q('kind'),'stack'); g.set(f"{{{INK}}}groupmode",'layer'); g.set(f"{{{INK}}}label",'stack')
    sty=dict(substrate="fill:#eef3ea;stroke:#9aa;stroke-width:6",attach="fill:#888",die="fill:#c9ccd6;stroke:#667;stroke-width:6",mold="fill:#7aa7c7;fill-opacity:.18;stroke:#7aa7c7;stroke-width:6;stroke-dasharray:40 30")
    for s in m['stack']:
        r=S(g,'rect',x=n(s['x']),y=n(-(s['z']+s['t'])),width=n(s['w']),height=n(s['t']),style=sty[s['role']],**{'wb_kind':'layer','wb_name':s['name'],'wb_role':s['role'],'wb_material':s['material'],**({'wb_datum':s['datum']} if s.get('datum') else {})})
        S(r,'title').text=f"{s['name']}: {s['material']}, {n(s['t'])} um thick"+(f"; its top face is datum {s['datum']}" if s.get('datum') else "")
    for s in m['stack']:
        if s.get('datum'): datum(root,s['datum'],s['x']+450,Y0-(s['z']+s['t']),0,-1)
    top=[s for s in m['stack'] if s['role']=='die'][0]; ztop=top['z']+top['t']
    cy=d['ty']-d['h']/2; side={}
    for w in m['wires']:          # section wires, derived: on each side, the one leaving the die nearest its centre row
        if abs(w['x2']-w['x1'])>abs(w['y2']-w['y1']):
            k=w['x2']>w['x1']
            if k not in side or abs(w['y1']-cy)<abs(side[k]['y1']-cy): side[k]=w
    for w in m['wires']:
        if w in side.values():
            p=pf[w['profile']]; span=math.dist((w['x1'],w['y1']),(w['x2'],w['y2'])); pts=loop(p['moves'],span,-ztop)
            sgn=math.copysign(1,w['x2']-w['x1'])
            S(g,'polyline',points=' '.join(f"{n(w['x1']+sgn*x)},{n(-(ztop+z))}" for x,z in pts),stroke_width=n(p['d']),**{'class':'w '+cls(w['net'])})
    mo=[s for s in m['stack'] if s['role']=='mold']
    if mo: S(root,'text',x=n(mo[0]['x']+mo[0]['w']/2),y=n(Y0-hi+100),text_anchor='middle',**{'class':'s'}).text="glob top envelope"
    # profile library
    X=BW+500
    S(root,'text',x=X,y=-220,**{'class':'h'}).text="Loop profiles (drawn at reference span)"
    yy=250
    for p in m['prof']:
        g=S(root,'g',transform=f"translate({X} {yy+420})")
        g.set(q('kind'),'profile');g.set(q('name'),p['name']);g.set(q('material'),p['material']);g.set(q('style'),p['style']);g.set(q('dir'),p['dir']);g.set(q('moves'),p['moves']);g.set(q('interp'),p['interp']);g.set(q('ref-span'),n(p['refspan']))
        g.set(f"{{{INK}}}groupmode",'layer');g.set(f"{{{INK}}}label",'profile '+p['name'])
        pts=loop(p['moves'],p['refspan'],0)
        S(g,'line',x1=0,y1=0,x2=n(p['refspan']),y2=0,stroke='#bbb',stroke_width=6)
        pl=S(g,'polyline',points=' '.join(f"{n(x)},{n(-z)}" for x,z in pts),stroke_width=n(p['d']),**{'class':'w sig'})
        S(pl,'title').text=f"{p['name']} moves {p['moves']}"
        S(root,'text',x=X+1250,y=yy+140,**{'class':'t'}).text=f"{p['name']}: {p['material']} {p['d']} um, {p['style']}"
        S(root,'text',x=X+1250,y=yy+290,**{'class':'s'}).text=f"{p['dir']}, moves {p['moves']}"
        S(root,'text',x=X+1250,y=yy+400,**{'class':'s'}).text=f"control points shown at {p['refspan']} um span; {p['interp']} between them"
        yy+=680
    # schedule
    yy+=120; S(root,'text',x=X,y=yy,**{'class':'h'}).text="Stack";yy+=170
    for s in m['stack']:
        S(root,'text',x=X,y=yy,**{'class':'t'}).text=f"{s['name']}: {s['material']}, {n(s['t'])} um, z {n(s['z'])} to {n(s['z']+s['t'])}";yy+=140
    yy+=120; S(root,'text',x=X,y=yy,**{'class':'h'}).text="Key";yy+=170
    used={}
    for w in sorted(m['wires'],key=lambda w:w['seq']): used.setdefault(cls(w['net']),{}).setdefault(w['profile'],None)
    for c,t in ((c,f"{dict(sig='Signal',pwr='Supply',gnd='Ground')[c]}: {', '.join(used[c])}") for c in ('sig','pwr','gnd') if c in used):
        S(root,'line',x1=X,y1=yy-30,x2=X+300,y2=yy-30,stroke_width=25,**{'class':'w '+c}); S(root,'text',x=X+380,y=yy,**{'class':'t'}).text=t; yy+=140
    yy+=60;S(root,'text',x=X,y=yy,**{'class':'s'}).text="Illustrative data only. Hover any wire, pad or layer for details."
    yy+=120;S(root,'text',x=X,y=yy,**{'class':'s'}).text=f"Made with {PROJECT}: {PROJECT_URL.split('//')[1]}"
    if tol:   # placement panel, all derived from the model
        P=check(m)[0]['place']; L=place_limit(m); k=tol['datums'].split(); w=n(tol['width']); r=m['rules']
        dn=[f"{s['datum']} top of {s['name']} (section)" for s in m['stack'] if s.get('datum')]+[f"{f['datum']} fiducial {f['name']}" for f in m.get('fid',[]) if f.get('datum')]
        yy+=300; S(root,'text',x=X,y=yy,**{'class':'h'}).text="Die placement (proposed)"; yy+=170
        for c,s in (('t',"One tolerance indicator, beside the die"),
                    ('s',f"Position ⌀{w} CZ | {' | '.join(k)}, on its {len(tol_pads(m))} bonded pads"),
                    ('s',f"Data: wb:kind=\"tolerance\" wb:char=\"position\" wb:tol=\"{w}\" wb:modifier=\"CZ\" wb:datums=\"{tol['datums']}\""),
                    ('s',f"Orange circles, {w} um across: each bonded pad's centre stays in its own"),
                    ('s',"Datums: "+", ".join(dn)),
                    ('t',"Checked at the edges of the zone"),
                    ('s',f"Die moved {n(tol['width']/2)} um eight ways, and turned {P['turn']:.2f} deg each way"),
                    ('s',f"Worst die edge clearance {P['edge']:.0f} um (rule {n(r['edge'])}), wire gap {P['gap']:.0f} um (rule {n(r['gap'])})"),
                    ('t',"Largest error the checks allow"),
                    ('s',f"Bonder finds the die: {L['shift']:.1f} um or {L['turn']:.2f} deg, then {L['why']}"),
                    ('s',f"Bonder doesn't: {L['blind']:.1f} um, then {L['blind_why']}")):
            yy+=60 if c=='t' else 0
            S(root,'text',x=X,y=yy,**{'class':c}).text=s; yy+=150 if c=='t' else 120
    vw,vh=X+5500,max(Y0+600,yy+200)+500
    root.set('viewBox',f"-300 -500 {n(vw)} {n(vh)}");root.set('width',n(vw/10));root.set('height',n(vh/10))
    root.addprevious(ET.Comment(f" {MADE_WITH} "))
    ET.ElementTree(root).write(path,xml_declaration=True,encoding='utf-8',pretty_print=True)
    if isinstance(path,(str,os.PathLike)): seal(path)
# ---- 4. reader -------------------------------------------------------------
# drc reads through wbsvg's reader, which places every die, turned or not, and every wire end on the board. What it
# reads goes into a plain dict, the same one write() takes, so a script can build one, or change one read, and check it.
def _reader():
    "wbsvg's load(): from the wbsvg package this module is part of, or wbsvg.py beside this file when it runs on its own"
    try:
        from . import load
    except ImportError:
        try:
            from wbsvg import load
        except ImportError:
            raise ImportError("drc reads files with wbsvg's reader: put wbsvg.py beside drc.py, or pip install wbsvg") from None
    return load
def rd(path):
    "read a .wb.svg, from a path or an open file, into the dict model"
    return model(_reader()(path))
def model(a):
    """the dict model of what wbsvg's reader read (an Assembly): every die, and the pads, lands, wires, profiles,
    stack, fiducials and tolerances, in the file's order. m['die'] is the first die, m['dies'] all of them."""
    if not a.dies: raise ValueError("no die in this file")
    D=[]
    for x in a.dies:
        d=dict(name=x.name,w=x.w,h=x.h,tx=x.x,ty=x.y,rot=x.rotation,gds=x.gds_cell,layer=x.pad_layer)
        if any(abs(u-v)>1e-6 for u,v in zip(dmat(d)[:4],x._m[:4])):
            raise ValueError(f"die {x.name}: its transform isn't a move and a turn of the die's own frame, y up")
        if x._art: d['art']=x._art   # the die's artwork, kept only so a rewrite gives the same file
        D.append(d)
    R=a.rules
    m=dict(design=a.design,rev=a.rev,die=D[0],dies=D,rules=dict(gap=float(R.get('wire_gap') or 0),edge=float(R.get('edge_clear') or 0)),seal=a.seal)
    if R.get('fid_clear') is not None: m['rules']['fid']=float(R['fid_clear'])
    b=a.board
    if b: m['board']=dict(name=b.name,x=b.x,y=b.y,w=b.w,h=b.h)
    m['pads']=[dict(name=p.name,net=p.net,x=p.x,y=p.y,w=p.w,h=p.h,die=p.die) for p in a.pads]
    m['lands']=[]
    for l in a.lands:   # as drawn; a land in a moved or turned group becomes its box on the board
        x,y,w,h=l.x,l.y,l.w,l.h
        if tuple(l._m)!=(1,0,0,1,0,0):
            P=[l._m.apply(u,v) for u in (x,x+w) for v in (y,y+h)]; X=[p[0] for p in P]; Y=[p[1] for p in P]
            x,y,w,h=min(X),min(Y),max(X)-min(X),max(Y)-min(Y)
        m['lands'].append(dict(name=l.name,net=l.net,x=x,y=y,w=w,h=h))
    m['stack']=[dict(name=s.name,role=s.role,material=s.material,z=s.z,t=s.thickness,x=s.x,w=s.w,**({'datum':s.datum} if s.datum else {})) for s in a.stack]
    fid=[]
    for f in a.fiducials:
        if f._geom is None: raise ValueError(f"fiducial {f.name}: a {f.shape} can't be a fiducial")
        g=f._geom
        try: moved=any(abs(u-v)>1e-6 for u,v in zip(fbox(g),f.bbox))
        except ValueError: moved=False   # a curve: check() says so
        if moved: g=dict(shape='rect',x=f.bbox[0],y=f.bbox[1],w=f.bbox[2]-f.bbox[0],h=f.bbox[3]-f.bbox[1])   # in a moved or turned group: its box in its frame
        fid.append(dict(name=f.name,frame=f.frame,role=f.role,**g,**({'datum':f.datum} if f.datum else {})))
    if fid: m['fid']=fid
    # placement tolerance: the tolerance indicator's attributes are the data; what it draws, and the zone circles, are not read.
    # One per die. m['tol'] is the first, and m['more_tol'] holds any others.
    T=[dict(width=float(t.attrs.get('tol') or 0),datums=t.attrs.get('datums') or '',char=t.attrs.get('char') or '',modifier=t.attrs.get('modifier') or '',applies=t.attrs.get('applies-to') or '') for t in a.tolerances]
    if T: m['tol']=T[0]
    if len(T)>1: m['more_tol']=T[1:]
    m['prof']=[]
    for p in a.profiles:
        if p.choice:   # generic or undefined: no wire size or loop, so nothing to read but the name
            m['prof'].append(dict(name=p.name,choice=p.choice,d=None,moves='')); continue
        m['prof'].append(dict(name=p.name,material=p.material,d=p.diameter,style=p.style,dir=p.dir,moves=p.moves,interp=p.interp,refspan=p.ref_span))
    m['wires']=[dict(name=w.name,frm=w.from_,to=w.to,to_kind=w.to_kind,profile=w.profile,seq=w.seq,tier=w.tier,net=w.net or '',x1=w.x1,y1=w.y1,x2=w.x2,y2=w.y2,sw=w.diameter)
                for w in sorted(a.wires,key=lambda w:w._order)]   # the file's order, not bond order
    return m
def tols(m): return ([m['tol']] if m.get('tol') else [])+m.get('more_tol',[])
def segd(a,b,c,d):
    def p(pt,a,b):
        ax,ay=a;bx,by=b;l=(bx-ax)**2+(by-ay)**2;t=max(0,min(1,((pt[0]-ax)*(bx-ax)+(pt[1]-ay)*(by-ay))/l)) if l else 0;return math.dist(pt,(ax+t*(bx-ax),ay+t*(by-ay)))
    def o(a,b,c): return (b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])
    if o(a,b,c)*o(a,b,d)<0 and o(c,d,a)*o(c,d,b)<0: return 0
    return min(p(a,c,d),p(b,c,d),p(c,a,b),p(d,a,b))
def _on(p,x,y): return p['x']<=x<=p['x']+p['w'] and p['y']<=y<=p['y']+p['h']
def _check(m):
    """The rules on any number of die, as the app means them (app/js/model.js, check). Heights are above the top of the
    board. Each wire's loop rises from its first bond, at the top of its die, and ends at its second: a land, at 0, or
    another die's pad, at that die's top. Its clearance is measured where it leaves the die it starts on, where it comes
    onto the die it ends on, and over the whole stretch above (or below) any other die it passes."""
    out=[];D=dies(m);many=len(D)>1;pads={pad_ref(m,p):p for p in m['pads']};lands={l['name']:l for l in m['lands']};pf={p['name']:p for p in m['prof']}
    S={s['role']:s for s in m['stack']};cap=S['mold']['z']+S['mold']['t'] if 'mold' in S else math.inf
    zt={d['name']:ztop(m,d) for d in D}
    res=dict(wires=len(m['wires']),pads=len(pads))
    mx=[];minedge=1e9;L=[]
    for w in m['wires']:
        p=pads.get(w['frm']);dd=pad_die(m,w['frm']);t=(pads if to_die(w) else lands).get(w['to']);pr=pf.get(w['profile'])
        if p is None or t is None or pr is None:
            out.append(f"{w['name']}: "+(f"wb:from {w['frm']} is not a pad" if p is None else f"wb:to {w['to']} is not a {'pad' if to_die(w) else 'land'}" if t is None else f"wb:profile {w['profile']} is not a profile")); continue
        if not _on(p,*from_board(dd,w['x1'],w['y1'])): out.append(f"{w['name']}: first bond off pad {w['frm']}")
        if to_die(w):   # die to die: each die names its nets in its own GDS, so the ends may differ; the wire's net must be one of them
            td=pad_die(m,w['to'])
            if not _on(t,*from_board(td,w['x2'],w['y2'])): out.append(f"{w['name']}: second bond off pad {w['to']}")
            if w['net'] and p['net'] and t['net'] and w['net'] not in (p['net'],t['net']): out.append(f"{w['name']}: net {w['net']} is neither end's")
        else:
            if not _on(t,w['x2'],w['y2']): out.append(f"{w['name']}: second bond off land {w['to']}")
            if len({x for x in (w['net'],p['net'],t['net']) if x})>1: out.append(f"{w['name']}: net mismatch")   # where named; a missing net isn't a disagreement
        if pr.get('choice'): continue   # no size or loop to check
        if w.get('sw') is not None and abs(w['sw']-pr['d'])>1e-6: out.append(f"{w['name']}: stroke-width != profile diameter")
        span=math.dist((w['x1'],w['y1']),(w['x2'],w['y2']))
        if not span: out.append(f"{w['name']}: first and second bond at one point"); continue
        z1=zt[dd['name']];z2=zt[td['name']] if to_die(w) else 0;pts=loop(pr['moves'],span,z2-z1)
        L.append(plen(pts));mx.append(z1+max(z for _,z in pts))
        if mx[-1]>cap: out.append(f"{w['name']}: above cap")
        ux,uy=(w['x2']-w['x1'])/span,(w['y2']-w['y1'])/span
        ex=exit_at(dd,w['x1'],w['y1'],ux,uy)
        if ex is None: out.append(f"{w['name']}: first bond not on die"); continue
        C=[]   # (clearance, what it's measured against)
        if not to_die(w) or ex<span: C.append((z_at(pts,ex),dd['name']))   # a wire that never leaves its die crosses no edge of it
        if to_die(w):
            bk=exit_at(td,w['x2'],w['y2'],-ux,-uy)
            if bk is not None and bk<span: C.append((z_at(pts,span-bk)+z1-z2,td['name']))
            if not C: C.append((z_at(pts,ex),dd['name']))
        for cl,k in C:
            minedge=min(minedge,cl)
            if cl<m['rules']['edge']: out.append(f"{w['name']}: die edge clearance {cl:.0f}"+(f" at {k}" if many else ""))
        for o in D:   # any other die under (or over) the wire, over the whole stretch
            if o is dd or (to_die(w) and o is td): continue
            iv=clip(o,(w['x1'],w['y1']),(w['x2'],w['y2']))
            if not iv: continue
            zs=[z1+z_at(pts,s) for s in [iv[0],iv[1]]+[x for x,_ in pts if iv[0]<x<iv[1]]]
            base=zbase(m,o)
            if max(zs)<=base: cl,k=base-max(zs),f"under {o['name']}"
            else: cl,k=min(zs)-zt[o['name']],f"over {o['name']}"
            minedge=min(minedge,cl)
            if cl<m['rules']['edge']: out.append(f"{w['name']}: clearance {k} {cl:.0f}")
    gap=1e9;W=m['wires']
    ends=[{w['frm'],w['to'] if to_die(w) else ('land',w['to'])} for w in W]   # wires that share a pad or land meet there
    bx=[(min(w['x1'],w['x2']),min(w['y1'],w['y2']),max(w['x1'],w['x2']),max(w['y1'],w['y2'])) for w in W]
    for i,a in enumerate(W):
        for j in range(i+1,len(W)):
            b=W[j]
            if ends[i]&ends[j]: continue
            # two wires can't be closer than their boxes, so a pair whose boxes are farther apart than both the rule and the
            # smallest gap so far changes nothing: skipped, for speed
            if box_gap(bx[i],bx[j])>=max(gap,m['rules']['gap']): continue
            g=segd((a['x1'],a['y1']),(a['x2'],a['y2']),(b['x1'],b['y1']),(b['x2'],b['y2']));gap=min(gap,g)
            if g<m['rules']['gap']: out.append(f"{a['name']}/{b['name']}: gap {g:.0f}")
    lg=1e9
    for l in m['lands']:
        for d in D:
            fl=fillet(m,d)   # attach fillet, taken as equal on all sides
            (lx,ly,lx1,ly1),(x0,y0,x1,y1)=in_frame(d,(l['x'],l['y'],l['x']+l['w'],l['y']+l['h']))
            lw,lh=(l['w'],l['h']) if square(d) else (lx1-lx,ly1-ly)
            g=(max(lx-x1-fl,x0-fl-lx-lw,0),max(ly-y1-fl,y0-fl-ly-lh,0))
            if g==(0,0): out.append(f"{l['name']}: under die "+(f"{d['name']} " if many else "")+"or attach"); lg=min(lg,0)
            else: lg=min(lg,math.hypot(*g))
    res.update(length=(min(L),max(L)) if L else None,top=max(mx) if mx else None,cap=cap,edge=minedge,gap=gap,land=lg)
    return res,out
# ---- placement tolerance -----------------------------------------------------
# All of this assumes the bonder finds the die by vision: first bonds follow the die and second bonds follow the lands.
def shift(m,dx,dy,th,die=None):
    """the assembly as a die sees it after moving dx,dy and turning th: the die stays put and the rest moves the other way.
    The rest is the board, its lands and every other die; a bond moves with what it's on. die is a name; the first die by default."""
    m=copy.deepcopy(m);d=die_named(m,die) if die else m['die'];cx,cy=dcentre(d);c,s=math.cos(th),math.sin(th)
    T=lambda x,y:(cx+c*(x-cx-dx)+s*(y-cy-dy),cy-s*(x-cx-dx)+c*(y-cy-dy))
    on=lambda ref:pad_die(m,ref) is d
    for w in m['wires']:
        if not(to_die(w) and on(w['to'])): w['x2'],w['y2']=T(w['x2'],w['y2'])
        if not on(w['frm']): w['x1'],w['y1']=T(w['x1'],w['y1'])
    for l in m['lands']:   # a turned land becomes its bounding box, which can only make clearances worse
        P=[T(x,y) for x in(l['x'],l['x']+l['w']) for y in(l['y'],l['y']+l['h'])];X=[p[0] for p in P];Y=[p[1] for p in P]
        l.update(x=min(X),y=min(Y),w=max(X)-min(X),h=max(Y)-min(Y))
    for o in dies(m):
        if o is not d: o['tx'],o['ty']=T(o['tx'],o['ty']); o['rot']=o.get('rot',0)+math.degrees(th)
    return m
def bonded(m,die=None):
    "the names of a die's pads that have a wire on them, at either end"
    n=(die_named(m,die) if die else m['die'])['name']
    return {r.split('.',1)[1] for w in m['wires'] for r in ([w['frm']]+([w['to']] if to_die(w) else [])) if r.split('.',1)[0]==n}
def tol_pads(m,die=None):
    "the pads a placement tolerance holds: every pad of the die that has a wire on it"
    n=(die_named(m,die) if die else m['die'])['name'];P=[p for p in m['pads'] if p.get('die',m['die']['name'])==n];used=bonded(m,n)
    return [p for p in P if p['name'] in used] or P
def tol_die(m,t):
    "the die a tolerance applies to; the first die when it names none there is"
    return next((d for d in dies(m) if d['name']==t.get('applies')),m['die'])
def corners(m,t=None):
    """die positions at the edge of its zone: eight shifts of half the diameter, and the largest turn about the die's centre
    that keeps every bonded pad's centre in its circle. t is a tolerance; m['tol'] by default."""
    t=t or m['tol'];h=t['width']/2;d=tol_die(m,t)
    R=max(math.hypot(p['x']+p['w']/2-d['w']/2,p['y']+p['h']/2-d['h']/2) for p in tol_pads(m,d['name']))
    th=2*math.asin(min(1,h/(2*R))) if R else 0.0
    S=[(h*math.cos(a),h*math.sin(a)) for a in (k*math.pi/4 for k in range(8))]
    return [(f"{x:.1f},{y:.1f}",x,y,0) for x,y in S]+[(f"turn {g*math.degrees(th):+.2f} deg",0,0,g*th) for g in(1,-1)]
def box_gap(a,b):
    "gap between two boxes (x0,y0,x1,y1); 0 when they touch or overlap"
    return math.hypot(max(a[0]-b[2],b[0]-a[2],0),max(a[1]-b[3],b[1]-a[3],0))
def seg_box(p,r,b):
    "distance from segment p-r to box b; 0 when it enters the box"
    if any(b[0]<=x<=b[2] and b[1]<=y<=b[3] for x,y in(p,r)): return 0.0
    E=[((b[0],b[1]),(b[2],b[1])),((b[2],b[1]),(b[2],b[3])),((b[2],b[3]),(b[0],b[3])),((b[0],b[3]),(b[0],b[1]))]
    return min(segd(p,r,c,e) for c,e in E)
def fid_check(m):
    "F1 to F6 in SPEC.md. Returns a summary per frame, errors, warnings and notes."
    F=m.get('fid',[]);D=dies(m);many=len(D)>1;out=[];warn=[];note=[];summ={}
    clr=m['rules'].get('fid',0)
    for fr in ('board',*(d['name'] for d in D)):
        al=[f for f in F if f.get('frame','board')==fr and f.get('role','align')=='align']
        if len(al)<2: warn.append(f"F1 {fr}: {len(al)} align fiducial{'' if len(al)==1 else 's'}, so the bonding house picks its own")
        s=dict(align=len(al))
        if len(al)>=2:   # F4: the farthest-apart pair, and how far its find error is levered out to the bonds it carries
            P=[(fref(f,m),f) for f in al]
            (a,fa),(b,fb)=max(((P[i],P[j]) for i in range(len(P)) for j in range(i+1,len(P))),key=lambda ab:math.dist(ab[0][0],ab[1][0]))
            sp=math.dist(a,b);mid=((a[0]+b[0])/2,(a[1]+b[1])/2)
            # the bonds it carries: second bonds on lands for the board, and every bond on its pads for a die
            bonds=[(w['x2'],w['y2']) for w in m['wires'] if not to_die(w)] if fr=='board' else \
                  [(w['x1'],w['y1']) for w in m['wires'] if pad_die(m,w['frm'])['name']==fr]+[(w['x2'],w['y2']) for w in m['wires'] if to_die(w) and pad_die(m,w['to'])['name']==fr]
            far=max((math.dist(mid,p) for p in bonds),default=0)
            s.update(pair=f"{fa['name']} {fb['name']}",spacing=round(sp,1),lever=round(far/sp,3))
            if fr!='board':   # F5: two of a kind, point-symmetric about the die centre
                ba,bb=fbox(fa),fbox(fb)
                same=fa.get('shape','circle')==fb.get('shape','circle') and abs((ba[2]-ba[0])-(bb[2]-bb[0]))<1 and abs((ba[3]-ba[1])-(bb[3]-bb[1]))<1
                if same and math.dist(mid,dcentre(die_named(m,fr)))<1:
                    warn.append(f"F5 {fr}: {fa['name']} and {fb['name']} look alike and sit opposite each other, so a die turned 180 deg looks the same to them")
        summ[fr]=s
    for f in F:
        b=fbox(f)
        if f.get('frame','board')=='board':
            B=m.get('board')
            if B and not(B['x']<=b[0] and b[2]<=B['x']+B['w'] and B['y']<=b[1] and b[3]<=B['y']+B['h']): out.append(f"F2 {f['name']}: not inside the substrate outline")
            for d in D:
                fl=fillet(m,d);bb,(x0,y0,x1,y1)=in_frame(d,b)
                if box_gap(bb,(x0-fl,y0-fl,x1+fl,y1+fl))==0: out.append(f"F2 {f['name']}: under the die "+(f"{d['name']} " if many else "")+"or its attach fillet")
            for l in m['lands']:
                g=box_gap(b,(l['x'],l['y'],l['x']+l['w'],l['y']+l['h']))
                if g==0 or g<clr: out.append(f"F3 {f['name']}: land {l['name']} is {g:.0f} um away (rule {n(clr)})")
            for w in m['wires']:
                g=seg_box((w['x1'],w['y1']),(w['x2'],w['y2']),b)
                if g==0 or g<clr: out.append(f"F3 {f['name']}: wire {w['name']} is {g:.0f} um away (rule {n(clr)})")
        else:
            d=die_named(m,f['frame']);used=bonded(m,d['name'])
            if not(0<=b[0] and b[2]<=d['w'] and 0<=b[1] and b[3]<=d['h']): out.append(f"F2 {d['name']}.{f['name']}: not inside the die outline")
            for p in m['pads']:
                if p.get('die',m['die']['name'])==d['name'] and p['name'] in used and box_gap(b,(p['x'],p['y'],p['x']+p['w'],p['y']+p['h']))==0:
                    note.append(f"F6 {d['name']}.{f['name']}: overlaps pad {p['name']}, which gets a ball")
    return summ,out,warn,note
def check(m):
    """Every rule, on every die. Returns (results, errors). With a placement tolerance, each die that has one is moved to
    the edges of its zone, one die at a time, and an error there that the placement drawn doesn't have is reported.
    results['place'] says what the zone costs: for the die, or by die name when the file has several tolerances."""
    res,out=_check(m);nom=set(out);T=tols(m)
    fs,fo,fw,fn=fid_check(m);res['fid']=fs;out+=fo
    if m.get('seal'):   # read by rd(); a model built in Python has none to report
        res['seal']=m['seal']
        if m['seal'] in SEAL_SAYS: lv,x=SEAL_SAYS[m['seal']]; (out if lv=='error' else fw if lv=='warn' else fn).append(x)
    if fw: res['warn']=fw
    if fn: res['note']=fn
    if not T: return res,out
    D=dies(m);names={d['name'] for d in D};places={}
    for t in T:
        pre='placement' if len(T)==1 else f"placement {t.get('applies') or '?'}"
        if t.get('char','position')!='position': out.append(f"{pre}: wb:char=\"{t['char']}\" is not position, the only characteristic this draft has")
        if t.get('modifier','CZ')!='CZ': out.append(f"{pre}: wb:modifier=\"{t['modifier']}\" is not CZ")
        ap=t.get('applies',m['die']['name'])
        if ap not in names: out.append(f"{pre}: the tolerance applies to {ap}, and there is no die by that name")
        if not t['width']>0: out.append(f"{pre}: wb:tol must be a diameter in um greater than 0"); continue
        have={s.get('datum') for s in m['stack']}|{f.get('datum') for f in m.get('fid',[])}
        out+=[f"{pre}: datum {k} is not on any element" for k in t['datums'].split() if k not in have]
        if ap not in names and len(D)>1: continue   # no die to move
        d=tol_die(m,t);C=corners(m,t);P=dict(tol=t['width'],turn=math.degrees(C[-2][3]),edge=1e9,gap=1e9,land=1e9)
        for lbl,dx,dy,th in C:
            r,e=_check(shift(m,dx,dy,th,d['name'])); out+=[f"{pre} {lbl}: {x}" for x in e if x not in nom]
            for k in('edge','gap','land'): P[k]=min(P[k],r[k])
        places[d['name']]=P
    if places: res['place']=next(iter(places.values())) if len(T)==1 else places
    return res,out
def place_limit(m,dirs=8,die=None):
    """largest shift and turn of one die (the first by default) that pass every check when the bonder finds the die, and
    the shift a blind bonder allows. A check that fails where the die is drawn doesn't count against it."""
    d=die_named(m,die) if die else m['die'];nom=set(_check(m)[1])
    fails=lambda dx,dy,th:[e for e in _check(shift(m,dx,dy,th,d['name']))[1] if e not in nom]
    def most(f,hi):
        lo=0.0
        for _ in range(30):
            mid=(lo+hi)/2
            if f(mid): hi=mid
            else: lo=mid
        return lo
    s,a=min((most(lambda v:fails(v*math.cos(a),v*math.sin(a),0),2000),a) for a in (2*math.pi*i/dirs for i in range(dirs)))
    why=fails((s+1)*math.cos(a),(s+1)*math.sin(a),0)
    tu=min(most(lambda v:fails(0,0,g*v),0.5) for g in(1,-1))
    pads={pad_ref(m,p):p for p in m['pads']};pf={p['name']:p for p in m['prof']}
    # blind: bond points stay where they were programmed, so each ball (drawn at 1.3 d radius) must stay on its pad
    B=[(min(gx-p['x'],p['x']+p['w']-gx,gy-p['y'],p['y']+p['h']-gy)-1.3*pf[w['profile']]['d'],w['name'])
       for w in m['wires'] if pad_die(m,w['frm']) is d and w['frm'] in pads and (pf.get(w['profile']) or {}).get('d')
       for p,(gx,gy) in [(pads[w['frm']],from_board(d,w['x1'],w['y1']))]]
    bl,bw=min(B) if B else (None,None)
    return dict(shift=s,why=why[0] if why else '',turn=math.degrees(tu),blind=bl,blind_why=f"{bw}: ball leaves its pad" if bw else '')
def place_limits(m,dirs=8):
    "place_limit() for every die, by name"
    return {d['name']:place_limit(m,dirs,d['name']) for d in dies(m)}
def canon(m):
    def clean(w): return {k:v for k,v in w.items() if k!='sw'}
    x=dict(m);x['wires']=[clean(w) for w in m['wires']]
    if 'tol' in m: x['tol']={k:v for k,v in m['tol'].items() if k in('width','datums')}
    return x
def export(m,base):
    import ezdxf   # only export needs it, so check and place run with lxml alone (the wbsvg reader needs neither)
    pf={p['name']:p for p in m['prof']};zt={d['name']:ztop(m,d) for d in dies(m)}
    z1=lambda w:zt[pad_die(m,w['frm'])['name']]; z2=lambda w:zt[pad_die(m,w['to'])['name']] if to_die(w) else 0   # a land is at 0, the board's top
    cx,cy=dcentre(m['die'])   # exports are centred on the (first) die
    with open(base+'.bondlist.csv','w',newline='') as f:
        c=csv.writer(f);c.writerow("seq tier wire net from to x1_um y1_um z1_um x2_um y2_um z2_um profile".split())
        for w in sorted(m['wires'],key=lambda w:w['seq']):
            c.writerow([w['seq'],w['tier'],w['name'],w['net'],w['frm'],w['to'],n(w['x1']-cx),n(cy-w['y1']),n(z1(w)),n(w['x2']-cx),n(cy-w['y2']),n(z2(w)) if to_die(w) else 0,w['profile']])
    if m.get('fid'):   # reference points, in the bond list's die-centred, y-up frame
        with open(base+'.fiducials.csv','w',newline='') as f:
            c=csv.writer(f);c.writerow("frame name role datum x_um y_um".split())
            for fd in m['fid']:
                x,y=fref(fd,m);c.writerow([fd.get('frame','board'),fd['name'],fd.get('role','align'),fd.get('datum',''),n(x-cx),n(cy-y)])
    d=ezdxf.new('R2010');ms=d.modelspace();d.header.custom_vars.append("MadeWith",MADE_WITH)
    for w in m['wires']:
        p=pf[w['profile']];sp=math.dist((w['x1'],w['y1']),(w['x2'],w['y2']))
        if not sp: continue
        ux,uy=(w['x2']-w['x1'])/sp,(w['y2']-w['y1'])/sp;a,b=z1(w),z2(w)
        ms.add_polyline3d([(w['x1']+ux*x-cx,cy-(w['y1']+uy*x),a+z) for x,z in loop(p['moves'],sp,b-a)],dxfattribs={'layer':f"WIRE_T{w['tier']}"})
    d.saveas(base+'.dxf')
def main(argv=None):
    import argparse, json
    p=argparse.ArgumentParser(description="drc: check, place and export wirebond.svg (.wb.svg) files",epilog=f"Part of {PROJECT}: {PROJECT_URL}")
    sub=p.add_subparsers(dest="cmd",required=True)
    c=sub.add_parser("check",help="validate a .wb.svg"); c.add_argument("file")
    e=sub.add_parser("export",help="write bondlist CSV and 3D DXF"); e.add_argument("file"); e.add_argument("base")
    pl=sub.add_parser("place",help="how far each die can move or turn before a check fails"); pl.add_argument("file"); pl.add_argument("--dirs",type=int,default=72)
    a=p.parse_args(argv)
    try: m=rd(a.file)
    except (ImportError,OSError,ValueError) as e: print(f"drc: {a.file}: {e}",file=sys.stderr); return 2
    if a.cmd=="place":   # one die's limits, or each die's by name
        L=place_limits(m,a.dirs); print(json.dumps(next(iter(L.values())) if len(L)==1 else L,indent=2)); return 0
    if a.cmd=="check":
        res,errs=check(m); print(json.dumps(res,indent=2))
        for x in res.get('note',[]): print("NOTE",x)
        for x in res.get('warn',[]): print("WARN",x)
        for x in errs: print("ERROR",x)
        print(f"{len(errs)} error(s)"); return 1 if errs else 0
    export(m,a.base); print("wrote",a.base+".bondlist.csv",a.base+".dxf"); return 0
if __name__=="__main__":
    sys.exit(main())
