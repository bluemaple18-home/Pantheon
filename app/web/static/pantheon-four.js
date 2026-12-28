// Pantheon 質感外衣：會回應手指與捲動的星圖背景＋跟手反光。不改頁面內容與排版。
{
const pageScene = document.body.dataset.familyScene;
const familyKinds = {fortune: 0, personality: 1, tarot: 2, astro: 3};
const familyKind = familyKinds[document.body.dataset.productTheme] ?? 1;
const calm=matchMedia('(prefers-reduced-motion: reduce)').matches,$$=q=>[...document.querySelectorAll(q)];
const dm=(a,b,k,dt)=>a+(b-a)*(1-Math.exp(-k*dt)),cl=(x,a,b)=>x<a?a:x>b?b:x;
// 反光層
const lit=$$('.home-article-card,.content-hub-grid a,#editorial-policy').map(el=>{const mk=c=>{const i=document.createElement('i');i.className='lx '+c;i.setAttribute('aria-hidden','true');i.append(document.createElement('b'));el.append(i);return i.firstChild};return{el,b:[mk('f'),mk('e')],on:false}});
const io=new IntersectionObserver(es=>es.forEach(e=>{const o=lit.find(l=>l.el===e.target);if(o)o.on=e.isIntersecting}),{rootMargin:'80px'});lit.forEach(l=>io.observe(l.el));
if(!calm){const r=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('on');r.unobserve(e.target);setTimeout(()=>e.target.classList.remove('sk-in','on'),1300)}}),{rootMargin:'0px 0px -4% 0px'});
 $$('.home-article-card,.content-hub-grid a').forEach(e=>{if(e.getBoundingClientRect().top>innerHeight){e.classList.add('sk-in');r.observe(e)}})}
// 背景
const cv=document.createElement('canvas');cv.id='pantheon-sky';cv.setAttribute('aria-hidden','true');
const gl=cv.getContext('webgl2',{alpha:false,antialias:false,powerPreference:'high-performance'});
const VS=`#version 300 es
in vec2 p;void main(){gl_Position=vec4(p,0.,1.);}`;
const FS=`#version 300 es
precision highp float;out vec4 o;
uniform vec2 uS,uC,uP;uniform float uTouch,uD,uT,uY,uR,uE,uV,uK,uB;uniform vec4 uW[3],uX;uniform sampler2D uDy,uVe,uGl;
float h1(vec2 p){p=fract(p*vec2(123.34,456.21));p+=dot(p,p+45.32);return fract(p.x*p.y);}
float ns(vec2 p){vec2 i=floor(p),f=fract(p);f=f*f*(3.-2.*f);return mix(mix(h1(i),h1(i+vec2(1,0)),f.x),mix(h1(i+vec2(0,1)),h1(i+vec2(1,1)),f.x),f.y);}
float fbm(vec2 p){float a=.5,s=0.;for(int i=0;i<4;i++){s+=a*ns(p);p=mat2(1.6,1.2,-1.2,1.6)*p+9.7;a*=.5;}return s;}
vec3 stars(vec2 s,float cell,float par,float pw,float sz){vec2 q=s+vec2(0.,uY*par);q/=cell;vec2 id=floor(q),f=fract(q)-.5;float h=h1(id+cell);vec2 k=f-(vec2(h1(id+1.7),h1(id+9.1))-.5)*.72;
 float m=pow(h,pw)*(.62+.38*sin(uT*(.5+h1(id+3.)*1.8)+h*50.));float sl=abs(uB)*par*150.;float r=length(vec2(k.x*cell,max(abs(k.y*cell)-min(sl,cell*.36),0.)));m*=1.+abs(uB)*.5;vec3 c=mix(vec3(.66,.86,1.),vec3(1.,.82,.55),step(.62,h1(id+4.4)));
 float big=smoothstep(.955,1.,h);big*=big;float fl=big*(exp(-abs(k.x)*cell*1.7)*exp(-abs(k.y)*cell*.16)+exp(-abs(k.y)*cell*1.7)*exp(-abs(k.x)*cell*.16))*.42;
 return c*m*(exp(-r*r/(sz*sz))*1.05+exp(-r/(sz*3.4))*.10+fl);}
void main(){vec2 s0=vec2(gl_FragCoord.x,uS.y*uD-gl_FragCoord.y)/uD;vec2 tv=vec2(s0.x/uS.x,1.-s0.y/uS.y);
 // 手指推動的水流，把星星與星雲一起帶歪；點一下的波紋像透鏡掃過
 vec4 VM=texture(uVe,tv);vec2 V=VM.xy*vec2(1.,-1.),M=VM.zw*vec2(1.,-1.);vec2 s=s0-clamp(V*.012,-14.,14.)-M*.20;float rim=0.;
 for(int i=0;i<3;i++){vec4 w=uW[i];if(w.w>.002){vec2 e=s0-w.xy;float l=length(e),b=(l-w.z)/(15.+w.z*.07),g=exp(-b*b)*w.w;s-=e/max(l,1.)*g*24.;rim+=g*(.35+.65*smoothstep(-1.2,.6,b));}}
 vec2 tq=max(uX.xy-s0,s0-uX.zw);float tx=mix(.24,1.,smoothstep(-7.,19.,max(tq.x,tq.y)));vec2 u=(s-M*.80)/uS.y;float y=s.y/uS.y;
 vec3 c=mix(vec3(.0030,.0080,.0185),vec3(.0030,.0036,.0145),smoothstep(0.,1.,y));
 // 綢緞般的星雲：藍綠、靛、酒紅
 vec2 w=vec2(u.x*1.5,(s.y-M.y*.80+uY*.10)/uS.y*1.15);float t=uT*.018;vec2 q=vec2(fbm(w*1.6+t),fbm(w*1.6+vec2(5.2,1.3)-t*.8));float f=fbm(w*1.7+q*1.9+vec2(-t,t*.6));
 float rg=smoothstep(.36,.82,f);float fz=1.-abs(fract(f*4.2+q.x*.6)*2.-1.);float fo=fz*fz*fz*fz*rg;
 vec3 nb=mix(vec3(.004,.074,.082),vec3(.020,.020,.150),smoothstep(.30,.70,q.x));nb=mix(nb,vec3(.082,.010,.062),smoothstep(.50,.76,q.y)*.70);
 c+=nb*(rg*.42+fo*1.05)*(1.+.35*uV);
 c+=vec3(.0,.030,.036)*exp(-length((s-vec2(uS.x*.8,-uY*.5))/uS.y)*3.2);
 c+=stars(s,23.,.05,16.,.62)*.75+stars(s+71.,47.,.12,12.,.85)*.95+stars(s+213.,109.,.26,7.,1.20)*1.10;
 // 金塵
 vec2 gd=s+vec2(sin(uT*.13+s.y*.004)*14.,uT*5.);c+=stars(gd,163.,.42,5.,1.05)*vec3(1.,.72,.38)*.42;
 // 背景只提供暖光，立體軌道全部交由前景的獨立控制器繪製。
 vec2 d=s-uC;
 c+=vec3(.085,.040,.010)*exp(-dot(d,d)/max(1.,uR*uR*1.7))*uK;
 // 流星
 float cy=floor(uT/8.5),ft=fract(uT/8.5)*8.5;if(ft<1.1&&uT>4.){vec2 a=vec2((.25+.75*h1(vec2(cy,2.)))*uS.x,(.03+.35*h1(vec2(cy,7.)))*uS.y),v=normalize(vec2(-1.,.52));vec2 p=s-a-v*ft*520.;float al=dot(p,v),ac=dot(p,vec2(-v.y,v.x));c+=vec3(.85,.93,1.)*exp(-ac*ac*1.1)*exp(al*.022)*step(al,0.)*smoothstep(1.1,.55,ft)*smoothstep(0.,.12,ft)*.85;}
 // 手指附近的暖光
 vec2 pd=(s0-uP)/uS.y;c+=vec3(.016,.017,.026)*exp(-dot(pd,pd)*13.);
 // 手指劃過，星雲的綢緞褶子被拖動並染上光
 vec3 dy=texture(uDy,tv).rgb;float dm=max(dy.r,max(dy.g,dy.b));if(dm>.004){float am=smoothstep(0.,.50,dm);vec3 hu=pow(clamp(dy/dm,0.,1.),vec3(1.3));
 float z=f*7.+q.x*1.7,z1=1.-abs(fract(z)*2.-1.),z2=1.-abs(fract(z*2.7+q.y*1.3)*2.-1.);float fold=z1*z1*z1,fine=pow(z2,7.);
 c+=(hu*(.022+.42*fold+.15*fine)+mix(hu,vec3(1.,.88,.66),.65)*pow(z1,14.)*.34)*am*tx;}
 // 點光有細小暖芯與冷色暈光
 vec2 light=(s0-uP)/vec2(84.);
 float radius=dot(light,light);
 c+=(vec3(1.,.77,.49)*rim*.13+(.035*vec3(.3,.55,1.)*exp(-radius)+vec3(.34,.19,.08)*exp(-radius*12.))*uTouch)*tx;
 c*=uE*(.62+.38*tx);c=c/(1.+max(c.r,max(c.g,c.b))*.35);c=pow(clamp(c,0.,1.),vec3(1./2.2));
 vec2 vg=(s/uS-.5);c*=1.-.30*dot(vg,vg)*2.;c+=(h1(gl_FragCoord.xy*.013+fract(uT))-.5)*.016;o=vec4(clamp(c,0.,1.),1.);}`;
