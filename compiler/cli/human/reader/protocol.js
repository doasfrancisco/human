(function(g){
var SUFFIX=".human";
var OPEN_RE=/^:::[ \t]+(\S+)[ \t]*$/;
var CLOSE_RE=/^:::[ \t]*$/;
var LINK_SRC="\\[([^\\[\\]\\n]+)\\][ \\t]*\\((abs:[^()<>\\n]+?)[ \\t]*\\)";
var GIT_START_RE=/^(git@|ssh:\/\/|git:\/\/)/;
var GIT_END_RE=/\.git(@[^\/@#]+)?$/;
var GIT_BRANCH_RE=/\.git@([^\/@#]+)$/;
var SCHEME_CHARS=/^[A-Za-z0-9+\-.]+$/;
var LINE_SPLIT=/\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]/;

function linkRe(){return new RegExp(LINK_SRC,"g");}

function rawLines(text){
  if(!text) return [];
  var parts=text.split("\n"), out=[];
  for(var i=0;i<parts.length-1;i++) out.push(parts[i]+"\n");
  if(parts[parts.length-1]) out.push(parts[parts.length-1]);
  return out;
}

function bare(raw){return raw.replace(/\n+$/,"").replace(/\r+$/,"");}

function newlineOf(text){return text.indexOf("\r\n")>=0?"\r\n":"\n";}

function parseHuman(text){
  text=text||"";
  var raws=rawLines(text), found=[], parts=[], seen={}, buf=[], cur=null;
  var fail=function(n,m){return {parts:[],blocks:[],error:"line "+n+": "+m};};
  for(var i=0;i<raws.length;i++){
    var raw=raws[i], line=bare(raw), m;
    if(cur===null){
      m=OPEN_RE.exec(line);
      if(m){
        var aid=m[1];
        if(Object.prototype.hasOwnProperty.call(seen,aid)) return fail(i+1,"duplicate abstraction id "+aid);
        if(buf.length){parts.push({kind:"text",text:buf.join("")});buf=[];}
        cur={id:aid,open:i,raw:[raw],body:[]};
        continue;
      }
      if(CLOSE_RE.test(line)) return fail(i+1,"::: with no open abstraction");
      buf.push(raw);
      continue;
    }
    if(OPEN_RE.test(line)) return fail(i+1,"abstraction opened inside abstraction "+cur.id);
    cur.raw.push(raw);
    if(CLOSE_RE.test(line)){
      var body=cur.body.join("\n");
      var block={id:cur.id,open:cur.open,close:i,body:body};
      seen[cur.id]=1;
      found.push(block);
      parts.push({kind:"block",id:cur.id,open:cur.open,close:i,body:body,base:body,text:cur.raw.join("")});
      cur=null;
      continue;
    }
    cur.body.push(line);
  }
  if(cur!==null) return fail(cur.open+1,"abstraction "+cur.id+" has no closing :::");
  if(buf.length) parts.push({kind:"text",text:buf.join("")});
  return {parts:parts,blocks:found,error:null};
}

function blockText(p,body){
  var raws=rawLines(p.text);
  var nl=/\r\n$/.test(raws[0])?"\r\n":"\n";
  body=body.replace(/\r\n/g,"\n");
  var inner=body?body.split("\n").map(function(l){return l+nl;}).join(""):"";
  return raws[0]+inner+raws[raws.length-1];
}

function freshBlock(out,p,nl){
  var body=(p.body||"").replace(/\r\n/g,"\n").replace(/\n+$/,"").split("\n").join(nl);
  var block="::: "+p.id+nl+body+nl+":::"+nl;
  if(!out) return block;
  if(out.charAt(out.length-1)!=="\n") out+=nl;
  if(out.slice(-1-nl.length)!=="\n"+nl&&out!==nl) out+=nl;
  return out+block;
}

function serializeHuman(parts){
  var out="", nl="\n";
  for(var i=0;i<parts.length;i++) if(parts[i].text&&parts[i].text.indexOf("\r\n")>=0){nl="\r\n";break;}
  for(var j=0;j<parts.length;j++){
    var p=parts[j];
    if(p.kind==="block"&&typeof p.text!=="string"){out=freshBlock(out,p,nl);continue;}
    if(out&&out.charAt(out.length-1)!=="\n") out+=nl;
    if(p.kind==="block") out+=p.body===p.base?p.text:blockText(p,p.body);
    else out+=p.text;
  }
  return out;
}

function splitUrl(url){
  var scheme="", rest=url, i=url.indexOf(":");
  if(i>0&&/^[A-Za-z]/.test(url)&&SCHEME_CHARS.test(url.slice(0,i))){scheme=url.slice(0,i).toLowerCase();rest=url.slice(i+1);}
  var netloc="";
  if(rest.slice(0,2)==="//"){
    var end=rest.length;
    ["/","?","#"].forEach(function(c){var k=rest.indexOf(c,2);if(k>=0&&k<end)end=k;});
    netloc=rest.slice(2,end);
    rest=rest.slice(end);
  }
  var path=rest.split("#")[0].split("?")[0];
  var hostinfo=netloc.slice(netloc.lastIndexOf("@")+1), host, port;
  var br=hostinfo.indexOf("[");
  if(br>=0){
    var inner=hostinfo.slice(br+1), close=inner.indexOf("]");
    host=close>=0?inner.slice(0,close):inner;
    var after=close>=0?inner.slice(close+1):"";
    var c2=after.indexOf(":");
    port=c2>=0?after.slice(c2+1):"";
  }else{
    var c=hostinfo.indexOf(":");
    host=c>=0?hostinfo.slice(0,c):hostinfo;
    port=c>=0?hostinfo.slice(c+1):"";
  }
  var portNum=null;
  if(port){
    if(/^[0-9]+$/.test(port)&&+port<=65535) portNum=+port;
    else portNum=undefined;
  }
  return {scheme:scheme,netloc:netloc,path:path,hostname:host.toLowerCase(),port:portNum};
}

function siteOf(url){
  var s=splitUrl(url), host=s.hostname;
  if(s.port!==null&&s.port!==undefined) host=host+":"+s.port;
  return s.scheme+"://"+host;
}

function gitHost(url){
  if(url.indexOf("git@")===0) return url.slice(4).split(":")[0].toLowerCase();
  var s=splitUrl(url), host=s.hostname;
  return s.port!==null&&s.port!==undefined&&host?host+":"+s.port:host;
}

function unsafeGit(url,branch){
  url=url||"";
  return url.charAt(0)==="-"||!!(branch&&branch.charAt(0)==="-")||gitHost(url).charAt(0)==="-";
}

function unquote(s){
  return s.replace(/(%[0-9a-fA-F]{2})+/g,function(run){
    var bytes=new Uint8Array(run.length/3);
    for(var i=0;i<bytes.length;i++) bytes[i]=parseInt(run.substr(i*3+1,2),16);
    try{return new TextDecoder("utf-8").decode(bytes);}catch(e){return run;}
  });
}

function baseName(path){
  var parts=path.split("/").filter(function(x){return x&&x!==".";});
  return parts.length?parts[parts.length-1]:"";
}

function parseLink(link){
  link=(link||"").trim();
  var target=link.indexOf("abs:")===0?link.slice(4).trim():link;
  var p={link:"abs:"+target,kind:null,target:target,path:null,piece:null,id:null,url:null,branch:null,
    site:null,address:null,file:null,repo:null};
  if(GIT_START_RE.test(target)||GIT_END_RE.test(target)){
    var m=GIT_BRANCH_RE.exec(target), url=target;
    if(m){url=target.slice(0,m.index+4);p.branch=m[1];}
    var segs=url.replace(/\/+$/,"").split(/[\/:]/), repo=segs[segs.length-1];
    if(repo.slice(-4)===".git") repo=repo.slice(0,-4);
    p.kind="git";p.url=url;p.repo=repo;p.site=gitHost(url);p.address=url;p.file=repo;
    p.unsafe=unsafeGit(url,p.branch);
    return p;
  }
  if(/^https?:\/\//i.test(target)){
    var s=splitUrl(target), us=s.path.split("/").filter(function(x){return x;});
    p.kind="url";p.url=target;p.site=siteOf(target);p.address=target;
    p.file=us.length?unquote(us[us.length-1]):(s.hostname||"");
    return p;
  }
  var cut=target.indexOf("#");
  var path=(cut<0?target:target.slice(0,cut)).trim(), frag=(cut<0?"":target.slice(cut+1)).trim();
  var kind;
  if(path.slice(-SUFFIX.length)===SUFFIX){kind=frag?"abstraction":"human";p.id=frag||null;}
  else{kind=frag?"piece":"file";p.piece=frag||null;}
  p.kind=kind;p.path=path;p.address=path;p.file=baseName(path.replace(/\\/g,"/"));
  return p;
}

function normLink(link){return parseLink(link).link;}

function lineOf(text,at){
  var n=0;
  for(var i=0;i<at;i++) if(text.charCodeAt(i)===10) n++;
  return n;
}

function parseLinks(text){
  text=text||"";
  var re=linkRe(), out=[], m;
  while((m=re.exec(text))){
    var target=m[2].slice(4).trim();
    var l={words:m[1],link:"abs:"+target,target:target,start:m.index,end:m.index+m[0].length,line:lineOf(text,m.index)};
    var p=parseLink(l.link);
    Object.keys(p).forEach(function(k){l[k]=p[k];});
    out.push(l);
  }
  return out;
}

function stripLinks(text){return (text||"").replace(linkRe(),function(_,w){return w;});}

function norm(text){return stripLinks(text).trim();}

function isObj(x){return !!x&&typeof x==="object"&&!Array.isArray(x);}

function oldFormat(text){
  try{var whole=JSON.parse(text);if(isObj(whole)&&"explanations" in whole) return true;}catch(e){}
  var lines=text.split(LINE_SPLIT);
  for(var i=0;i<lines.length;i++){
    if(!lines[i].trim()) continue;
    var obj;
    try{obj=JSON.parse(lines[i]);}catch(e){return false;}
    return isObj(obj)&&"explanations" in obj;
  }
  return false;
}

function parseMeta(text){
  text=text||"";
  if(oldFormat(text)) return [];
  var rows=[], lines=text.split(LINE_SPLIT);
  lines.forEach(function(line){
    if(!line.trim()) return;
    var obj;
    try{obj=JSON.parse(line);}catch(e){return;}
    if(isObj(obj)&&"abstraction" in obj&&"link" in obj) rows.push(obj);
  });
  return rows;
}

function metaFor(rows,aid,link){
  var want=normLink(link), id=String(aid);
  for(var i=0;i<(rows||[]).length;i++){
    var r=rows[i];
    if(String(r.abstraction)===id&&r.link===want) return r;
  }
  return null;
}

function linkEndRe(){return new RegExp(LINK_SRC+"$");}

function joinLink(words,link){return "["+words+"]("+link+")";}

function nodesOf(text){
  text=text||"";
  var re=linkRe(), out=[], last=0, m, i=0;
  while((m=re.exec(text))){
    if(m.index>last) out.push({kind:"text",text:text.slice(last,m.index)});
    var target=m[2].slice(4).trim();
    out.push({kind:"link",words:m[1],link:"abs:"+target,raw:m[0],i:i++});
    last=m.index+m[0].length;
  }
  if(last<text.length) out.push({kind:"text",text:text.slice(last)});
  return out;
}

function serializeNodes(list,whole){
  list=list||[];
  var out="";
  for(var i=0;i<list.length;i++){
    var it=list[i];
    if(it.kind==="text") out+=it.text||"";
    else if(it.kind==="link") out+=it.raw||joinLink(it.words||"",it.link||"");
    else if(it.kind==="br"){if(!(whole&&i===list.length-1)) out+="\n";}
    else if(it.kind==="block"){if(out) out+="\n";out+=serializeNodes(it.items,true);}
  }
  if(whole&&list.length&&list[list.length-1].kind==="text"&&out.charAt(out.length-1)==="\n") out=out.slice(0,-1);
  return out;
}

function fmtSize(n){
  if(typeof n!=="number"||!isFinite(n)||n<0) return "";
  if(n<1024) return Math.round(n)+" B";
  var units=["KB","MB","GB","TB"], v=n/1024, u=0;
  while(v>=1024&&u<units.length-1){v/=1024;u++;}
  return (u>0&&v<10?(Math.round(v*10)/10):Math.round(v))+" "+units[u];
}

function subseq(s,t){
  var j=0;
  for(var i=0;i<t.length&&j<s.length;i++) if(t.charAt(i)===s.charAt(j)) j++;
  return j===s.length;
}

function matchScore(c,s){
  if(!s) return 0;
  var name=String(c.name||"").toLowerCase(), tg=String(c.target||"").toLowerCase();
  if(name===s||tg===s) return 100;
  if(name.indexOf(s)===0) return 90;
  if(name.indexOf(s)>=0) return 80;
  if(tg.indexOf(s)>=0) return 60;
  if(subseq(s,name)) return 40;
  if(subseq(s,tg)) return 30;
  return 0;
}

function wordsScore(c,words){
  var w=String(words||"").toLowerCase().trim();
  if(!w) return 0;
  var name=String(c.name||"").toLowerCase(), tg=String(c.target||"").toLowerCase();
  var sc=0;
  if(name.indexOf(w)>=0||tg.indexOf(w)>=0) sc+=50;
  w.split(/[^a-z0-9_.\-]+/).forEach(function(t){
    if(t.length<3) return;
    if(name.indexOf(t)>=0) sc+=10; else if(tg.indexOf(t)>=0) sc+=5;
  });
  if(!sc&&w.length>=3&&subseq(w.replace(/\s+/g,""),name)) sc=1;
  return sc;
}

function rankTargets(list,query,words,max){
  var q=String(query||"").toLowerCase().trim(), out=[];
  (list||[]).forEach(function(c,n){
    var a=q?matchScore(c,q):0, b=wordsScore(c,words);
    if(q?a>0:b>0) out.push({c:c,a:a,b:b,n:n});
  });
  out.sort(function(x,y){
    return y.a-x.a||y.b-x.b||String(x.c.target).length-String(y.c.target).length||x.n-y.n;
  });
  return out.slice(0,max||8).map(function(x){return x.c;});
}

var P={SUFFIX:SUFFIX,OPEN_RE:OPEN_RE,CLOSE_RE:CLOSE_RE,LINK:linkRe(),linkRe:linkRe,rawLines:rawLines,
  parseHuman:parseHuman,serializeHuman:serializeHuman,parseLink:parseLink,normLink:normLink,parseLinks:parseLinks,
  stripLinks:stripLinks,norm:norm,siteOf:siteOf,gitHost:gitHost,parseMeta:parseMeta,metaFor:metaFor,
  newlineOf:newlineOf,linkEndRe:linkEndRe,joinLink:joinLink,nodesOf:nodesOf,serializeNodes:serializeNodes,
  fmtSize:fmtSize,rankTargets:rankTargets};
if(typeof module!=="undefined"&&module.exports) module.exports=P; else g.HumanProtocol=P;
})(this);
