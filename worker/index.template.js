const INDEX_HTML = __INDEX_HTML__;
const MANIFEST = __MANIFEST__;
const ICON = __ICON__;
const ICON_FILES = __ICON_FILES__;
const SERVICE_WORKER = __SERVICE_WORKER__;

const GROUPS = {
  sp500: ["AAPL","MSFT","NVDA","AMZN","GOOG","META","BRK-B","AVGO","TSLA","JPM","LLY","WMT","V","XOM","UNH","MA","COST","NFLX","ORCL","HD"],
  healthcare: ["LLY","UNH","JNJ","ABBV","MRK","TMO","ABT","ISRG","AMGN","GILD","VRTX","SYK"],
  financial: ["JPM","BAC","WFC","GS","MS","C","BLK","AXP","SCHW","COF"],
  telecom: ["TMUS","VZ","T","CHTR","LUMN","FYBR","USM","TDS"],
  consumer: ["AMZN","WMT","COST","HD","MCD","LOW","NKE","SBUX","TGT","PG","KO","PEP"],
  energy: ["CEG","VST","TLN","NRG","NEE","AEP","SO","FE","DUK","GEV","BE","ETN","PWR","XLU","GRID"]
};
const GROUP_LABELS = {sp500:"S&P 500 representative",healthcare:"Healthcare",financial:"Financials",telecom:"Telecom operators",consumer:"Consumer products",energy:"AI電力"};
const COOKIE = "denny888_holdings";
const cache = new Map();