// 四種面相的圖樣：命盤、人格、塔羅、星座。全部用線條即時畫成貼圖。
const TAU=Math.PI*2,BR='子丑寅卯辰巳午未申酉戌亥',MB='EISNTFJP';
const ZO=['M4 10C3 5 5 3 7.500 3 11 3 12 8 12 21M20 10C21 5 19 3 16.500 3 13 3 12 8 12 21','M4 3c1 5 4 7 8 7s7-2 8-7M6.500 15.500a5.500 5.500 0 1 0 11 0 5.500 5.500 0 1 0-11 0','M5 3c4 2.500 10 2.500 14 0M5 21c4-2.500 10-2.500 14 0M9 4.500v15M15 4.500v15','M4.500 9.500a3 3 0 1 0 6 0 3 3 0 1 0-6 0M13.500 14.500a3 3 0 1 0 6 0 3 3 0 1 0-6 0M4.500 9C6 4 15 3.500 20.500 7M19.500 15C18 20 9 20.500 3.500 17','M4.500 14a3 3 0 1 0 6 0 3 3 0 1 0-6 0M10 12.500C8 8 8 3.500 12.500 3.500S17 8 15.500 12s-2 8 1 8.500 3.500-1 3.500-2','M3 5c2 0 2.500 1.500 2.500 3v10M5.500 8c0-4 5-4 5 0v10M10.500 8c0-4 5-4 5 0v9c0 2.500 2 4 4 4M15.500 10c2-3 5.500-2 5 1.500S16 18 13 20.500','M3 20h18M3 16h6c-2.500-1.500-3.500-3.500-3.500-5.500a6.500 6.500 0 0 1 13 0c0 2-1 4-3.500 5.500h6','M3 5c2 0 2.500 1.500 2.500 3v10M5.500 8c0-4 5-4 5 0v10M10.500 8c0-4 5-4 5 0v9c0 2 1.500 3 3 3h2.500M18.500 17.500l2.500 2.500-2.500 2.500','M4 20L20 4M11 4h9v9M6.500 11l6.500 6.500','M3 5c2 0 3 2 3 4v8M6 9c0-4 5.500-5 5.500 0v8c0 2-1 4-3 4M11.500 15a3.500 3.500 0 1 1 3.500 3.500c-2 0-3.500-1.500-3.500-3.500','M3 10l3.500-3 3 3 3.500-3 3 3 3.500-3 2 2M3 17l3.500-3 3 3 3.500-3 3 3 3.500-3 2 2','M6 3c4 5 4 13 0 18M18 3c-4 5-4 13 0 18M4 12h16'];
const CARD='M6 2.500h12v19H6zM12 7.500l3 4.500-3 4.500-3-4.500z',TA=['M8 12a4 4 0 1 0 8 0 4 4 0 1 0-8 0M12 2v4M12 18v4M2 12h4M18 12h4M5 5l2.800 2.800M16.200 16.200L19 19M19 5l-2.800 2.800M7.800 16.200L5 19',CARD,'M15 3A9.500 9.500 0 1 0 15 21 7.500 9 0 0 1 15 3z','M12 2l2 8 8 2-8 2-2 8-2-8-8-2 8-2z',CARD,'M6 4h12c0 6-2 9-6 9S6 10 6 4zM12 13v6M8 21h8',CARD,'M12 2v14M8 14h8M12 16v6M10.500 5L12 2l1.500 3',CARD,'M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 4.500l4.400 13.500L4.900 9.700h14.200L7.600 18z',CARD,'M2 12c5-7 15-7 20 0-5 7-15 7-20 0zM9 12a3 3 0 1 0 6 0 3 3 0 1 0-6 0'];
const FT=s=>`600 ${s}px "Noto Serif TC","Songti TC","Noto Serif CJK TC",serif`;
function glyphs(){const c=document.createElement('canvas'),S=64;c.width=S*12;c.height=S*4;const g=c.getContext('2d');g.fillStyle='#000';g.fillRect(0,0,c.width,c.height);g.strokeStyle=g.fillStyle='#fff';g.lineCap=g.lineJoin='round';g.textAlign='center';g.textBaseline='middle';
 for(let i=0;i<12;i++){g.font=FT(42);g.fillText(BR[i],S*(i+.5),S*.53);g.font=FT(46);g.fillText(MB[i%8],S*(i+.5),S*1.54);for(const[r,d]of[[2,TA[i]],[3,ZO[i]]]){g.save();g.translate(S*i+11,S*r+11);g.scale(1.75,1.75);g.lineWidth=1.7;g.stroke(new Path2D(d));g.restore()}}return c}
// 八格圖集：0 命盤 1 人格 2 星座輪 3 牌背 4 太陽 5 月亮 6 星星 7 命運之輪
function plates(){const c=document.createElement('canvas'),S=512;c.width=S*4;c.height=S*2;const g=c.getContext('2d');g.fillStyle='#000';g.fillRect(0,0,c.width,c.height);g.lineCap=g.lineJoin='round';g.textAlign='center';g.textBaseline='middle';
 const ink=(a,w)=>{g.strokeStyle=g.fillStyle=`rgba(255,255,255,${a})`;if(w)g.lineWidth=w},cir=(x,y,r,f)=>{g.beginPath();g.arc(x,y,r,0,TAU);f?g.fill():g.stroke()},seg=(...p)=>{g.beginPath();g.moveTo(p[0],p[1]);for(let i=2;i<p.length;i+=2)g.lineTo(p[i],p[i+1]);g.stroke()},pol=(r,a)=>[Math.cos(a)*r,Math.sin(a)*r];
 const cell=(i,f)=>{g.save();g.beginPath();g.rect(S*(i%4),S*(i>>2),S,S);g.clip();g.translate(S*(i%4)+S/2,S*(i>>2)+S/2);f();g.restore()};
 const rim=n=>{ink(1,3);cir(0,0,246);ink(.7,1.5);cir(0,0,236);for(let i=0;i<n;i++){const a=i/n*TAU,m=i%(n/12)===0;ink(m?1:.55,m?2.5:1.3);seg(...pol(236,a),...pol(m?224:230,a))}},star=(x,y,R,r,n,f)=>{g.beginPath();for(let i=0;i<n*2;i++){const[p,q]=pol(i%2?r:R,i*Math.PI/n-Math.PI/2);i?g.lineTo(x+p,y+q):g.moveTo(x+p,y+q)}g.closePath();f?g.fill():g.stroke()};
 cell(0,()=>{rim(72);ink(.9,2);cir(0,0,192); // 八卦＋十二宮
  [7,3,5,1,6,2,4,0].forEach((b,i)=>{g.save();g.rotate(i*TAU/8);ink(1);for(let j=0;j<3;j++){const y=-219+j*9.500;if(b>>j&1)g.fillRect(-21,y,42,5);else{g.fillRect(-21,y,17.500,5);g.fillRect(3.500,y,17.500,5)}}g.restore()});
  const h=128,q=h/2;ink(1,3);g.strokeRect(-h,-h,h*2,h*2);ink(.85,1.8);g.strokeRect(-h+6,-h+6,h*2-12,h*2-12);g.strokeRect(-q,-q,h,h);for(const s of[-1,0,1]){if(s){seg(-h,s*q,h,s*q===0?0:s*q);seg(s*q,-h,s*q,h)}}seg(0,-h,0,-q);seg(0,q,0,h);seg(-h,0,-q,0);seg(q,0,h,0);
  g.save();g.beginPath();g.rect(-q+1,-q+1,h-2,h-2);g.fillStyle='#000';g.fill();g.restore();ink(1);const P=[[-1.5,-1.5,5],[-.5,-1.5,6],[.5,-1.5,7],[1.5,-1.5,8],[1.5,-.5,9],[1.5,.5,10],[1.5,1.5,11],[.5,1.5,0],[-.5,1.5,1],[-1.5,1.5,2],[-1.5,.5,3],[-1.5,-.5,4]];g.font=FT(32);for(const[x,y,i]of P)g.fillText(BR[i],x*q,y*q+2);g.font=FT(86);g.fillText('命',0,4)});
 cell(1,()=>{rim(72);for(const r of[178,128,78]){ink(r>150?.9:.45,r>150?2:1.3);cir(0,0,r)}ink(1);g.font=FT(46);const v=[.92,.55,.84,.48,.95,.62,.78,.44],pt=[];'ENTJISFP'.split('').forEach((l,i)=>{const a=i*TAU/8-Math.PI/2;ink(1);const[x,y]=pol(204,a);g.fillText(l,x,y+2);ink(.5,1.4);seg(0,0,...pol(178,a));pt.push(...pol(178*v[i],a))});
  ink(1,3.4);g.beginPath();g.moveTo(pt[0],pt[1]);for(let i=2;i<16;i+=2)g.lineTo(pt[i],pt[i+1]);g.closePath();g.stroke();ink(.13);g.fill();ink(1);for(let i=0;i<16;i+=2)cir(pt[i],pt[i+1],6.500,1);ink(.95,2.6);cir(-24,0,44);cir(24,0,44)});
 cell(2,()=>{rim(72);ink(.9,2);cir(0,0,172);for(let i=0;i<12;i++){const a=i*TAU/12-Math.PI/2;ink(.75,1.8);seg(...pol(172,a),...pol(224,a));const[x,y]=pol(198,a+TAU/24);g.save();g.translate(x,y);g.rotate(a+TAU/24+Math.PI/2);g.translate(-24,-24);g.scale(2,2);ink(1,2.25);g.stroke(new Path2D(ZO[i]));g.restore()}
  for(const[k,al]of[[4,.84],[3,.52]])for(let i=0;i<12;i++){ink(al,2.6);seg(...pol(168,i*TAU/12),...pol(168,(i+k)*TAU/12))}g.fillStyle='#000';cir(0,0,50,1);ink(1,2.6);cir(0,0,24);for(let i=0;i<16;i++)seg(...pol(30,i*TAU/16),...pol(i%2?38:47,i*TAU/16))});
 const frame=(t)=>{ink(1,4);g.beginPath();g.roundRect(-143,-250,286,500,17);g.stroke();ink(.8,1.8);g.beginPath();g.roundRect(-131,-238,262,476,10);g.stroke();if(t){g.font=FT(30);ink(1);g.fillText(t,0,-212);ink(.8,1.8);seg(-131,-190,131,-190)}for(const x of[-1,1])for(const y of t?[1]:[-1,1]){ink(.9,2);g.beginPath();g.arc(x*131,y*238,26,0,TAU);g.save();g.clip();g.restore();for(const r of[16,26]){g.beginPath();g.arc(x*131,y*238,r,x>0?(y>0?Math.PI:Math.PI/2):(y>0?-Math.PI/2:0),x>0?(y>0?Math.PI*1.5:Math.PI):(y>0?0:Math.PI/2));g.stroke()}}};
 cell(3,()=>{frame();for(let i=0;i<48;i++){ink(i%4?.4:.9,i%4?1.2:2);const a=i*TAU/48;seg(...pol(74,a),...pol(i%4?104:118,a))}ink(1,2.6);cir(0,0,70);cir(0,0,60);star(0,0,56,13,8,1);for(const y of[-1,1]){ink(1,2.4);g.beginPath();g.arc(0,y*172,24,0,TAU);g.stroke();ink(1);g.beginPath();g.arc(0,y*172,24,-Math.PI/2,Math.PI/2);g.fill();for(const x of[-58,58]){ink(1);star(x,y*172,13,3,4,1)}}});
 cell(4,()=>{frame('XIX');ink(1,3);cir(0,-40,128);for(let i=0;i<24;i++){const a=i*TAU/24;ink(1,i%2?2:3.4);if(i%2)seg(...pol(66,a),...pol(104,a));else{g.beginPath();const p=pol(62,a-.09),q=pol(122,a),r=pol(62,a+.09);g.moveTo(p[0],p[1]-40);g.lineTo(q[0],q[1]-40);g.lineTo(r[0],r[1]-40);g.stroke();continue}}g.fillStyle='#000';ink(1,3.4);cir(0,-40,56);ink(.7,1.6);cir(0,-40,46);ink(.22);cir(0,-40,44,1);for(const[y,h]of[[128,34],[160,26],[192,18]]){ink(.9,2.2);g.beginPath();g.moveTo(-131,y);g.bezierCurveTo(-60,y-h,-40,y+h,20,y);g.bezierCurveTo(60,y-h,100,y,131,y-8);g.stroke()}});
 cell(5,()=>{frame('XVIII');ink(1,3.4);cir(0,-84,62);ink(1);g.beginPath();g.arc(0,-84,62,-Math.PI/2,Math.PI/2);g.bezierCurveTo(-4,-44,-4,-124,0,-146);g.fill();for(let i=0;i<20;i++){const a=i*TAU/20;ink(.9,2);const p=pol(72,a),q=pol(i%2?84:96,a);seg(p[0],p[1]-84,q[0],q[1]-84)}for(const s of[-1,1]){ink(1,2.6);seg(s*112,196,s*112,58,s*72,58,s*72,196);seg(s*118,58,s*118,42,s*104,42,s*104,50,s*96,50,s*96,42,s*82,42,s*82,50,s*66,50,s*66,58);ink(1);g.fillRect(s*92-6,86,12,24)}ink(.9,2.2);g.beginPath();g.moveTo(-34,236);g.bezierCurveTo(-60,170,40,160,-4,96);g.moveTo(34,236);g.bezierCurveTo(10,180,80,150,6,96);g.stroke()});
 cell(6,()=>{frame('XVII');ink(1,3);star(0,-70,92,24,8,0);ink(.5);star(0,-70,60,14,8,1);for(const[x,y]of[[-94,-146],[94,-146],[-100,-30],[100,-30],[-70,50],[70,50],[0,64]]){ink(1);star(x,y,17,4,4,1)}for(let j=0;j<5;j++){ink(1-j*.13,2.2);g.beginPath();for(let x=-131;x<=131;x+=4){const y=116+j*24+Math.sin(x*.05+j*1.3)*7;x>-131?g.lineTo(x,y):g.moveTo(x,y)}g.stroke()}});
 cell(7,()=>{frame('X');const o=()=>g.translate(0,10);g.save();o();ink(1,3.2);cir(0,0,112);cir(0,0,82);ink(.8,1.8);cir(0,0,34);for(let i=0;i<8;i++){const a=i*TAU/8;ink(1,2.2);seg(...pol(34,a),...pol(82,a));const[x,y]=pol(97,a+TAU/16);ink(1);star(x,y,9,3,4,1)}ink(1);star(0,0,26,7,4,1);g.restore();for(const[x,y]of[[-96,-150],[96,-150],[-96,176],[96,176]]){ink(1,2);cir(x,y,16);star(x,y,11,3,4,1)}});
 return c}
const cvTex=(t,c)=>{gl.bindTexture(gl.TEXTURE_2D,t);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,c);gl.generateMipmap(gl.TEXTURE_2D);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR_MIPMAP_LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE)};
// 漂浮的器物：有前後景深，會朝手指傾斜；劃過會轉、牌會翻面
const OV=`#version 300 es
layout(location=0) in vec2 p;uniform vec2 S,C,Z;uniform mat3 R;out vec2 v;out vec2 z;void main(){vec2 q=clamp(p,-1.,1.);v=q;vec3 w=R*vec3(q*Z,0.);float h=1.-w.z/760.;vec2 s=C+w.xy/h;z=s;gl_Position=vec4((s.x/S.x*2.-1.)*h,(1.-s.y/S.y*2.)*h,0.,h);}`,OF=`#version 300 es
precision highp float;in vec2 v;in vec2 z;out vec4 o;uniform sampler2D A;uniform vec2 Z,E,uP;uniform vec3 T,N;uniform float a,b,k,l,f,d,spin;uniform vec4 X,uW[3];
void main(){vec2 q=vec2(v.x*f,v.y);if(length(q)>.73 && E==vec2(0.)){
  q=mat2(cos(spin),-sin(spin),sin(spin),cos(spin))*q;
 }
 vec2 hs=k>.5?vec2(145./512.,252./512.):vec2(.5);vec2 u=(E+.5+q*hs)*vec2(.25,.5);float n=texture(A,u,l).r,g=texture(A,u,l+3.2).r;
 float m;if(k>.5){vec2 e=abs(q*Z)-Z+Z.x*.12;m=smoothstep(1.5+l*2.,-1.-l*2.,length(max(e,0.))+min(max(e.x,e.y),0.)-Z.x*.12);}else m=smoothstep(1.,.96-l*.03,length(q));
 float lt=exp(-dot(z-uP,z-uP)/(150.*150.))*d;for(int i=0;i<3;i++){float e=(length(z-uW[i].xy)-uW[i].z)/38.;lt+=exp(-e*e)*uW[i].w*1.1;}
 vec2 t=max(X.xy-z,z-X.zw);float tx=mix(.14,1.,smoothstep(-5.,15.,max(t.x,t.y)));
 // 掠射光沿著浮雕紋路走，暗部保留琺瑯底色
 vec2 dir=(uP-z)/max(80.,length(uP-z));
 vec2 slope=vec2(dFdx(n),-dFdy(n));
 float emboss=clamp(dot(slope,dir)*1.8,-.48,.68);
 float angle=(q.x*.72+q.y)*2.6+N.x*5.+N.y*4.-dot(dir,vec2(1.6,1.1));
 float sh=.5+.5*cos(angle);
 sh=sh*sh*sh;
 float glint=exp(-abs(sin(angle*.5))*16.);
 vec3 enamel=mix(vec3(.023,.040,.089),T*.18,.44);
 vec3 alloy=mix(T,vec3(1.,.87,.55),.18);
 vec3 gold=mix(alloy,vec3(1.,.945,.79),.15+.54*sh);
 float bright=b*(.70+.40*sh)+min(1.,a+lt*.75)*.42;
 float edge=1.-abs(N.z);
 vec3 base=enamel*(.65+.70*sh)+T*(.05*lt+.09*edge*edge);
 float al=(k>.5?.94:.62)*m*mix(.34,1.,tx);
 vec3 lit=gold*n*bright+T*g*(.14+.29*a)+vec3(1.,.86,.64)*n*glint*(.32+lt);
 lit+=gold*emboss*(.16+.32*min(1.,lt));
 o=vec4(base*al+max(lit,vec3(0.))*m*tx,al);}`;