function json(value, status = 200, headers = {}) {
  return new Response(JSON.stringify(value), {status, headers:{"content-type":"application/json; charset=utf-8","cache-control":"no-store",...headers}});
}
function validSymbol(value) {
  const symbol = String(value || "").trim().toUpperCase();
  if (!symbol || symbol.length > 20 || !/^[A-Z0-9.\-^=]+$/.test(symbol)) throw new Error("請輸入有效的美股代號，例如 AAPL 或 BRK-B。");
  return symbol;
}
function decodeHoldings(request) {
  const raw = request.headers.get("cookie") || "";
  const found = raw.split(/;\s*/).find(v => v.startsWith(`${COOKIE}=`));
  if (!found) return [];
  try {
    const encoded = found.slice(COOKIE.length + 1).replace(/-/g,"+").replace(/_/g,"/");
    const text = decodeURIComponent(escape(atob(encoded)));
    const rows = JSON.parse(text);
    return Array.isArray(rows) ? rows : [];
  } catch { return []; }
}
function holdingsCookie(rows) {
  const text = unescape(encodeURIComponent(JSON.stringify(rows)));
  const encoded = btoa(text).replace(/\+/g,"-").replace(/\//g,"_").replace(/=+$/g,"");
  return `${COOKIE}=${encoded}; Path=/; Max-Age=31536000; SameSite=Lax; Secure`;
}
function ema(values, span) {
  const alpha = 2 / (span + 1); let previous = values[0];
  return values.map((value, index) => index ? (previous = value * alpha + previous * (1-alpha)) : previous);
}
function enrich(points) {
  const closes = points.map(p => p.close), e12 = ema(closes,12), e26 = ema(closes,26);
  const macd = closes.map((_,i)=>e12[i]-e26[i]), signal = ema(macd,9);
  const averages = Object.fromEntries([5,20,60,120].map(window=>[
    `ma${window}`, closes.map((_,i)=>i+1>=window
      ? closes.slice(i-window+1,i+1).reduce((sum,value)=>sum+value,0)/window
      : null)
  ]));
  return points.map((p,i)=>({...p,macd:macd[i],signal:signal[i],histogram:macd[i]-signal[i],
    ma5:averages.ma5[i],ma20:averages.ma20[i],ma60:averages.ma60[i],ma120:averages.ma120[i]}));
}
async function history(symbol) {
  symbol = validSymbol(symbol);
  const cached = cache.get(symbol);
  if (cached && Date.now() - cached.at < 240000) return cached.data;
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(symbol)}?range=1y&interval=1d&events=history&includeAdjustedClose=true`;
  const response = await fetch(url, {headers:{"user-agent":"Mozilla/5.0 Denny888/1.0"}});
  if (!response.ok) throw new Error(`行情服務暫時無法取得 ${symbol}`);
  const payload = await response.json();
  const result = payload?.chart?.result?.[0];
  const quote = result?.indicators?.quote?.[0], timestamps = result?.timestamp || [];
  if (!quote || timestamps.length < 35) throw new Error("可用的日線資料不足。");
  const points = timestamps.map((ts,i)=>({
    date:new Date(ts*1000).toISOString().slice(0,10), open:Number(quote.open?.[i]), high:Number(quote.high?.[i]),
    low:Number(quote.low?.[i]), close:Number(quote.close?.[i]), volume:Number(quote.volume?.[i]||0)
  })).filter(p=>Number.isFinite(p.close) && Number.isFinite(p.open) && Number.isFinite(p.high) && Number.isFinite(p.low));
  const data = enrich(points.slice(-200));
  cache.set(symbol,{at:Date.now(),data}); return data;
}
function qualifiedCrossIndexes(points, window=120) {
  const start=Math.max(0,points.length-window), recent=points.slice(start), result={golden:new Set(),death:new Set()};
  if(recent.length<2)return result;
  let side=recent[0].macd<=0?-1:1, extremeIndex=0, extremeValue=recent[0].macd, candidate=null;
  const finish=()=>{if(candidate!==null)result[side<0?'golden':'death'].add(start+candidate)};
  for(let i=1;i<recent.length;i++){
    const current=recent[i], currentSide=current.macd<=0?-1:1;
    if(currentSide!==side){finish();side=currentSide;extremeIndex=i;extremeValue=current.macd;candidate=null;continue}
    const makesNewExtreme=side<0?current.macd<extremeValue:current.macd>extremeValue;
    if(makesNewExtreme){extremeIndex=i;extremeValue=current.macd;candidate=null}
    if(i<=extremeIndex)continue;
    const previous=recent[i-1], crossedUp=previous.macd<=previous.signal&&current.macd>current.signal,
      crossedDown=previous.macd>=previous.signal&&current.macd<current.signal;
    if(side<0&&crossedUp)candidate=i;else if(side>0&&crossedDown)candidate=i;
  }
  finish();return result;
}
function events(points) {
  const rows=[], start=Math.max(0,points.length-120), qualified=qualifiedCrossIndexes(points);
  for(let i=1;i<points.length;i++){
    const a=points[i-1],b=points[i];
    if(i>=start&&qualified.golden.has(i))rows.push({kind:"golden",label:"黃金交叉",date:b.date});
    if(i>=start&&qualified.death.has(i))rows.push({kind:"death",label:"死亡交叉",date:b.date});
    if(a.histogram<=0&&b.histogram>0)rows.push({kind:"positive",label:"MACD 柱狀體負轉正",date:b.date});
    if(a.histogram>=0&&b.histogram<0)rows.push({kind:"negative",label:"MACD 柱狀體正轉負",date:b.date});
  }
  return rows;
}
function recentEvents(points,kinds,window=3){
  const cutoff=new Set(points.slice(-window).map(p=>p.date));
  const candidates=events(points).filter(e=>kinds.includes(e.kind)&&cutoff.has(e.date));
  const result=[];
  for(const pair of [["golden","death"],["positive","negative"]]){
    if(!pair.every(kind=>kinds.includes(kind)))continue;
    const newest=candidates.filter(e=>pair.includes(e.kind)).sort((a,b)=>b.date.localeCompare(a.date))[0];
    if(newest)result.push(newest);
  }
  const paired=new Set(["golden","death","positive","negative"]);
  return [...result,...candidates.filter(e=>!paired.has(e.kind))].sort((a,b)=>a.date.localeCompare(b.date));
}
async function detail(symbol) {
  const points=(await history(symbol)).slice(-240); return {symbol:validSymbol(symbol),date:points.at(-1)?.date||"",points,events:events(points).reverse()};
}
async function quoteHolding(holding) {
  const points=await history(holding.symbol), latest=points.at(-1), previous=points.at(-2);
  const price=latest.close, shares=Number(holding.shares||0), cost=Number(holding.cost||0);
  return {symbol:holding.symbol,shares,cost,price,value:shares?price*shares:null,pnl:shares&&cost?(price-cost)*shares:null,
    pnl_pct:cost?(price/cost-1)*100:null,change_pct:previous?(price/previous.close-1)*100:0,
    macd:latest.macd,signal:latest.signal,histogram:latest.histogram,date:latest.date};
}
async function api(request, url) {
  const path=url.pathname, method=request.method;
  if(path==="/api/holdings"&&method==="GET") return json(decodeHoldings(request));
  if(path==="/api/holdings"&&method==="POST"){
    try { const body=await request.json(), symbol=validSymbol(body.symbol), shares=Number(body.shares), cost=Number(body.cost);
      if(!(shares>0)||cost<0)throw new Error("股數須大於 0，持有成本不可小於 0。");
      const rows=decodeHoldings(request).filter(x=>x.symbol!==symbol); rows.push({symbol,shares,cost,source:"app"}); rows.sort((a,b)=>a.symbol.localeCompare(b.symbol));
      return json({symbol,shares,cost},200,{"set-cookie":holdingsCookie(rows)});
    } catch(error){return json({error:error.message},400);}
  }
  if(path.startsWith("/api/holdings/")&&method==="DELETE"){
    try {const symbol=validSymbol(decodeURIComponent(path.slice(14))),rows=decodeHoldings(request).filter(x=>x.symbol!==symbol);return json({ok:true},200,{"set-cookie":holdingsCookie(rows)});}catch(error){return json({error:error.message},400);}
  }
  if(path==="/api/quotes"){
    const holdings=decodeHoldings(request), settled=await Promise.allSettled(holdings.map(quoteHolding));
    const quotes=[],errors=[]; settled.forEach((item,i)=>item.status==="fulfilled"?quotes.push(item.value):errors.push({symbol:holdings[i].symbol,error:item.reason?.message||"行情錯誤"}));
    return json({quotes,errors,sheet:{count:0,error:null},holding_count:holdings.length});
  }
  if(path.startsWith("/api/history/")){
    try {const symbol=validSymbol(decodeURIComponent(path.slice(13))),points=(await history(symbol)).slice(-120);return json({symbol,points});}catch(error){return json({error:error.message},400);}
  }
  if(path.startsWith("/api/stock-detail/")){
    try{return json(await detail(decodeURIComponent(path.slice(18))));}catch(error){return json({error:error.message},400);}
  }
  if(path==="/api/alerts"){
    const holdings=decodeHoldings(request),rows=[];
    for(const holding of holdings){try{const points=await history(holding.symbol);for(const event of events(points).slice(-30)){const p=points.find(x=>x.date===event.date);rows.push({symbol:holding.symbol,kind:event.kind,label:event.label,date:event.date,macd:p?.macd||0,signal:p?.signal||0});}}catch{}}
    return json(rows.sort((a,b)=>b.date.localeCompare(a.date)).slice(0,100));
  }
  if(path==="/api/scan"&&method==="POST"){
    const holdings=decodeHoldings(request),alerts=[],errors=[];
    for(const holding of holdings){try{const points=await history(holding.symbol);const latest=recentEvents(points,["golden","death","positive","negative"],3);for(const e of latest){const p=points.find(x=>x.date===e.date);alerts.push({symbol:holding.symbol,kind:e.kind,label:e.label,date:e.date,macd:p.macd,signal:p.signal});}}catch(error){errors.push({symbol:holding.symbol,error:error.message});}}
    return json({alerts,errors});
  }
  if(path==="/api/sync-sheet"&&method==="POST") return json({count:0,new:0,error:"Codex Site 版本使用此瀏覽器的本機持股清單。"});
  if(path==="/api/market-scan"){
    const group=url.searchParams.get("group")||"healthcare", symbols=GROUPS[group]||GROUPS.healthcare;
    const settled=await Promise.allSettled(symbols.map(async symbol=>{const points=await history(symbol),p=points.at(-1),prev=points.at(-2),v=points.slice(-21,-1).reduce((s,x)=>s+x.volume,0)/20,recent=points.slice(-5),baseline=points.slice(-65,-5),trimmedBaseline=baseline.length===60?[...baseline].sort((a,b)=>a.volume-b.volume).slice(0,58):[],baselineVolume=trimmedBaseline.length===58?trimmedBaseline.reduce((s,x)=>s+x.volume,0)/58:0,maxVolumeDay=recent.reduce((best,x)=>x.volume>best.volume?x:best,recent[0]||p),spike=baselineVolume>0&&maxVolumeDay.volume>1.5*baselineVolume;
      const ev=recentEvents(points,["golden","death","positive","negative"],3),last=k=>ev.find(x=>x.kind===k)?.date||"";
      return {symbol,close:p.close,change_pct:prev?(p.close/prev.close-1)*100:0,golden:last("golden"),death:last("death"),positive:last("positive"),negative:last("negative"),volume:p.volume,vol_pct:baselineVolume?(maxVolumeDay.volume/baselineVolume-1)*100:0,spike,spike_dates:spike?[maxVolumeDay.date]:[],avg_dollar_volume:v*p.close,macd:p.macd,signal:p.signal,date:p.date};}));
    const rows=settled.filter(x=>x.status==="fulfilled").map(x=>x.value); if(!rows.length)return json({error:"目前沒有可用行情，請稍後重試。"},503);
    return json({group,group_label:GROUP_LABELS[group]||group,as_of:rows.map(x=>x.date).sort().at(-1),rows,count:rows.length,volume_threshold:1.5,volume_window:5,volume_baseline_window:60});
  }
  return json({error:"Not found"},404);
}

export default {
  async fetch(request) {
    const url=new URL(request.url);
    try {
      if(url.pathname.startsWith("/api/")) return await api(request,url);
      if(url.pathname==="/manifest.webmanifest")return new Response(MANIFEST,{headers:{"content-type":"application/manifest+json"}});
      if(url.pathname==="/icon.svg")return new Response(ICON,{headers:{"content-type":"image/svg+xml"}});
      if (ICON_FILES[url.pathname]) {
        const bytes = Uint8Array.from(atob(ICON_FILES[url.pathname]), char => char.charCodeAt(0));
        const type = url.pathname === "/favicon.ico" ? "image/x-icon" : "image/png";
        return new Response(bytes, {headers:{"content-type":type}});
      }
      if(url.pathname==="/sw.js")return new Response(SERVICE_WORKER,{headers:{"content-type":"application/javascript","service-worker-allowed":"/"}});
      return new Response(INDEX_HTML,{headers:{"content-type":"text/html; charset=utf-8","cache-control":"no-cache"}});
    } catch(error){return json({error:error?.message||"Unexpected error"},500);}
  }
};