const TINT=[[1.,.44,.28],[1.,.74,.36],[.70,.50,1.],[.34,.86,.80]];let OP=null,tG=null,tP=null,OB=[],OT=1;
let grip=null,theme=null;
function place(){
 const m=W<=820, r=Math.min(W/390,1.25);
 OT=Math.max(H*2.2,1900);
 // 依首頁的空白區落點，讓各語系標題換行或控制列折行時仍保有操作空間。
 let L;
 if (pageScene) {
  // 內頁沿兩側放置該產品的原始圖層，正文、搜尋與右欄保留清楚的中央區。
  const sprite = [0, 1, 4, 2][familyKind];
  const scale = pageScene === 'product' ? 1 : pageScene === 'topic' ? .82 : .62;
  const radius = (m ? 58 : 105) * scale;
  L = [[familyKind, sprite, W*.97, H*.23, radius, .6, .15, -.25, .12],
       [familyKind, familyKind === 2 ? 6 : sprite, W*.025, H*.91, radius*.76, .42, -.25, .18, -.21]];
 } else {
 const bounds=el=>el.getBoundingClientRect();
 const copy=bounds(document.querySelector('.content-hero-copy'));
 const box=bounds(vis);
 const top=box.top+scrollY, bottom=box.bottom+scrollY;
 const edge=Math.min(box.left+18*r,W*.105);
 const high=top+39*r, low=bottom-28*r;
 const gap=Math.max(42,(copy.top-box.top)*.45);
 const first=copy.left+copy.width*.26, second=copy.left+copy.width*.76;
 const above=top+gap, below=copy.bottom+scrollY+Math.min(112,Math.max(70, gap+12));
 const s=Math.min(92,copy.width*.165,gap*.94);
 L=m?[
  [0,0,edge,high,38*r,.55,.12,-.24,0],
  [3,2,W-edge,high,38*r,.59,.14,.17,0],
  [1,1,edge,low,35*r,.49,-.16,.16,0],
  [2,6,W-edge-25*r,low-3*r,18*r,.53,.12,.21,-.24],
  [2,4,W-edge,low,22*r,.69,.12,-.16,.16],
  [2,5,40*r,bottom+380,41*r,.7,.2,.4,-.18],[0,0,W-60*r,bottom+500,121*r,.45,.22,-.3,0],
  [1,1,30*r,1220,112*r,.6,-.4,.5,0],[2,7,W-50*r,1320,44*r,.75,.2,-.4,.16],
  [3,2,60*r,1570,126*r,.5,.3,.45,0]
 ]:[
  [0,0,second,above,s,.58,.16,-.28,0],
  [3,2,first,above,s,.52,.26,.18,0],
  [1,1,first,below,Math.min(85,s),.55,-.26,.27,0],
  [2,6,second-s*.55,below,Math.min(39,s*.45),.48,.18,.26,-.19],
  [2,4,second+s*.18,below,Math.min(45,s*.52),.69,.19,-.19,.17]
 ];
 if(!m)L.push([0,0,W*.93,1070,161,.52,.28,-.38,0],[2,5,W*.064,1140,58,.68,.23,.4,-.15],
 [1,1,W*.95,1540,144,.57,-.34,-.43,0],[3,2,W*.05,1560,152,.48,.36,.34,0],[2,7,W*.935,1320,55,.68,.23,-.34,.13]);

 }
 const previous=OB;
 OB=L.map(([k,e,x,y,s,z,rx,ry,rz],i)=>({k,e,x,y,s,z,rx,ry,rz,X:rx,Y:ry,fl:0,w:0,a:0,i,goal:0})).sort((a,b)=>a.z-b.z);
 for (const b of OB) {
  const prev=previous.find(v=>v.i===b.i && v.k===b.k && v.e===b.e);
  if (!prev) continue;
  b.fl=prev.fl; b.goal=prev.goal; b.w=prev.w;
  if (grip?.item===prev) grip.item=b;
 }
}
function things(dt){if(!OP)return;const o=OP,pad=230,live=P.on>0;gl.enable(gl.BLEND);gl.blendFunc(gl.ONE,gl.ONE_MINUS_SRC_ALPHA);gl.useProgram(o.p);gl.bindVertexArray(quad2);gl.uniform2f(o.S,W,H);gl.uniform2f(o.uP,P.x,P.y);gl.uniform4f(o.X,...TX);gl.uniform4fv(o.uW,Wv);bt(o,'A',0,tP);gl.uniform1f(o.d,live?1:hand?.38:.12);
 for(const b of OB){const pr=.26+.34*b.z;let y=((b.y+pad-sy*(calm?1:pr))%OT+OT)%OT-pad,x=b.x;const t=calm?0:T;y+=Math.sin(t*.5+b.i*1.9)*6*b.z;x+=Math.cos(t*.37+b.i*2.3)*4*b.z;const card=b.k===2,hx=b.s,hy=card?b.s*252/145:b.s;
  const dx=P.x-x,dy=P.y-y,f=Math.exp(-(dx*dx+dy*dy)/((hy+70)*(hy+70)));let g=f*(live?.85:.2);if(live&&b.k===P.kd)g=Math.max(g,.82);for(const w of waves){const e=(Math.hypot(x-w.x,y-w.y)-w.R)/60;g=Math.max(g,Math.exp(-e*e)*w.k)}b.a=Math.max(b.a*Math.exp(-dt*.7),Math.min(1,g));
  if(!calm){
   // 拖曳期間位置由手指直接指定，放開後才回到定位角
   if(grip?.item!==b){
    if(b.k===3){
     b.w=dm(b.w,Math.sign(b.w||1)*.043,3.8,dt);
    }else{
     const target=card?b.goal:0;
     b.w+=((target-b.fl)*(card?74:46)-b.w*(card?13:11))*dt;
    }
    b.fl+=b.w*dt;
   }
   const near=(live?.34:hand?.15:.08)*f;
   b.Y=dm(b.Y,b.ry+cl(dx/hx,-1,1)*near,8,dt);
   b.X=dm(b.X,b.rx-cl(dy/hy,-1,1)*near*.68,8,dt);
  }

  b.cx=x;b.cy=y;if(y<-hy-80||y>H+hy+80)continue;
  gl.uniform1f(o.spin,b.fl);
  const az=b.rz+(card?Math.sin(t*.4+b.i)*.035:b.k===0?0:b.fl),ay=b.Y+(card?b.fl:0),ax=b.X,[cz,sz,cy,sn,cx,sx]=[Math.cos(az),Math.sin(az),Math.cos(ay),Math.sin(ay),Math.cos(ax),Math.sin(ax)];
  // 先轉盤面、再左右、再前後
  const col=(px,py,pz)=>{const x1=px*cz-py*sz,y1=px*sz+py*cz,x2=x1*cy+pz*sn,z2=-x1*sn+pz*cy;return[x2,y1*cx-z2*sx,y1*sx+z2*cx]},c0=col(1,0,0),c1=col(0,1,0),nn=col(0,0,1),front=nn[2]>0;
  gl.uniformMatrix3fv(o.R,false,[...c0,...c1,...nn]);gl.uniform2f(o.C,x,y);gl.uniform2f(o.Z,hx,hy);const e=card&&!front?3:b.e;gl.uniform2f(o.E,e%4,e>>2);gl.uniform1f(o.f,front?1:-1);gl.uniform3f(o.N,nn[0],nn[1],nn[2]);gl.uniform3f(o.T,...TINT[b.k]);
  gl.uniform1f(o.a,b.a);gl.uniform1f(o.b,(.58+.19*b.z)*cl((card?55:106)/b.s,1,1.78)*(b.k===3?1.18:1));gl.uniform1f(o.k,card?1:0);gl.uniform1f(o.l,Math.abs(b.z-.58)*2.2-.55);gl.drawArrays(gl.TRIANGLES,0,6)}
 gl.disable(gl.BLEND)}
const HV=`#version 300 es
layout(location=0) in vec2 p;out vec2 v;void main(){v=p*.5+.5;gl_Position=vec4(p,0.,1.);}`,HF=`#version 300 es
precision highp float;precision highp sampler2D;in vec2 v;out vec4 o;uniform sampler2D A,B;uniform vec2 X;`;
const SIM={
 // 流動：沿著水流往回取樣
 adv:`uniform vec2 S,M;uniform float t,k,j;void main(){o=texture(A,v-texture(B,v).xy*t/S-M);if(j>0.){o.xy*=k;o.zw=clamp((o.zw+o.xy*t)*j,-460.,460.);}else o*=k;}`,
 // 一段筆劃
 spl:`uniform vec2 S,a,b;uniform vec4 C,K;uniform float r;void main(){vec2 q=v*S,d=b-a;float h=clamp(dot(q-a,d)/max(dot(d,d),1.),0.,1.);float l=length(q-a-d*h)/r;o=mix(texture(A,v),C,K*exp(-l*l));}`,
 // 讓邊緣捲起來
 vor:`uniform float t;float c(vec2 q){return texture(A,q+vec2(X.x,0.)).y-texture(A,q-vec2(X.x,0.)).y-texture(A,q+vec2(0.,X.y)).x+texture(A,q-vec2(0.,X.y)).x;}
void main(){float C=c(v);vec2 f=vec2(abs(c(v+vec2(0.,X.y)))-abs(c(v-vec2(0.,X.y))),abs(c(v-vec2(X.x,0.)))-abs(c(v+vec2(X.x,0.))));f=f/(length(f)+1.)*C*t*2.2;vec4 q=texture(A,v);o=vec4(clamp(q.xy+f,-2600.,2600.),q.zw);}`,
 div:`void main(){o=vec4(.5*(texture(A,v+vec2(X.x,0.)).x-texture(A,v-vec2(X.x,0.)).x+texture(A,v+vec2(0.,X.y)).y-texture(A,v-vec2(0.,X.y)).y),0.,0.,1.);}`,
 jac:`void main(){o=vec4((texture(A,v+vec2(X.x,0.)).x+texture(A,v-vec2(X.x,0.)).x+texture(A,v+vec2(0.,X.y)).x+texture(A,v-vec2(0.,X.y)).x-texture(B,v).x)*.25,0.,0.,1.);}`,
 gra:`void main(){vec4 q=texture(A,v);o=vec4(q.xy-.5*vec2(texture(B,v+vec2(X.x,0.)).x-texture(B,v-vec2(X.x,0.)).x,texture(B,v+vec2(0.,X.y)).x-texture(B,v-vec2(0.,X.y)).x),q.zw);}`};
// 星座：星點與連線
const NV=`#version 300 es
layout(location=0) in vec2 p;layout(location=1) in vec4 c;uniform vec2 S;out vec4 k;out vec2 z;void main(){k=c;z=p;gl_Position=vec4(p.x/S.x*2.-1.,1.-p.y/S.y*2.,0.,1.);}`,NF=`#version 300 es
precision highp float;in vec4 k;in vec2 z;out vec4 o;uniform vec4 R;uniform sampler2D A;uniform vec3 T[4];void main(){vec2 t=max(R.xy-z,z-R.zw);vec3 g=vec3(1.,.80,.48)*mix(.15,1.,smoothstep(-5.,18.,max(t.x,t.y)));if(k.w>1.5){float i=floor(k.w-1.5),r=floor(i/12.);vec2 u=(vec2(mod(i,12.),r)+.5+k.xy*.5)/vec2(12.,4.);float n=texture(A,u,-.6).r,b=texture(A,u,2.6).r;vec3 t=T[int(r)];o=vec4((mix(t,vec3(1.,.95,.84),.55)*n*1.05+t*b*.55)*k.z*length(g)*.74,1.);}
 else if(k.w<.5){float e=abs(k.y)*3.5;o=vec4(g*(smoothstep(1.15,.25,e)*.85+exp(-e*1.3)*.22)*k.z,1.);}
 else{float r=length(k.xy);vec2 a=abs(k.xy);float f=exp(-a.x*22.)*exp(-a.y*3.4)+exp(-a.y*22.)*exp(-a.x*3.4);o=vec4((mix(g,vec3(length(g)*.72),.55)*(exp(-r*r*70.)*1.2+f*.65)+g*exp(-r*4.2)*.20)*smoothstep(1.,.7,r)*k.z,1.);}}`;
let U=null,sim=null,N=null,zero=null;
// 先讓瀏覽器平行編譯各組著色器，等待時仍能繪製前景或處理觸控。
const nextFrame = () => new Promise(resolve => requestAnimationFrame(resolve));
async function program(vertex, fragment, parallel) {
  const p = gl.createProgram();
  for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    gl.attachShader(p, shader);
    gl.deleteShader(shader);
  }
  gl.linkProgram(p);
  await nextFrame();
  while (parallel && !gl.isContextLost() && !gl.getProgramParameter(p, parallel.COMPLETION_STATUS_KHR)) {
    await nextFrame();
  }
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
    gl.deleteProgram(p);
    return null;
  }
  const uniforms = {p};
  const count = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS);
  for (let i = 0; i < count; i++) {
    const name = gl.getActiveUniform(p, i).name;
    uniforms[name.replace('[0]', '')] = gl.getUniformLocation(p, name);
  }
  return uniforms;
}
const tex=(w,h,half)=>{const t=gl.createTexture();gl.bindTexture(gl.TEXTURE_2D,t);gl.texImage2D(gl.TEXTURE_2D,0,half?gl.RGBA16F:gl.RGBA8,w,h,0,gl.RGBA,half?gl.HALF_FLOAT:gl.UNSIGNED_BYTE,null);for(const[k,v]of[[gl.TEXTURE_MIN_FILTER,gl.LINEAR],[gl.TEXTURE_MAG_FILTER,gl.LINEAR],[gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE],[gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE]])gl.texParameteri(gl.TEXTURE_2D,k,v);return t};
const fbo=(w,h)=>{const t=tex(w,h,true),f=gl.createFramebuffer();gl.bindFramebuffer(gl.FRAMEBUFFER,f);gl.framebufferTexture2D(gl.FRAMEBUFFER,gl.COLOR_ATTACHMENT0,gl.TEXTURE_2D,t,0);const ok=gl.checkFramebufferStatus(gl.FRAMEBUFFER)===gl.FRAMEBUFFER_COMPLETE;if(ok){gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT)}return{t,f,w,h,ok}};
let quad,quad2,nv,nb;
if (gl) {
 const parallel = gl.getExtension("KHR_parallel_shader_compile");
 [U, OP, N] = await Promise.all([
   program(VS.replace("in vec2 p","layout(location=0) in vec2 p"), FS, parallel),
   program(OV, OF, parallel), program(NV, NF, parallel),
 ]);
 if (!OP || !N) U = null;
 if (U) {
 quad=gl.createVertexArray();gl.bindVertexArray(quad);gl.bindBuffer(gl.ARRAY_BUFFER,gl.createBuffer());gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),gl.STATIC_DRAW);gl.enableVertexAttribArray(0);gl.vertexAttribPointer(0,2,gl.FLOAT,false,0,0);
 quad2=gl.createVertexArray();gl.bindVertexArray(quad2);gl.bindBuffer(gl.ARRAY_BUFFER,gl.createBuffer());gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,-1,1,1,-1,1,1]),gl.STATIC_DRAW);gl.enableVertexAttribArray(0);gl.vertexAttribPointer(0,2,gl.FLOAT,false,0,0);
 await nextFrame();
 tG=gl.createTexture();tP=gl.createTexture();const paint=()=>{gl.activeTexture(gl.TEXTURE0);cvTex(tG,glyphs());cvTex(tP,plates())};paint();if(document.fonts&&document.fonts.load)document.fonts.load('600 40px "Noto Serif TC"',BR+MB+'命XVI').then(f=>{if(f.length)paint()}).catch(()=>{});
 zero=tex(1,1,false);nv=gl.createVertexArray();gl.bindVertexArray(nv);nb=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,nb);gl.enableVertexAttribArray(0);gl.vertexAttribPointer(0,2,gl.FLOAT,false,24,0);gl.enableVertexAttribArray(1);gl.vertexAttribPointer(1,4,gl.FLOAT,false,24,8);
 document.body.prepend(cv);
 }
}
cv.addEventListener('webglcontextlost',()=>{
 cv.remove();
 document.documentElement.classList.add('nosky');
});
if(!U){cv.remove();document.documentElement.classList.add('nosky')}
let W=0,H=0,q=1,D=1,orb=null,T=0,last=0,sy=scrollY,n=0,fps=60,en=0,sv=0,sW=0,sH=0,nodes=[],links=[],still=0;
const P={x:innerWidth*.7,y:innerHeight*.35,tx:0,ty:0,on:0,px:0,py:0,kd:-1,vx:0,vy:0},waves=[],Wv=new Float32Array(12);
const vis=document.querySelector('aside [data-pantheon-motion-visual]'),txt=$$('.content-hero-copy h2,.content-hero-copy p:not(.eyebrow)').filter(e=>!e.closest('aside'));let tr=null,TX=[-9,-9,-8,-8];
function grid(){if(!sim||(sW===W&&Math.abs(sH-H)<130&&sim.v))return;sW=W;sH=H;for(const k of['v','v2','d','d2','pr','pr2','dv'])if(sim[k]){gl.deleteTexture(sim[k].t);gl.deleteFramebuffer(sim[k].f)}
 const m=Math.min(W,H),a=112/m,b=Math.min(300/m,.8),g=s=>[Math.max(16,W*s|0),Math.max(16,H*s|0)];const[vw,vh]=g(a),[dw,dh]=g(b);
 Object.assign(sim,{v:fbo(vw,vh),v2:fbo(vw,vh),pr:fbo(vw,vh),pr2:fbo(vw,vh),dv:fbo(vw,vh),d:fbo(dw,dh),d2:fbo(dw,dh)});if(!sim.v.ok||!sim.d.ok)sim=null;gl.bindFramebuffer(gl.FRAMEBUFFER,null)}
// 星座的星點：位置固定、會被手指撥開再彈回
function sky(){let s=7;const rnd=()=>(s=(s*16807)%2147483647)/2147483647,c=Math.min(190,Math.max(54,W*H/4700|0)),HH=H+120;nodes=[];links=[];
 for(let i=0;i<c;i++){let b=null,bd=-1;for(let j=0;j<7;j++){const x=rnd()*W,y=rnd()*HH;let m=1e9;for(const o of nodes){const dx=o.x-x,dy=Math.min(Math.abs(o.y-y),HH-Math.abs(o.y-y));m=Math.min(m,dx*dx+dy*dy)}if(m>bd){bd=m;b=[x,y]}}nodes.push({x:b[0],y:b[1],ox:0,oy:0,vx:0,vy:0,a:0,z:.6+rnd()*.8,sx:0,sy:0,g:i%5<2?(i%4)*12+(rnd()*12|0):-1})}
 const seen=new Set();nodes.forEach((a,i)=>{nodes.map((b,j)=>[j,Math.hypot(a.x-b.x,Math.min(Math.abs(a.y-b.y),HH-Math.abs(a.y-b.y)))]).filter(e=>e[0]!==i&&e[1]<150).sort((x,y)=>x[1]-y[1]).slice(0,i%3?2:3).forEach(([j])=>{const k=i<j?i+'_'+j:j+'_'+i;if(!seen.has(k)){seen.add(k);links.push([i,j])}})})}
function size(){const w0=W;W=cv.clientWidth||innerWidth;H=cv.clientHeight||innerHeight;D=Math.min(devicePixelRatio||1,1.5)*q;cv.width=W*D|0;cv.height=H*D|0;if(vis){const r=vis.getBoundingClientRect();orb={x:r.left+r.width/2,y:r.top+scrollY+r.height/2,r:Math.min(r.width,r.height)*.44}}if(txt.length){const b=txt.map(e=>e.getBoundingClientRect());tr=[Math.min(...b.map(r=>r.left)),Math.min(...b.map(r=>r.top))+scrollY,Math.max(...b.map(r=>r.right)),Math.max(...b.map(r=>r.bottom))+scrollY]}if(U){if(w0!==W||!nodes.length)sky();place();grid()}}
size();
const hero = document.querySelector('.content-hero,.archive-hero,.article-page-header');
if (hero) new ResizeObserver(size).observe(hero);
addEventListener('resize',size);
if(!U && !pageScene){
 // 不支援 WebGL 時保留原刻紋，以靜態畫布顯示
 const layer=document.createElement('canvas');
 layer.id='pantheon-sky';layer.style.position='absolute';layer.setAttribute('aria-hidden','true');
 document.body.prepend(layer);
 const ctx=layer.getContext('2d');
 function stillLife(){
  if(!ctx)return;
  place();
  const atlas=plates();
  const paint=atlas.getContext('2d');
  // 亮度轉透明度，保留每個圖案的主題色
  const pixels=paint.getImageData(0,0,atlas.width,atlas.height);
  const data=pixels.data;
  const colors=[[255,145,101],[255,206,124],[123,226,216],[203,171,255]];
  for(let i=0;i<data.length;i+=4){
   const tint=colors[i<atlas.width*512*4?Math.floor(i/4%atlas.width/512):3];
   data[i+3]=data[i];
   data[i]=tint[0];data[i+1]=tint[1];data[i+2]=tint[2];
  }
  paint.putImageData(pixels,0,0);
  const scale=Math.min(devicePixelRatio,2);
  layer.width=W*scale;layer.height=H*scale;
  ctx.scale(scale,scale);
  ctx.globalCompositeOperation='screen';
  for(const b of OB){
   if(b.y-b.s>H)continue;
   const card=b.k===2,w=card?290:512,h=card?504:512;
   ctx.save();ctx.translate(b.x,b.y);ctx.rotate(b.rz);
   ctx.globalAlpha=.94;ctx.imageSmoothingQuality='high';
   if(!card){ctx.beginPath();ctx.arc(0,0,b.s*.97,0,TAU);ctx.clip()}
   ctx.drawImage(atlas,(b.e%4+.5)*512-w/2,((b.e>>2)+.5)*512-h/2,w,h,-b.s,-b.s*h/w,b.s*2,b.s*2*h/w);
   ctx.restore();
  }
 }
 stillLife();
 document.fonts.ready.then(stillLife);
 addEventListener('resize',stillLife);
}addEventListener('load',size);
// 手指、滑鼠、捲動

const track=(x,y,start)=>{
 if(start||P.on<=0){P.px=x;P.py=y;P.vx=P.vy=0}
 if(start){P.x=x;P.y=y;P.kd=-1;theme=null}
 P.tx=x;P.ty=y;P.on=2.2;still=0;
};
function illuminate(el){
 const link=el?.closest?.('[data-product-theme],.topbar-actions a');
 if(link!==theme){
  theme=link;turn(link);
  if(link)ink(P.tx-6,P.ty,P.tx+6,P.ty,0,0,.44,56);
 }
}
function move(e,start){
 // 球體和軌道各自擷取手勢，背景不接手它們的拖曳。
 if (gl.isContextLost() || !grip && e.target.closest?.('.pantheon-orb,.pantheon-orb-controls,.language-menu')) return;
 const x=e.clientX,y=e.clientY;
 track(x,y,start);
 const el=start?e.target:document.elementFromPoint(x,y);
 illuminate(el);
 if(start){
  // 前景連結優先，保留瀏覽器的垂直捲動、縮放與點擊
  const item=el.closest('a,button,summary,input,select,textarea,label')?null:OB.slice().reverse().find(b=>{
   const X=(x-b.cx)/b.s,Y=(y-b.cy)/b.s;
   return b.k===2?Math.abs(X)<1.08&&Math.abs(Y)<1.77:X*X+Y*Y<1.1;
  });
  grip={id:e.pointerId,item,x,y,last:x,t:e.timeStamp,angle:item?.fl||0,v:0};
  if(item){item.w=0;hue=P.kd=item.k}
  if(e.pointerType==='mouse'&&item)e.target.setPointerCapture(e.pointerId);
  wave(x,y,1);
  return;
 }
 const b=grip?.item;
 if(!b)return;
 const dx=x-grip.x,dy=y-grip.y;
 if(!grip.horizontal){
  if(Math.abs(dx)<5||Math.abs(dx)<Math.abs(dy))return;
  grip.horizontal=true;
 }
 const speed=(x-grip.last)/Math.max(6,e.timeStamp-grip.t);
 grip.v=.44*grip.v+.56*speed;grip.last=x;grip.t=e.timeStamp;
 const delta=b.k===2?Math.PI*cl(dx/(b.s*2.55),-1,1):dx/b.s;
 b.fl=grip.angle+delta;
}
function release(e){
 if(!grip||(e.pointerId!==undefined&&e.pointerId!==grip.id))return;
 const b=grip.item;
 if(b){
  const swipe=grip.last-grip.x;
  const v=e.timeStamp-grip.t<85?grip.v:0;
  if(b.k===2){
   const tap=Math.hypot(e.clientX-grip.x,e.clientY-grip.y)<6;
   const flip=e.type==='pointerup'&&(tap||grip.horizontal&&(Math.abs(swipe)>b.s||Math.abs(swipe)>10&&Math.sign(v)===Math.sign(swipe)&&Math.abs(v)>.38));
   if(flip)b.goal=Math.PI*(Math.round(grip.angle/Math.PI)+(tap?1:Math.sign(swipe)));
   b.w=cl(v*6,-6,6);
  }else b.w=cl(v*5,-7,7);
 }
 grip=null;
}
if(!calm&&U){
 addEventListener('pointerdown',e=>{if(e.isPrimary&&e.button===0)move(e,true)},{passive:true});
 addEventListener('pointermove',e=>{if(e.isPrimary&&(e.pointerType!=='touch'||grip))move(e,false)},{passive:true});
 for(const type of ['pointerup','pointercancel','blur'])addEventListener(type,release,{passive:true});
 addEventListener('focusin',e=>{
  if(!e.target.matches('a:focus-visible'))return;
  const r=e.target.getBoundingClientRect();
  track(r.left+r.width*.5,r.top+r.height*.5,true);illuminate(e.target);
 });
}

function wave(x,y,s){if(calm)s*=.5;waves.push({x,y,t:0,s});if(waves.length>3)waves.shift();still=0;ink(x-6,y,x+6,y,0,0,s*.62,52);en=Math.max(en,1)}
const INK=[[1.,.30,.14],[1.,.58,.18],[.40,.22,1.],[.03,.64,.58]],Q=[];let hue=pageScene ? familyKind : 1;const KD=familyKinds;const turn=el=>{
 const a=el?.closest?.('[data-product-theme],.topbar-actions a');
 const key=a?.dataset.productTheme||a?.pathname?.split('/').filter(Boolean).pop();
 P.kd=Object.hasOwn(KD,key)?KD[key]:-1;
 hue=P.kd>=0?P.kd:(hue+1)%4;
};
function ink(ax,ay,bx,by,vx,vy,s,r){const a=INK[hue];Q.push({a:[ax,H-ay],b:[bx,H-by],v:[cl(vx,-2400,2400),cl(-vy,-2400,2400)],c:a,k:cl(s,0,1),f:vx||vy?.55:0,r});en=Math.min(1.5,en+.25+s*.3)}
const go=(p,o)=>{gl.useProgram(p.p);gl.bindFramebuffer(gl.FRAMEBUFFER,o.f);gl.viewport(0,0,o.w,o.h)},bt=(p,k,i,t)=>{gl.activeTexture(gl.TEXTURE0+i);gl.bindTexture(gl.TEXTURE_2D,t);gl.uniform1i(p[k],i)},dr=()=>gl.drawArrays(gl.TRIANGLES,0,3),sw=(a,b)=>{const t=sim[a];sim[a]=sim[b];sim[b]=t};
function flow(dt,ds){gl.disable(gl.BLEND);gl.bindVertexArray(quad);const X=[1/sim.v.w,1/sim.v.h];let p=sim.adv;
 const adv=(a,b,k,j)=>{p=sim.adv;go(p,sim[b]);bt(p,'A',0,sim[a].t);bt(p,'B',1,sim.v.t);gl.uniform2f(p.S,W,H);gl.uniform2f(p.M,0,ds*.34/H);gl.uniform1f(p.t,dt);gl.uniform1f(p.k,k);gl.uniform1f(p.j,j);dr()};
 adv('d','d2',Math.exp(-dt*.42),0);adv('v','v2',Math.exp(-dt*1.5),Math.exp(-dt*.62));sw('d','d2');sw('v','v2');
 for(const s of Q.splice(0,6)){p=sim.spl;for(const[a,b,c,r,k]of[['v','v2',[...s.v,0,0],s.r*1.2,[s.f,s.f,0,0]],['d','d2',[...s.c,0],s.r,[s.k,s.k,s.k,0]]]){go(p,sim[b]);bt(p,'A',0,sim[a].t);gl.uniform2f(p.S,W,H);gl.uniform2f(p.a,...s.a);gl.uniform2f(p.b,...s.b);gl.uniform4f(p.C,...c);gl.uniform4f(p.K,...k);gl.uniform1f(p.r,r);dr();sw(a,b)}}
 p=sim.vor;go(p,sim.v2);bt(p,'A',0,sim.v.t);gl.uniform2f(p.X,...X);gl.uniform1f(p.t,dt);dr();sw('v','v2');
 p=sim.div;go(p,sim.dv);bt(p,'A',0,sim.v.t);gl.uniform2f(p.X,...X);dr();
 p=sim.jac;gl.useProgram(p.p);gl.uniform2f(p.X,...X);for(let i=0;i<12;i++){go(p,sim.pr2);bt(p,'A',0,sim.pr.t);bt(p,'B',1,sim.dv.t);dr();sw('pr','pr2')}
 p=sim.gra;go(p,sim.v2);bt(p,'A',0,sim.v.t);bt(p,'B',1,sim.pr.t);gl.uniform2f(p.X,...X);dr();sw('v','v2');gl.bindFramebuffer(gl.FRAMEBUFFER,null)}
const buf=new Float32Array(6*6*1100);
function stars2(dt){let o=0;const HH=H+120,put=(x,y,a,b,c,k)=>{buf[o++]=x;buf[o++]=y;buf[o++]=a;buf[o++]=b;buf[o++]=c;buf[o++]=k};
 const line=(x,y,X,Y,a)=>{const l=Math.hypot(X-x,Y-y)||1,nx=-(Y-y)/l*3.5,ny=(X-x)/l*3.5;put(x+nx,y+ny,0,1,a,0);put(x-nx,y-ny,0,-1,a,0);put(X+nx,Y+ny,1,1,a,0);put(X+nx,Y+ny,1,1,a,0);put(x-nx,y-ny,0,-1,a,0);put(X-nx,Y-ny,1,-1,a,0)};
 const dot=(x,y,r,a)=>{put(x-r,y-r,-1,-1,a,1);put(x+r,y-r,1,-1,a,1);put(x-r,y+r,-1,1,a,1);put(x-r,y+r,-1,1,a,1);put(x+r,y-r,1,-1,a,1);put(x+r,y+r,1,1,a,1)};
 const live=P.on>0,sp=Math.min(Math.hypot(P.vx,P.vy)/500,1),near=[];
 for(const s of nodes){let y=(s.y-sy*.34)%HH;if(y<0)y+=HH;s.hy=y-60;s.sx=s.x+s.ox;s.sy=s.hy+s.oy;const dx=s.sx-P.x,dy=s.sy-P.y,d=Math.hypot(dx,dy),f=Math.exp(-d*d/(112*112));
  let g=f*(live?.72+.28*sp:.42);for(const w of waves){const b=(Math.hypot(s.sx-w.x,s.sy-w.y)-w.R)/44;g=Math.max(g,Math.exp(-b*b)*w.k*1.25)}
  s.a=Math.max(s.a*Math.exp(-dt*(live?.62:.8)),Math.min(g,1));
  if(!calm){s.vx+=(P.vx*f*2.4-s.ox*26-s.vx*4.6)*dt;s.vy+=(P.vy*f*2.4-s.oy*26-s.vy*4.6)*dt;s.ox+=s.vx*dt;s.oy+=s.vy*dt}
  if(live&&d<165)near.push([d,s]);if(o<buf.length-80&&s.sy>-30&&s.sy<H+30){if(s.a<.08||live&&d<154)s.kd=P.kd;const gg=s.g>=0&&s.a>.08&&!OB.some(b=>Math.hypot(s.sx-b.cx,(s.sy-b.cy)*(b.k===2?.56:1))<b.s*1.16)?cl(s.a*1.32-.12,0,1):0;dot(s.sx,s.sy,(11+s.a*17)*s.z,(.30+s.a*.95)*(.8+.2*Math.sin(T*1.7+s.x))*(1-gg*.8));if(gg>.02){const c=s.kd>=0?s.kd*12+s.g%12:s.g,r=(13+3*gg);buf.set([s.sx-r,s.sy-r,-1,-1,gg,2+c,s.sx+r,s.sy-r,1,-1,gg,2+c,s.sx-r,s.sy+r,-1,1,gg,2+c,s.sx-r,s.sy+r,-1,1,gg,2+c,s.sx+r,s.sy-r,1,-1,gg,2+c,s.sx+r,s.sy+r,1,1,gg,2+c],o);o+=36}}}
 for(const[i,j]of links){const a=nodes[i],b=nodes[j];if(Math.abs(a.hy-b.hy)>200)continue;const g=Math.min(a.a,b.a);if(g>.03&&o<buf.length-80)line(a.sx,a.sy,b.sx,b.sy,Math.pow(g,.8)*.46)}
 if(live){const k=cl(P.on/1.1,0,1);near.sort((a,b)=>a[0]-b[0]).slice(0,5).forEach(([d,s])=>line(P.x,P.y,s.sx,s.sy,(1-d/165)*.51*k));dot(P.x,P.y,31,.62*k)}
 if(!o)return;gl.enable(gl.BLEND);gl.blendFunc(gl.ONE,gl.ONE);gl.useProgram(N.p);gl.uniform2f(N.S,W,H);gl.uniform4f(N.R,...TX);bt(N,'A',0,tG);gl.uniform3fv(N.T,TINT.flat());gl.bindVertexArray(nv);gl.bindBuffer(gl.ARRAY_BUFFER,nb);gl.bufferData(gl.ARRAY_BUFFER,buf.subarray(0,o),gl.DYNAMIC_DRAW);gl.drawArrays(gl.TRIANGLES,0,o/6);gl.disable(gl.BLEND)}
// 沒人碰的時候，自己輕輕劃一筆
let hand=null,next=1.25;const auto=dt=>{if(calm||P.on>0||still>50)return;if(!hand&&T>next){if(next>2)turn();const first=next<2,l=Math.random()<.5;hand={t:0,d:first?2.1:2.6,s:first?.52:.38,y:first?(W<760?.28:.27):.22+Math.random()*.5,w:first?.055:.08+Math.random()*.10,r:first?1:l?1:-1,ph:first?0:Math.random()*6}}
 if(hand){const f=t=>{const u=t/hand.d,x=hand.r>0?u:1-u;return[W*(-.05+1.1*x),H*(hand.y+hand.w*Math.sin(u*6.6+hand.ph))]},a=f(hand.t);hand.t+=dt;const b=f(hand.t);P.x=b[0];P.y=b[1];P.vx=(b[0]-a[0])/dt*.6;P.vy=(b[1]-a[1])/dt*.6;ink(...a,...b,P.vx*1.25,P.vy*1.25,.07+hand.s*.11,W<700?44:62);if(hand.t>hand.d){hand=null;next=T+5.5}}};
let ac=0,an=0,base=0,lock=false;
let motionPaused = false;
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
if (pageScene) reducedMotion.addEventListener('change', () => {
 if (!reducedMotion.matches && motionPaused && U) {
  motionPaused = false;
  requestAnimationFrame(frame);
 }
});
function frame(t){
 if (pageScene && reducedMotion.matches) { motionPaused = true; return; }
 if(gl.isContextLost())return; if(!calm)requestAnimationFrame(frame);if(document.hidden){last=t;return}const raw=(t-last)/1000||.016;last=t;const dt=cl(raw,.004,.04);T+=dt;still+=dt;n++;fps=fps*.95+.05/raw;
 const ds=scrollY-sy;sy=scrollY;sv=dm(sv,cl(ds/dt,-5200,5200),Math.abs(ds)>.5?16:5,dt);if(Math.abs(ds)>.5)still=0;
 if(grip)P.on=2.2;else P.on-=dt;P.vx*=Math.exp(-dt*9);P.vy*=Math.exp(-dt*9);
 if(P.on>0){hand=null;next=Math.max(next,T+3.2);const mx=P.tx-P.px,my=P.ty-P.py,m=Math.hypot(mx,my);if(m>.4){P.vx=mx/dt;P.vy=my/dt;const sp=Math.hypot(P.vx,P.vy);ink(P.px,P.py,P.tx,P.ty,P.vx*.85,P.vy*.85,cl(.12+sp/5000,.12,.42),W<700?46:60);P.px=P.tx;P.py=P.ty}
  P.x=grip?P.tx:dm(P.x,P.tx,32,dt);P.y=grip?P.ty:dm(P.y,P.ty,32,dt)}
 else{if(!pageScene)auto(dt);if(!hand&&!calm){P.x=dm(P.x,W*(.5+.42*Math.sin(calm?1:T*.31)),1.2,dt);P.y=dm(P.y,H*(.42+.26*Math.sin(calm?1:T*.23+1)),1.2,dt)}}
 // 捲動的慣性也會帶起水流
 if(!calm&&Math.abs(sv)>240&&Math.abs(ds)>.5){const k=cl(Math.abs(sv)/2600,0,1);for(const f of[.16,.84]){const x=W*(f+.10*Math.sin(T*2.3+f*9)),y=H*(.5+.34*Math.sin(T*1.7+f*5));ink(x,y,x,y-ds*.5,60*Math.sin(T*4+f*7),-sv*.42,.06+k*.16,W<700?48:66)}}

 for(let i=waves.length;i--;){const w=waves[i];w.t+=dt;w.R=Math.max(W,H)*.78*(1-Math.exp(-w.t*1.35));w.k=w.s*Math.exp(-w.t*1.7);if(w.t>2.4)waves.splice(i,1)}Wv.fill(0);waves.forEach((w,i)=>Wv.set([w.x,w.y,w.R,w.k],i*4));
 for(const l of lit)if(l.on){const r=l.el.getBoundingClientRect(),v=`translate3d(${(P.x-r.left).toFixed(1)}px,${(P.y-r.top).toFixed(1)}px,0)`;l.b[0].style.transform=v;l.b[1].style.transform=v}
 en*=Math.exp(-dt*.42);const act=en>.03;
 if(U&&(Math.abs(ds)>.1||P.on>0||act||waves.length||n%2||T<3)){
  if(sim&&act)flow(dt,ds);else Q.length=0;
  gl.bindVertexArray(quad);gl.useProgram(U.p);gl.viewport(0,0,cv.width,cv.height);bt(U,'uDy',0,sim&&act?sim.d.t:zero);bt(U,'uVe',1,sim&&act?sim.v.t:zero);bt(U,'uGl',2,tG);
  if(tr)TX=[tr[0],tr[1]-sy,tr[2],tr[3]-sy];gl.uniform1f(U.uTouch,calm?0:cl(P.on/1.75,0,1));gl.uniform4f(U.uX,...TX);const e=calm?1:1-Math.pow(2,-10*cl(T/1.8,0,1));gl.uniform2f(U.uS,W,H);gl.uniform1f(U.uD,D);gl.uniform1f(U.uT,calm?20:T);gl.uniform1f(U.uY,sy);gl.uniform2f(U.uP,P.x,P.y);gl.uniform1f(U.uE,e);gl.uniform1f(U.uV,W/H<.8?1:0);gl.uniform1f(U.uB,calm?0:cl(sv/2600,-1,1));gl.uniform4fv(U.uW,Wv);
  if(orb){gl.uniform2f(U.uC,orb.x,orb.y-sy);gl.uniform1f(U.uR,orb.r);gl.uniform1f(U.uK,cl(1.75-Math.abs(orb.y-sy-H*.5)/H*.9,0,1))}dr();things(dt);stars2(dt)}
 // 跑不順就降一點細緻度；降了沒有比較快（例如手機省電模式固定半速）就還原
 if(T>3&&!lock){ac+=raw;if(++an>=80){const m=ac/an;if(base){if(m>base*.93){q=Math.min(1,q/.82);lock=true;size()}base=0}else if(m>.0215&&q>.55){base=m;q*=.82;size()}ac=an=0}}}
// 減少動態時只繪製靜態背景，捲動或字型載入後才重畫
if(U && calm){
 let pending=false;
 function refresh(){
  if(pending)return;
  pending=true;
  requestAnimationFrame(t=>{pending=false;n=0;T=0;last=t;frame(t)});
 }
 addEventListener('resize',refresh);
 addEventListener('scroll',refresh,{passive:true});
 document.fonts.ready.then(refresh);
 addEventListener('load',refresh);
 refresh();
} else if (U) {
 requestAnimationFrame(t => { last = t; requestAnimationFrame(frame); });
 // 水流模擬單獨初始化。尚未就緒時，星圖、拖曳與翻牌都可先操作。
 if (gl.getExtension("EXT_color_buffer_float") || gl.getExtension("EXT_color_buffer_half_float")) {
   const parallel = gl.getExtension("KHR_parallel_shader_compile");
   const passes = await Promise.all(Object.entries(SIM).map(async ([key, source]) =>
     [key, await program(HV, HF + source, parallel)]
   ));
   if (!gl.isContextLost() && passes.every(([, pass]) => pass)) {
     sim = Object.fromEntries(passes);
     grid();
   }
 }
}


}
